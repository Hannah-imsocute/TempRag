"""Shared PDF layout extraction and resource-limited chat attachment processing."""
from io import BytesIO
from pathlib import Path
import re
import subprocess
import sys

MAX_BYTES = 10 * 1024 * 1024
MAX_CHARS = 50000


ROW = "[표 행] "

# 데이터 행(숫자·단위·금액·날짜 등)으로 보이는 셀 패턴 — 다중 헤더 오탐 및 연속 표 판별에 사용합니다.
_DATA_VALUE_RE = re.compile(
    r"(?:^\d+(?:[.,]\d+)?$|\d+\s*(?:학점|원|만원|천원|%|명|시간|회|일|주|개월|년|쪽|페이지|호|조|등급)|"
    r"\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}|이상$|이하$|이내$|미만$|초과$)"
)


def _clean_cell(cell) -> str:
    return " ".join((cell or "").split())


def _looks_like_data_row(cells: list[str]) -> bool:
    non_empty = [c for c in cells if c]
    if not non_empty:
        return False
    return any(_DATA_VALUE_RE.search(c) for c in non_empty)


def _detect_header_depth(cleaned_matrix: list[list[str]]) -> int:
    """2~3단 병합 헤더(예: '졸업학점' 아래 '계 | 전공 | 교양')를 안전하게 감지합니다."""
    if len(cleaned_matrix) < 3:
        return 1
    first = cleaned_matrix[0]
    cols = len(first)
    # 1행이 이미 모든 열에 서로 다른 텍스트가 채워져 있으면 단일 헤더로 간주합니다.
    if all(first) and len(set(first)) == cols:
        return 1

    depth = 1
    max_depth = min(3, len(cleaned_matrix) - 1)
    while depth < max_depth:
        candidate = cleaned_matrix[depth]
        if not any(candidate) or _looks_like_data_row(candidate):
            break
        # 상위 헤더에 빈 칸(가로 병합)이나 중복 그룹명이 있고, 후보 행이 하위 열 제목을 채워주는 경우만 병합 헤더로 인정합니다.
        prev = cleaned_matrix[depth - 1]
        fills_gap = any(not prev[c] and candidate[c] for c in range(cols))
        subdivides_group = any(
            prev[c] and prev.count(prev[c]) > 1 and candidate[c] and candidate[c] != prev[c]
            for c in range(cols)
        )
        if not (fills_gap or subdivides_group):
            break
        depth += 1
    return depth


def _build_header_labels(header_rows: list[list[str]]) -> list[str]:
    """단일 또는 다중 헤더 행을 '상위 - 하위' 열 제목으로 결합합니다."""
    cols = len(header_rows[0])
    if len(header_rows) == 1:
        headers = header_rows[0]
        return [
            h if h and headers.count(h) == 1 else f"{i}열 {h}".strip()
            for i, h in enumerate(headers, 1)
        ]

    # 다중 헤더의 상위 행은 오른쪽 하위 헤더가 존재하는 빈 칸으로만 가로 병합(colspan)을 펼칩니다.
    expanded: list[list[str]] = []
    for r_idx, row in enumerate(header_rows):
        filled = list(row)
        if r_idx < len(header_rows) - 1:
            below = header_rows[r_idx + 1]
            for c in range(1, cols):
                if not filled[c] and filled[c - 1] and below[c]:
                    filled[c] = filled[c - 1]
        expanded.append(filled)

    combined: list[str] = []
    for c in range(cols):
        parts: list[str] = []
        for row in expanded:
            val = row[c]
            if val and (not parts or parts[-1] != val):
                parts.append(val)
        combined.append(" - ".join(parts))

    return [
        h if h and combined.count(h) == 1 else f"{i}열 {h}".strip()
        for i, h in enumerate(combined, 1)
    ]


