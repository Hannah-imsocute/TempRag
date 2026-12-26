"""Docling(TableFormer) 기반 PDF 페이지별 텍스트·복합 표 추출기."""
from io import BytesIO
import logging
import os
import re
import threading

from app.services.pdf_review import ROW, format_rows_with_headers

logger = logging.getLogger(__name__)

_CONVERTER_LOCK = threading.Lock()
_CONVERTERS: dict[bool, object] = {}
_MD_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")

DOCLING_ACCURATE_MAX_PAGES = 10
DOCLING_FAST_MAX_PAGES = 25


def pdf_parser_mode() -> str:
    return os.getenv("PDF_PARSER", "docling").strip().lower()


def is_docling_enabled() -> bool:
    return pdf_parser_mode() != "pdfplumber"


def group_contiguous_pages(page_numbers: list[int]) -> list[tuple[int, int]]:
    """정렬된 1-based 페이지 번호 목록을 연속 구간 (start, end) 리스트로 묶습니다."""
    unique = sorted({p for p in page_numbers if p >= 1})
    if not unique:
        return []
    ranges: list[tuple[int, int]] = []
    start = prev = unique[0]
    for p in unique[1:]:
        if p == prev + 1:
            prev = p
        else:
            ranges.append((start, prev))
            start = prev = p
    ranges.append((start, prev))
    return ranges


def _get_converter(fast: bool = False):
    """Docling DocumentConverter를 모드별(ACCURATE/FAST)로 1회만 지연 초기화합니다."""
    cached = _CONVERTERS.get(fast)
    if cached is not None:
        return cached
    with _CONVERTER_LOCK:
        cached = _CONVERTERS.get(fast)
        if cached is not None:
            return cached
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
        from docling.document_converter import DocumentConverter, PdfFormatOption

        options = PdfPipelineOptions()
        options.do_ocr = False
        options.do_table_structure = True
        options.table_structure_options.mode = TableFormerMode.FAST if fast else TableFormerMode.ACCURATE
        options.table_structure_options.do_cell_matching = True

        converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=options),
            }
        )
        _CONVERTERS[fast] = converter
        return converter


def _parse_md_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [" ".join(cell.replace("\\|", "|").split()) for cell in re.split(r"(?<!\\)\|", stripped)]


def markdown_tables_to_rows(markdown: str, prev_headers: list[str] | None = None) -> tuple[str, list[str] | None]:
    """Docling이 생성한 마크다운 표를 청크 분할에 강한 [표 행] 형식으로 변환합니다.

    일반 본문과 제목은 그대로 유지하며, 다음 페이지 연속 표를 위해 마지막 표 헤더를 반환합니다.
    """
    lines = markdown.splitlines()
    out: list[str] = []
    last_headers: list[str] | None = None
    first_table = True
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        # 마크다운 표 시작 감지: '|' 포함 행 + 바로 다음 줄이 '---' 구분선
        if "|" in line and i + 1 < n and _MD_SEP_RE.match(lines[i + 1]):
            header_cells = _parse_md_row(line)
            matrix = [header_cells]
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                if _MD_SEP_RE.match(lines[i]):
                    i += 1
                    continue
                row_cells = _parse_md_row(lines[i])
                if len(row_cells) < len(header_cells):
                    row_cells.extend([""] * (len(header_cells) - len(row_cells)))
                elif len(row_cells) > len(header_cells):
                    row_cells = row_cells[:len(header_cells)-1] + [" | ".join(row_cells[len(header_cells)-1:])]
                matrix.append(row_cells)
                i += 1

            inherited = prev_headers if first_table and not any(header_cells) else None
            first_table = False
            rows, headers = format_rows_with_headers(matrix[1:] if inherited else matrix, inherited_headers=inherited)
            if rows:
                out.extend(rows)
                if headers:
                    last_headers = headers
            else:
                for row in matrix:
                    joined = " | ".join(cell for cell in row if cell)
                    if joined:
                        out.append(joined)
            continue

        cleaned = line.strip()
        if cleaned and cleaned != "<!-- image -->":
            out.append(cleaned)
        i += 1

    return "\n".join(out).replace("\x00", "").strip(), last_headers


def extract_pdf_pages_docling(data: bytes, filename: str = "document.pdf") -> list[str]:
    """Docling으로 PDF 각 페이지의 본문과 표([표 행])를 추출합니다.

    Docling 미설치 또는 변환 실패 시 예외를 던져 호출자가 pdfplumber로 폴백할 수 있게 합니다.
    """
    from docling.datamodel.document import DocumentStream

    converter = _get_converter()
    stream = DocumentStream(name=filename, stream=BytesIO(data))
    result = converter.convert(stream)
    doc = result.document

    page_numbers = sorted(doc.pages.keys()) if getattr(doc, "pages", None) else []
    if not page_numbers:
        full_md = doc.export_to_markdown()
        text, _ = markdown_tables_to_rows(full_md)
        return [text] if text else []

    max_page = max(page_numbers)
    pages: list[str] = []
    prev_headers: list[str] | None = None
    for page_no in range(1, max_page + 1):
        text, next_headers = structured_page(doc, page_no, prev_headers)
        prev_headers = next_headers
        pages.append(text)
    return pages


