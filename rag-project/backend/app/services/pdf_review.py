"""Shared PDF layout extraction and resource-limited chat attachment processing."""
from io import BytesIO
from pathlib import Path
import subprocess
import sys

MAX_BYTES = 10 * 1024 * 1024
MAX_CHARS = 50000


ROW = "[표 행] "


def format_rows(matrix):
    """Keep empty cells in their original columns. Never forward-fill merged cells."""
    if len(matrix) < 2 or len(matrix[0]) < 2:
        return []
    headers = [" ".join((cell or "").split()) for cell in matrix[0]]
    if not any(headers):
        return []
    labels = [h if h and headers.count(h) == 1 else f"{i}열 {h}".strip()
              for i, h in enumerate(headers, 1)]
    rows = []
    for row in matrix[1:]:
        if not any(row):
            continue
        values = [" ".join((cell or "").split()) or "미기재" for cell in row]
        rows.append(ROW + " | ".join(f"{h}: {v}" for h, v in zip(labels, values, strict=True)))
    return rows


def layout_text(page):
    from pdfplumber.utils import extract_text
    tables = []
    for table in page.find_tables():
        rows = format_rows(table.extract())
        if rows:
            tables.append((table.bbox, rows))
    if not tables:
        return None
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
    return "\n".join(blocks)


def page_texts(reader, file):
    import pdfplumber
    from contextlib import ExitStack
    with ExitStack() as stack:
        try:
            file.seek(0)
            layouts = stack.enter_context(pdfplumber.open(file)).pages
        except Exception:
            layouts = []
        for i, page in enumerate(reader.pages):
            text = None
            if i < len(layouts):
                try:
                    text = layout_text(layouts[i])
                except Exception:
                    # Some PDFs are readable only by pypdf.
                    pass
                finally:
                    layouts[i].close()
            yield (text or page.extract_text() or "").replace("\x00", "").strip()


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


def extract_pdf(data: bytes, *, allow_blank: bool = False) -> list[str]:
    import json
    if len(data) > MAX_BYTES or not data.startswith(b"%PDF-"):
        raise ValueError("10MB 이하의 PDF 파일을 첨부해 주세요.")
    cmd = [sys.executable, "-I", str(Path(__file__).resolve())]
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
    return output["pages"]


def read_pages(data, allow_blank=False):
    from pypdf import PdfReader
    file = BytesIO(data)
    reader = PdfReader(file)
    if reader.is_encrypted:
        return {"error": "암호가 설정된 PDF는 잠금을 해제해 주세요."}
    if len(reader.pages) > 100:
        return {"error": "PDF를 100쪽 이하로 나눠 주세요."}
    pages = []
    total = 0
    for text in page_texts(reader, file):
        total += len(text)
        if total > MAX_CHARS:
            return {"error": "PDF를 추출 본문 5만 자 이하로 나눠 주세요."}
        pages.append(text)
    if not allow_blank and not any(pages):
        return {"error": "텍스트가 없습니다. 스캔 PDF는 OCR 처리 후 첨부해 주세요."}
    return {"pages": pages}


def sections(pages, size):
    section = ""
    for number, text in enumerate(pages, 1):
        while text:
            label = f"\n[첨부 {number}쪽]\n"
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
    print(json.dumps(read_pages(sys.stdin.buffer.read(), allow_blank=allow_blank)))