def _extract_table_with_rowspans(table) -> list[list[str | None]]:
    """pdfplumber Table에서 실제 기하학적 세로 병합(rowspan)만 상위 값을 상속합니다.

    테두리가 있는 진짜 빈 칸은 None/"" 그대로 유지해 '미기재'로 보존합니다.
    """
    matrix = table.extract()
    if not matrix:
        return []
    rows_obj = getattr(table, "rows", None)
    if not rows_obj or len(rows_obj) != len(matrix):
        return matrix

    # 각 행의 대표 수직 중심(y_mid)을 계산합니다.
    row_mids: list[float | None] = []
    for row_obj in rows_obj:
        boxes = [box for box in row_obj.cells if box is not None]
        if boxes:
            top = min(b[1] for b in boxes)
            bottom = max(b[3] for b in boxes)
            row_mids.append((top + bottom) / 2.0)
        else:
            row_mids.append(None)

    result = [list(row) for row in matrix]
    ncols = len(result[0])
    # 각 열에서 직전에 유효한 셀 박스(x0, top, x1, bottom)와 텍스트를 추적합니다.
    last_box: list[tuple[float, float, float, float] | None] = [None] * ncols
    last_val: list[str | None] = [None] * ncols

    for r_idx, row_obj in enumerate(rows_obj):
        row_cells = row_obj.cells
        y_mid = row_mids[r_idx]
        for c_idx in range(min(ncols, len(row_cells))):
            box = row_cells[c_idx]
            val = result[r_idx][c_idx]
            if box is not None:
                last_box[c_idx] = box
                last_val[c_idx] = val
            elif (
                val in (None, "")
                and last_box[c_idx] is not None
                and last_val[c_idx] not in (None, "")
                and y_mid is not None
                and last_box[c_idx][3] >= y_mid - 1.0
            ):
                # 셀 박스가 없고 직전 병합 셀의 하단(bottom)이 현재 행까지 걸쳐 있을 때만 세로 병합으로 상속합니다.
                result[r_idx][c_idx] = last_val[c_idx]
    return result


def format_rows_with_headers(
    matrix, inherited_headers: list[str] | None = None,
) -> tuple[list[str], list[str] | None]:
    """표를 [표 행] 문자열로 변환하고, 다음 페이지 연속 표에 넘길 헤더 목록을 함께 반환합니다."""
    if not matrix or len(matrix[0]) < 2:
        return [], None
    cols = len(matrix[0])
    cleaned = [[_clean_cell(cell) for cell in row] for row in matrix if len(row) == cols]
    if not cleaned:
        return [], None

    # 직전 페이지에서 이어지는 연속 표인지 판별합니다.
    if (
        inherited_headers
        and len(inherited_headers) == cols
        and cleaned[0] != inherited_headers
        and not any(a and a == b for a, b in zip(cleaned[0], inherited_headers))
        and any(cleaned[0])
    ):
        labels = list(inherited_headers)
        data_rows = cleaned
    else:
        if len(cleaned) < 2 or not any(cleaned[0]):
            return [], None
        header_depth = _detect_header_depth(cleaned)
        labels = _build_header_labels(cleaned[:header_depth])
        data_rows = cleaned[header_depth:]

    rows: list[str] = []
    for row in data_rows:
        if not any(row):
            continue
        values = [cell or "미기재" for cell in row]
        rows.append(ROW + " | ".join(f"{h}: {v}" for h, v in zip(labels, values, strict=True)))
    return rows, (labels if rows else None)


def format_rows(matrix):
    """Keep empty cells in their original columns. Supports multi-row headers without guessing blank cells."""
    rows, _ = format_rows_with_headers(matrix)
    return rows


# 열 제목이 '1열:'처럼 임시 번호로 깨진 경우 감지합니다.
_FALLBACK_COL_RE = re.compile(r"(?:^|\|\s*)\d+열\s*:")


def _has_geometric_merged_cells(table) -> bool:
    """pdfplumber Table의 실제 셀 박스 좌표에 병합 셀(None)이 존재하는지 판별합니다."""
    rows_obj = getattr(table, "rows", None)
    if not rows_obj:
        return False
    return any(cell is None for row_obj in rows_obj for cell in row_obj.cells)


def _rows_look_broken(rows: list[str]) -> bool:
    """추출된 [표 행]에 임시 열 제목(1열:)처럼 헤더 깨짐이 있는지 확인합니다.

    결재 체크표(○)처럼 원래 빈칸이 많은 표의 오탐을 막기 위해 단순 '미기재' 비율은 제외합니다.
    """
    if not rows:
        return False
    return any(_FALLBACK_COL_RE.search(line[len(ROW):]) for line in rows if line.startswith(ROW))


