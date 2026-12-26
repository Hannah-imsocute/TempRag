"""Docling(TableFormer) 기반 PDF 페이지별 텍스트·복합 표 추출기."""
from io import BytesIO
import logging
import os
import re
import threading

from app.services.pdf_review import ROW, format_rows_with_headers

logger = logging.getLogger(__name__)

_CONVERTER_LOCK = threading.Lock()
_CONVERTER = None
_MD_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")


def is_docling_enabled() -> bool:
    return os.getenv("PDF_PARSER", "docling").strip().lower() != "pdfplumber"


def _get_converter():
    """Docling DocumentConverter를 프로세스당 1회만 지연 초기화합니다(CPU, OCR 비활성, TableFormer ACCURATE)."""
    global _CONVERTER
    if _CONVERTER is not None:
        return _CONVERTER
    with _CONVERTER_LOCK:
        if _CONVERTER is not None:
            return _CONVERTER
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
        from docling.document_converter import DocumentConverter, PdfFormatOption

        options = PdfPipelineOptions()
        options.do_ocr = False
        options.do_table_structure = True
        options.table_structure_options.mode = TableFormerMode.ACCURATE
        options.table_structure_options.do_cell_matching = True

        _CONVERTER = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=options),
            }
        )
        return _CONVERTER


def _parse_md_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [" ".join(cell.replace("\\|", "|").split()) for cell in stripped.split("|")]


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
                    row_cells = row_cells[:len(header_cells)]
                matrix.append(row_cells)
                i += 1

            inherited = prev_headers if first_table else None
            first_table = False
            rows, headers = format_rows_with_headers(matrix, inherited_headers=inherited)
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
        try:
            page_md = doc.export_to_markdown(page_no=page_no)
        except Exception:
            page_md = ""
        text, next_headers = markdown_tables_to_rows(page_md, prev_headers=prev_headers)
        prev_headers = next_headers
        pages.append(text)
    return pages