def extract_specific_pdf_pages_docling(
    data: bytes, page_numbers: list[int], filename: str = "document.pdf", fast: bool = False,
) -> dict[int, str]:
    """복합 병합 표가 감지된 특정 1-based 페이지들만 Docling(page_range)으로 정밀 추출합니다."""
    ranges = group_contiguous_pages(page_numbers)
    if not ranges:
        return {}

    from docling.datamodel.document import DocumentStream

    converter = _get_converter(fast=fast)
    extracted: dict[int, str] = {}
    for start_page, end_page in ranges:
        stream = DocumentStream(name=filename, stream=BytesIO(data))
        result = converter.convert(stream, page_range=(start_page, end_page))
        doc = result.document
        doc_pages = sorted(doc.pages.keys()) if getattr(doc, "pages", None) else []
        prev_headers: list[str] | None = None

        for offset, orig_page in enumerate(range(start_page, end_page + 1)):
            if orig_page in doc_pages:
                target_no = orig_page
            elif offset < len(doc_pages):
                target_no = doc_pages[offset]
            else:
                continue
            text, next_headers = structured_page(doc, target_no, prev_headers)
            prev_headers = next_headers
            if text:
                extracted[orig_page] = text
    return extracted


def structured_page(doc, page_no, previous=None):
    """Use Docling cells before Markdown serialization. Preserve document reading order."""
    try:
        blocks = []
        headers = None
        for item, _ in doc.iterate_items(page_no=page_no):
            data = getattr(item, "data", None)
            if not hasattr(data, "grid"):
                if getattr(item, "text", None):
                    blocks.append(item.text)
                continue
            grid = data.grid
            matrix = [[cell.text for cell in row] for row in grid]
            if not matrix:
                continue
            explicit = any(c.column_header for c in grid[0])
            inherited = previous if not blocks and not explicit else None
            if not explicit and not inherited and all(c.text for c in grid[0]):
                # Do not consume a possible data row as column names.
                inherited = [f"{i+1}열" for i in range(len(grid[0]))]
            rows, headers = format_rows_with_headers(matrix, inherited)
            if not rows:
                raise ValueError("unstructured table")
            blocks.extend(rows)
        if blocks:
            return "\n".join(blocks), headers
    except (AttributeError, ValueError, TypeError, IndexError):
        logger.debug("Docling grid unavailable", exc_info=True)
    return markdown_tables_to_rows(doc.export_to_markdown(page_no=page_no), previous)


def merge_page(original, candidate):
    """Replace table rows only when numeric content and shape survive."""
    from collections import Counter
    from .pdf_review import _rows_look_broken
    if not candidate.strip():
        return original
    if not original.strip():
        return candidate
    old = original.splitlines()
    rows = [line for line in old if line.startswith(ROW)]
    new = [line for line in candidate.splitlines() if line.startswith(ROW)]
    if not new or len(new) < len(rows) or _rows_look_broken(new):
        return original

    def numbers(lines):
        values = [field.partition(": ")[2] for line in lines for field in line.split(" | ")]
        return Counter(re.findall(r"-?\d+(?:\.\d+)?", " ".join(values).replace(",", "")))

    if numbers(rows) - numbers(new):
        return original
    if not rows:
        return original + "\n" + "\n".join(new)
    if sum(r.count("미기재") for r in new) > sum(r.count("미기재") for r in rows):
        return original
    if len(new) == len(rows):
        replacements = iter(new)
        if any(len(n.split(" | ")) < len(o.split(" | ")) for o, n in zip(rows, new)):
            return original
        return "\n".join(next(replacements) if line.startswith(ROW) else line for line in old)
    start = old.index(rows[0])
    if old[start:start+len(rows)] != rows:
        return original
    return "\n".join(old[:start] + new + old[start+len(rows):])


def refine_pages(data, pages, targets, filename, progress=None):
    """Run bounded batches, escalating weak FAST results only."""
    if not targets or not is_docling_enabled():
        return pages
    size = 10 if len(targets) > DOCLING_FAST_MAX_PAGES else DOCLING_FAST_MAX_PAGES
    fast = len(targets) > DOCLING_ACCURATE_MAX_PAGES
    for start in range(0, len(targets), size):
        batch = targets[start:start+size]
        if progress:
            progress(f"복합 표 분석 {start+len(batch)}/{len(targets)}쪽")
        for quick in ([True, False] if fast else [False]):
            try:
                result = extract_specific_pdf_pages_docling(data, batch, filename=filename, fast=quick)
            except ImportError:
                return pages
            except Exception:
                logger.warning("표 보강 실패 %s %s", filename, batch, exc_info=True)
                continue
            retry = []
            for n in batch:
                candidate = result.get(n, "")
                merged = merge_page(pages[n-1], candidate)
                if merged == pages[n-1] and candidate != merged:
                    retry.append(n)
                pages[n-1] = merged
            if not retry:
                break
            batch = retry
    return pages