def _find_page_tables(page):
    tables = page.find_tables()
    if tables:
        return tables, False
    # 세로선이 생략된 관공서/대학 규정 표를 위해 가로선 기반 보조 탐지를 시도합니다.
    try:
        candidates = page.find_tables(table_settings={
            "vertical_strategy": "text",
            "horizontal_strategy": "lines",
            "min_words_vertical": 3,
        })
    except Exception:
        return [], False
    valid = []
    for tbl in candidates:
        extracted = tbl.extract()
        if extracted and len(extracted) >= 2 and 2 <= len(extracted[0]) <= 12:
            valid.append(tbl)
    return valid, bool(valid)


class PageHeaders(list):
    def __init__(self, headers, table, page):
        super().__init__(headers)
        self.edges = [col.bbox[0] / page.width for col in table.columns] + [table.bbox[2] / page.width]
        self.at_end = table.bbox[3] >= page.height * .78

    def continues(self, table, page):
        edges = [col.bbox[0] / page.width for col in table.columns] + [table.bbox[2] / page.width]
        if not self.at_end or table.bbox[1] > page.height * .22 or len(edges) != len(self.edges):
            return False
        if any(abs(x-y) > .025 for x, y in zip(edges, self.edges)):
            return False
        title = "".join(c["text"] for c in page.chars if c["bottom"] <= table.bbox[1])
        return not re.search(r"별표|제\s*\d+\s*조|표\s*\d+", title)


def layout_text(
    page,
    prev_headers: list[str] | None = None,
    return_headers: bool = False,
    return_complex: bool = False,
):
    from pdfplumber.utils import extract_text
    raw_tables, used_borderless = _find_page_tables(page)
    if not raw_tables:
        if return_complex:
            return None, None, False
        return (None, None) if return_headers else None

    tables = []
    last_headers = None
    has_complex_table = used_borderless
    for idx, table in enumerate(raw_tables):
        if _has_geometric_merged_cells(table):
            has_complex_table = True
        matrix = _extract_table_with_rowspans(table)
        # 페이지 첫 번째 표에만 직전 페이지 헤더 계승을 허용합니다.
        use_inherited = prev_headers if idx == 0 else None
        if isinstance(use_inherited, PageHeaders) and not use_inherited.continues(table, page):
            use_inherited = None
        rows, headers = format_rows_with_headers(matrix, inherited_headers=use_inherited)
        if rows:
            if _rows_look_broken(rows):
                has_complex_table = True
            tables.append((table.bbox, rows))
            if headers:
                last_headers = PageHeaders(headers, table, page)
    if not tables:
        if return_complex:
            return None, None, False
        return (None, None) if return_headers else None

    # Emit each table once, with the surrounding article and footer outside the grid.
    blocks = []
    prose = [[] for _ in range(len(tables) + 1)]
    for char in page.chars:
        x = (char["x0"] + char["x1"]) / 2
        y = (char["top"] + char["bottom"]) / 2
        if any(left <= x < right and top <= y < bottom for (left, top, right, bottom), _ in tables):
            continue
        prose[sum(y >= box[1] for box, _ in tables)].append(char)
    for i, chars in enumerate(prose):
        if chars:
            blocks.append(extract_text(chars).strip())
        if i < len(tables):
            blocks.extend(tables[i][1])
    joined = "\n".join(blocks)
    if return_complex:
        return joined, last_headers, has_complex_table
    return (joined, last_headers) if return_headers else joined


def page_texts_with_flags(reader, file) -> list[tuple[str, bool]]:
    """페이지별 (추출 텍스트, 복합 병합 표 존재 여부) 목록을 반환합니다."""
    import pdfplumber
    from contextlib import ExitStack
    results: list[tuple[str, bool]] = []
    with ExitStack() as stack:
        try:
            file.seek(0)
            layouts = stack.enter_context(pdfplumber.open(file)).pages
        except Exception:
            layouts = []
        prev_headers: list[str] | None = None
        for i, page in enumerate(reader.pages):
            text = None
            next_headers = None
            has_complex = False
            if i < len(layouts):
                try:
                    text, next_headers, has_complex = layout_text(
                        layouts[i], prev_headers=prev_headers, return_complex=True,
                    )
                except Exception:
                    # Some PDFs are readable only by pypdf.
                    pass
                finally:
                    layouts[i].close()
            prev_headers = next_headers
            cleaned = (text or page.extract_text() or "").replace("\x00", "").strip()
            results.append((cleaned, has_complex))
    return results


