"""다중 포맷(PDF·HWP·HWPX·DOCX·TXT·이미지) 첨부 파서 및 스캔 PDF 이미지 렌더링."""
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib

from app.services.pdf_review import MAX_BYTES, MAX_CHARS, extract_pdf, extract_pdf_with_complex_pages, format_rows

MAX_FILES = 5
MAX_TOTAL_BYTES = 25 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 40 * 1024 * 1024
MAX_HWP_SECTION_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
MAX_IMAGE_EDGE = 1600
MAX_OCR_PAGES = 10
MIN_TEXT_CHARS_FOR_NON_SCAN = 15

DOCUMENT_EXTENSIONS = frozenset({".pdf", ".hwp", ".hwpx", ".docx", ".txt", ".md"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})
SUPPORTED_EXTENSIONS = DOCUMENT_EXTENSIONS | IMAGE_EXTENSIONS

# HWP5 바이너리 레코드 태그
HWPTAG_PARA_TEXT = 67
HWPTAG_LIST_HEADER = 72
HWPTAG_TABLE = 77
# HWP5에서 8 WCHAR(16바이트)를 소비하는 확장/인라인 제어 문자 코드
HWP_EXTENDED_CONTROLS = frozenset({1, 2, 3, 4, 5, 6, 7, 8, 11, 12, 14, 15, 16, 17, 18, 21, 22, 23})


@dataclass
class PendingOcrPage:
    """비전 LLM(gemma3:12b) OCR이 필요한 페이지/이미지 항목."""
    page_index: int  # pages 리스트 내 인덱스
    label: str
    image_bytes: bytes


@dataclass
class PreparedAttachment:
    """1개 첨부 파일의 1차 추출 결과와 대기 중인 OCR 작업 목록."""
    filename: str
    pages: list[str]
    ocr_tasks: list[PendingOcrPage] = field(default_factory=list)
    skipped_ocr_pages: list[int] = field(default_factory=list)
    selected: set[int] | None = None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _validate_zip_size(zf: zipfile.ZipFile) -> None:
    total = sum(info.file_size for info in zf.infolist())
    if total > MAX_ZIP_UNCOMPRESSED_BYTES:
        raise ValueError("압축 해제 크기가 너무 큰 문서입니다.")


def _read_zip_member_bounded(zf: zipfile.ZipFile, name: str, remaining_budget: int) -> bytes:
    """ZIP 헤더의 file_size를 신뢰하지 않고 실제 해제 스트림 바이트 상한을 강제합니다."""
    if remaining_budget <= 0:
        raise ValueError("압축 해제 크기가 너무 큰 문서입니다.")
    chunks: list[bytes] = []
    read_total = 0
    with zf.open(name, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            read_total += len(chunk)
            if read_total > remaining_budget:
                raise ValueError("압축 해제 크기가 너무 큰 문서입니다.")
            chunks.append(chunk)
    return b"".join(chunks)


def _decompress_hwp_stream_bounded(data: bytes, max_bytes: int = MAX_HWP_SECTION_BYTES) -> bytes:
    """HWP5 raw-deflate 스트림을 상한 내로만 해제해 압축폭탄(OOM)을 방지합니다."""
    decomp = zlib.decompressobj(-15)
    out = decomp.decompress(data, max_bytes + 1)
    if len(out) > max_bytes or decomp.unconsumed_tail:
        raise ValueError("압축 해제 크기가 너무 큰 HWP 파일입니다.")
    tail = decomp.flush(max_bytes + 1 - len(out))
    if len(out) + len(tail) > max_bytes:
        raise ValueError("압축 해제 크기가 너무 큰 HWP 파일입니다.")
    return out + tail


def normalize_image_bytes(data: bytes) -> bytes:
    """이미지를 검증하고 비전 LLM 입력에 적합한 PNG 바이트로 정규화합니다."""
    if not data or len(data) > MAX_BYTES:
        raise ValueError("10MB 이하의 이미지 파일을 첨부해 주세요.")
    from PIL import Image, ImageOps, UnidentifiedImageError
    try:
        with Image.open(BytesIO(data)) as img:
            width, height = img.size
            if width <= 0 or height <= 0:
                raise ValueError("올바른 이미지 파일이 아닙니다.")
            if width * height > MAX_IMAGE_PIXELS:
                raise ValueError("이미지 해상도가 너무 큽니다. 크기를 줄여 첨부해 주세요.")
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            width, height = img.size
            longest = max(width, height)
            if longest > MAX_IMAGE_EDGE:
                scale = MAX_IMAGE_EDGE / longest
                img = img.resize((max(1, int(width * scale)), max(1, int(height * scale))))
            out = BytesIO()
            img.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Image.DecompressionBombError:
        raise ValueError("이미지 해상도가 너무 큽니다. 크기를 줄여 첨부해 주세요.") from None
    except UnidentifiedImageError:
        raise ValueError("지원하지 않거나 손상된 이미지 파일입니다.") from None


def render_pdf_pages_to_png(data: bytes, page_indices: list[int]) -> dict[int, bytes]:
    """스캔/빈 PDF 페이지를 pypdfium2로 렌더링해 PNG 바이트로 반환합니다."""
    if not page_indices:
        return {}
    import pypdfium2 as pdfium
    rendered: dict[int, bytes] = {}
    doc = pdfium.PdfDocument(data)
    try:
        for idx in page_indices:
            if idx < 0 or idx >= len(doc):
                continue
            page = doc[idx]
            try:
                bitmap = page.render(scale=2.0)
                pil_img = bitmap.to_pil()
                width, height = pil_img.size
                longest = max(width, height)
                if longest > MAX_IMAGE_EDGE:
                    ratio = MAX_IMAGE_EDGE / longest
                    pil_img = pil_img.resize((max(1, int(width * ratio)), max(1, int(height * ratio))))
                out = BytesIO()
                pil_img.save(out, format="PNG", optimize=True)
                rendered[idx] = out.getvalue()
            finally:
                page.close()
    finally:
        doc.close()
    return rendered


def extract_docx(data: bytes) -> list[str]:
    """DOCX 파일에서 문단과 표([표 행] 형식)를 읽기 순서대로 추출합니다."""
    try:
        zf = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("손상되었거나 올바르지 않은 DOCX 파일입니다.") from None
    with zf:
        _validate_zip_size(zf)
        if "word/document.xml" not in zf.namelist():
            raise ValueError("DOCX 본문(word/document.xml)을 찾을 수 없습니다.")
        raw_doc = _read_zip_member_bounded(zf, "word/document.xml", MAX_ZIP_UNCOMPRESSED_BYTES)
        root = ET.fromstring(raw_doc)

    body = next((elem for elem in root.iter() if _local_name(elem.tag) == "body"), None)
    if body is None:
        raise ValueError("DOCX 본문을 읽을 수 없습니다.")

    blocks: list[str] = []
    for child in body:
        kind = _local_name(child.tag)
        if kind == "p":
            parts = []
            for elem in child.iter():
                tag = _local_name(elem.tag)
                if tag == "t" and elem.text:
                    parts.append(elem.text)
                elif tag == "tab":
                    parts.append("\t")
                elif tag == "br":
                    parts.append("\n")
            cleaned = " ".join("".join(parts).split())
            if cleaned:
                blocks.append(cleaned)
        elif kind == "tbl":
            matrix: list[list[str]] = []
            for tr in child:
                if _local_name(tr.tag) != "tr":
                    continue
                row: list[str] = []
                for tc in tr:
                    if _local_name(tc.tag) != "tc":
                        continue
                    cell_parts = []
                    for p in tc:
                        if _local_name(p.tag) != "p":
                            continue
                        p_text = "".join(
                            elem.text or "" for elem in p.iter() if _local_name(elem.tag) == "t"
                        ).strip()
                        if p_text:
                            cell_parts.append(p_text)
                    row.append(" ".join(" ".join(cell_parts).split()))
                if row:
                    matrix.append(row)
            rows = format_rows(matrix)
            if rows:
                blocks.extend(rows)
            else:
                for row in matrix:
                    line = " | ".join(cell for cell in row if cell)
                    if line:
                        blocks.append(line)

    text = "\n".join(blocks).replace("\x00", "").strip()
    if not text:
        raise ValueError("DOCX 파일에서 추출할 텍스트가 없습니다.")
    if len(text) > MAX_CHARS:
        raise ValueError("문서 추출 본문이 5만 자를 초과합니다. 파일을 나눠 주세요.")
    return [text]


def _hwpx_text(elem: ET.Element) -> str:
    paragraphs = [node for node in elem.iter() if _local_name(node.tag) == "p"]
    if paragraphs:
        lines = []
        for p in paragraphs:
            text = "".join(
                node.text for node in p.iter() if _local_name(node.tag) == "t" and node.text
            )
            cleaned = " ".join(text.split())
            if cleaned:
                lines.append(cleaned)
        return " ".join(lines)
    parts = [node.text for node in elem.iter() if _local_name(node.tag) == "t" and node.text]
    return " ".join("".join(parts).split())


def extract_hwpx(data: bytes) -> list[str]:
    """HWPX 파일에서 섹션별 문단과 표([표 행] 형식)를 추출합니다."""
    try:
        zf = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("손상되었거나 올바르지 않은 HWPX 파일입니다.") from None
    with zf:
        _validate_zip_size(zf)
        section_names = sorted(
            (name for name in zf.namelist() if re.fullmatch(r"Contents/section\d+\.xml", name)),
            key=lambda name: int(re.search(r"(\d+)", name).group(1)),
        )
        if not section_names:
            raise ValueError("HWPX 본문 섹션을 찾을 수 없습니다.")
        raw_sections = []
        remaining = MAX_ZIP_UNCOMPRESSED_BYTES
        for name in section_names:
            chunk = _read_zip_member_bounded(zf, name, remaining)
            remaining -= len(chunk)
            raw_sections.append(chunk)

    pages: list[str] = []
    total = 0
    for raw in raw_sections:
        root = ET.fromstring(raw)
        blocks: list[str] = []
        # 테이블 내부 문단 중복을 막기 위해 최상위 문단/테이블 순회
        for child in root:
            if _local_name(child.tag) != "p":
                continue
            tables = [sub for sub in child.iter() if _local_name(sub.tag) == "tbl"]
            if tables:
                # 테이블 밖 텍스트가 있으면 먼저 수집
                outer_parts: list[str] = []
                for run in child:
                    if _local_name(run.tag) != "run":
                        continue
                    for item in run:
                        if _local_name(item.tag) == "t" and item.text:
                            outer_parts.append(item.text)
                outer_text = " ".join("".join(outer_parts).split())
                if outer_text:
                    blocks.append(outer_text)
                for tbl in tables:
                    matrix: list[list[str]] = []
                    for tr in tbl:
                        if _local_name(tr.tag) != "tr":
                            continue
                        row = []
                        for tc in tr:
                            if _local_name(tc.tag) != "tc":
                                continue
                            row.append(_hwpx_text(tc))
                        if row:
                            matrix.append(row)
                    rows = format_rows(matrix)
                    if rows:
                        blocks.extend(rows)
                    else:
                        for row in matrix:
                            line = " | ".join(cell for cell in row if cell)
                            if line:
                                blocks.append(line)
            else:
                line = _hwpx_text(child)
                if line:
                    blocks.append(line)

        section_text = "\n".join(blocks).replace("\x00", "").strip()
        if section_text:
            total += len(section_text)
            if total > MAX_CHARS:
                raise ValueError("HWPX 추출 본문이 5만 자를 초과합니다. 파일을 나눠 주세요.")
            pages.append(section_text)

    if not pages:
        raise ValueError("HWPX 파일에서 추출할 텍스트가 없습니다.")
    return pages


def decode_hwp_para_text(payload: bytes) -> str:
    """HWP5 HWPTAG_PARA_TEXT 레코드 바이트에서 제어 문자를 건너뛰고 텍스트를 디코딩합니다."""
    chars: list[str] = []
    i = 0
    length = len(payload)
    while i + 1 < length:
        code = struct.unpack_from("<H", payload, i)[0]
        if code in HWP_EXTENDED_CONTROLS:
            i += 16  # 제어 문자 1개(2B) + 추가 데이터 14B = 16B
            continue
        if code in (10, 13):
            chars.append("\n")
        elif code == 9:
            chars.append("\t")
        elif code in (24, 30, 31):
            chars.append(" ")
        elif code >= 32:
            chars.append(chr(code))
        i += 2
    return " ".join("".join(chars).split())


def parse_hwp5_section(raw: bytes) -> str:
    """압축 해제된 HWP5 BodyText/Section 바이너리에서 문단과 표를 추출합니다."""
    records: list[tuple[int, int, bytes]] = []
    pos = 0
    end = len(raw)
    while pos + 4 <= end:
        header = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        tag_id = header & 0x3FF
        level = (header >> 10) & 0x3FF
        size = (header >> 20) & 0xFFF
        if size == 0xFFF:
            if pos + 4 > end:
                break
            size = struct.unpack_from("<I", raw, pos)[0]
            pos += 4
        if pos + size > end:
            break
        records.append((tag_id, level, raw[pos:pos + size]))
        pos += size

    blocks: list[str] = []
    idx = 0
    total_records = len(records)
    while idx < total_records:
        tag_id, level, payload = records[idx]
        if tag_id == HWPTAG_TABLE and len(payload) >= 8:
            # HWP5 TABLE 레코드: flags(4B), row_count(2B), col_count(2B)
            row_count, col_count = struct.unpack_from("<HH", payload, 4)
            table_level = level
            idx += 1
            cells: list[tuple[int, int, list[str]]] = []
            current_cell: tuple[int, int, list[str]] | None = None
            while idx < total_records and records[idx][1] >= table_level:
                t_tag, t_level, t_payload = records[idx]
                if t_tag == HWPTAG_LIST_HEADER and t_level == table_level and len(t_payload) >= 12:
                    # 셀 문단 리스트 헤더 뒤 셀 속성: col(2B), row(2B) (오프셋 8)
                    col_addr, row_addr = struct.unpack_from("<HH", t_payload, 8)
                    current_cell = (row_addr, col_addr, [])
                    cells.append(current_cell)
                elif t_tag == HWPTAG_PARA_TEXT:
                    text = decode_hwp_para_text(t_payload)
                    if text:
                        if current_cell is not None:
                            current_cell[2].append(text)
                        else:
                            blocks.append(text)
                idx += 1

            if cells and 2 <= row_count <= 500 and 2 <= col_count <= 50:
                matrix = [["" for _ in range(col_count)] for _ in range(row_count)]
                placed = False
                for r_addr, c_addr, parts in cells:
                    if 0 <= r_addr < row_count and 0 <= c_addr < col_count:
                        matrix[r_addr][c_addr] = " ".join(parts).strip()
                        placed = True
                rows = format_rows(matrix) if placed else []
                if rows:
                    blocks.extend(rows)
                else:
                    for _, _, parts in cells:
                        line = " ".join(parts).strip()
                        if line:
                            blocks.append(line)
            else:
                for _, _, parts in cells:
                    line = " ".join(parts).strip()
                    if line:
                        blocks.append(line)
            continue

        if tag_id == HWPTAG_PARA_TEXT:
            text = decode_hwp_para_text(payload)
            if text:
                blocks.append(text)
        idx += 1

    return "\n".join(blocks).replace("\x00", "").strip()


def extract_hwp(data: bytes) -> list[str]:
    """구버전 한글(.hwp, HWP5 OLE) 파일에서 본문과 표를 추출합니다."""
    import olefile
    if not olefile.isOleFile(BytesIO(data)):
        # 확장자만 .hwp이고 실제 내용은 HWPX(ZIP)인 경우를 폴백 처리합니다.
        if data.startswith(b"PK\x03\x04"):
            return extract_hwpx(data)
        raise ValueError("올바른 HWP 파일이 아닙니다. 손상 여부나 파일 형식을 확인해 주세요.")

    pages: list[str] = []
    with olefile.OleFileIO(BytesIO(data)) as ole:
        if not ole.exists("FileHeader"):
            raise ValueError("HWP 헤더를 찾을 수 없습니다.")
        header = ole.openstream("FileHeader").read()
        if len(header) < 40:
            raise ValueError("손상된 HWP 파일입니다.")
        flags = struct.unpack_from("<I", header, 36)[0]
        compressed = bool(flags & 1)
        encrypted = bool(flags & 2)
        if encrypted:
            raise ValueError("암호가 설정된 HWP 파일은 잠금을 해제해 주세요.")

        section_streams = sorted(
            (
                entry for entry in ole.listdir()
                if len(entry) == 2 and entry[0] == "BodyText" and re.fullmatch(r"Section\d+", entry[1])
            ),
            key=lambda entry: int(re.search(r"(\d+)", entry[1]).group(1)),
        )
        total = 0
        for entry in section_streams:
            stream_data = ole.openstream(entry).read()
            if compressed:
                try:
                    stream_data = _decompress_hwp_stream_bounded(stream_data)
                except zlib.error:
                    continue
            text = parse_hwp5_section(stream_data)
            if text:
                total += len(text)
                if total > MAX_CHARS:
                    raise ValueError("HWP 추출 본문이 5만 자를 초과합니다. 파일을 나눠 주세요.")
                pages.append(text)

        if not pages and ole.exists("PrvText"):
            preview = ole.openstream("PrvText").read().decode("utf-16le", errors="ignore")
            cleaned = "\n".join(" ".join(line.split()) for line in preview.splitlines() if line.strip())
            if cleaned:
                pages.append(cleaned[:MAX_CHARS])

    if not pages:
        raise ValueError("HWP 파일에서 추출할 텍스트가 없습니다. 배포용/이미지 전용 HWP는 PDF로 변환해 첨부해 주세요.")
    return pages


def extract_plain_text(data: bytes) -> list[str]:
    """UTF-8 또는 CP949 텍스트/마크다운 파일을 읽습니다."""
    for encoding in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("텍스트 파일 인코딩을 읽을 수 없습니다.")
    cleaned = text.replace("\x00", "").strip()
    if not cleaned:
        raise ValueError("첨부한 텍스트 파일이 비어 있습니다.")
    if len(cleaned) > MAX_CHARS:
        raise ValueError("텍스트 파일이 5만 자를 초과합니다. 파일을 나눠 주세요.")
    return [cleaned]


def prepare_attachment(filename: str, data: bytes, remaining_ocr_budget: int = MAX_OCR_PAGES) -> PreparedAttachment:
    """단일 첨부 파일을 확장자별로 파싱하고, OCR이 필요한 이미지/스캔 페이지를 수집합니다."""
    if not data:
        raise ValueError(f"'{filename}' 파일이 비어 있습니다.")
    if len(data) > MAX_BYTES:
        raise ValueError(f"'{filename}'은(는) 10MB 이하로 첨부해 주세요.")

    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(
            "지원하지 않는 파일 형식입니다. PDF, HWP, HWPX, DOCX, TXT, 이미지(PNG/JPG/WEBP)만 첨부할 수 있습니다."
        )

    if ext in IMAGE_EXTENSIONS:
        if remaining_ocr_budget <= 0:
            raise ValueError(f"이미지·스캔 OCR은 한 번에 최대 {MAX_OCR_PAGES}장까지 처리할 수 있습니다.")
        png_bytes = normalize_image_bytes(data)
        return PreparedAttachment(
            filename=filename,
            pages=[""],
            ocr_tasks=[PendingOcrPage(page_index=0, label=filename, image_bytes=png_bytes)],
        )

    if ext == ".pdf":
        pages, complex_pages = extract_pdf_with_complex_pages(data, allow_blank=True)
        from .docling_parser import refine_pages
        refine_pages(data, pages, complex_pages, filename)
        blank_indices = [
            idx for idx, text in enumerate(pages)
            if len(text.strip()) < MIN_TEXT_CHARS_FOR_NON_SCAN
        ]
        ocr_indices = blank_indices[:max(0, remaining_ocr_budget)]
        skipped_indices = [idx + 1 for idx in blank_indices[len(ocr_indices):]]
        rendered = render_pdf_pages_to_png(data, ocr_indices) if ocr_indices else {}
        ocr_tasks = [
            PendingOcrPage(page_index=idx, label=f"{filename} {idx + 1}쪽", image_bytes=rendered[idx])
            for idx in ocr_indices if idx in rendered
        ]
        return PreparedAttachment(
            filename=filename,
            pages=pages,
            ocr_tasks=ocr_tasks,
            skipped_ocr_pages=skipped_indices,
        )

    if ext == ".hwpx":
        return PreparedAttachment(filename=filename, pages=extract_hwpx(data))
    if ext == ".hwp":
        return PreparedAttachment(filename=filename, pages=extract_hwp(data))
    if ext == ".docx":
        return PreparedAttachment(filename=filename, pages=extract_docx(data))
    return PreparedAttachment(filename=filename, pages=extract_plain_text(data))


def flatten_prepared_pages(attachments: list[PreparedAttachment]) -> list[str]:
    """1개 이상 첨부 파일의 페이지들을 검토용 단일 페이지 목록으로 합칩니다."""
    if len(attachments) == 1:
        return attachments[0].pages
    merged: list[str] = []
    for item in attachments:
        for page_no, text in enumerate(item.pages, start=1):
            cleaned = text.strip()
            if not cleaned:
                merged.append("")
            elif len(item.pages) == 1:
                merged.append(f"[첨부파일: {item.filename}]\n{cleaned}")
            else:
                merged.append(f"[첨부파일: {item.filename} · {page_no}쪽]\n{cleaned}")
    return merged