def page_texts(reader, file):
    for text, _ in page_texts_with_flags(reader, file):
        yield text


def safe_cut(text, limit):
    """Move a boundary before a table row if the row fits on its own."""
    if len(text) <= limit:
        return len(text)
    start = text.rfind("\n" + ROW, 0, limit + len(ROW)) + 1
    if start and "\n" not in text[start:limit]:
        return start
    return limit


def search_passages(text, limit=1200):
    while text:
        cut = safe_cut(text, limit)
        yield text[:cut]
        text = text[cut:]


def extract_pdf_with_complex_pages(data: bytes, *, allow_blank: bool = False) -> tuple[list[str], list[int]]:
    import json
    if len(data) > MAX_BYTES or not data.startswith(b"%PDF-"):
        raise ValueError("10MB 이하의 PDF 파일을 첨부해 주세요.")
    cmd = [sys.executable, "-I", str(Path(__file__).resolve()), "--with-complex"]
    if allow_blank:
        cmd.append("--allow-blank")
    try:
        result = subprocess.run(
            cmd,
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("PDF 분석 시간이 초과되었습니다. 파일을 나눠 주세요.") from None
    if result.returncode:
        raise ValueError("PDF를 읽지 못했습니다. 암호, 손상 여부 또는 파일 크기를 확인해 주세요.")
    output = json.loads(result.stdout)
    if "error" in output:
        raise ValueError(output["error"])
    return output["pages"], output.get("complex_pages", [])


def extract_pdf(data: bytes, *, allow_blank: bool = False) -> list[str]:
    pages, _ = extract_pdf_with_complex_pages(data, allow_blank=allow_blank)
    return pages


def read_pages(data, allow_blank=False, with_complex=False):
    from pypdf import PdfReader
    file = BytesIO(data)
    reader = PdfReader(file)
    if reader.is_encrypted:
        return {"error": "암호가 설정된 PDF는 잠금을 해제해 주세요."}
    if len(reader.pages) > 100:
        return {"error": "PDF를 100쪽 이하로 나눠 주세요."}
    pages = []
    complex_pages = []
    total = 0
    for idx, (text, has_complex) in enumerate(page_texts_with_flags(reader, file), start=1):
        total += len(text)
        if total > MAX_CHARS:
            return {"error": "PDF를 추출 본문 5만 자 이하로 나눠 주세요."}
        pages.append(text)
        if has_complex:
            complex_pages.append(idx)
    if not allow_blank and not any(pages):
        return {"error": "텍스트가 없습니다. 스캔 PDF는 OCR 처리 후 첨부해 주세요."}
    result = {"pages": pages}
    if with_complex:
        result["complex_pages"] = complex_pages
    return result


def sections(pages, size, labels=None):
    section = ""
    for number, text in enumerate(pages, 1):
        while text:
            label = f"\n[첨부 {number}쪽]\n" if not labels else f"\n[{labels[number-1][:size//3]}]\n"
            remaining = size - len(section) - len(label)
            if remaining < 200:
                yield section
                section = ""
                continue
            if section and text.startswith(ROW) and len(text.split("\n", 1)[0]) > remaining:
                yield section
                section = ""
                continue
            remaining = safe_cut(text, remaining)
            section += label + text[:remaining]
            text = text[remaining:]
    if section:
        yield section


if __name__ == "__main__":
    import json
    if sys.platform.startswith("linux"):
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    allow_blank = "--allow-blank" in sys.argv[1:]
    with_complex = "--with-complex" in sys.argv[1:]
    print(json.dumps(read_pages(sys.stdin.buffer.read(), allow_blank=allow_blank, with_complex=with_complex)))
