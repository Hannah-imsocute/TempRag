import importlib.util
from io import BytesIO
from pathlib import Path
import struct
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4
import zipfile

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _stub_missing_deps() -> None:
    def missing(name: str) -> bool:
        return name not in sys.modules and importlib.util.find_spec(name) is None

    if missing("httpx"):
        mod = types.ModuleType("httpx")
        mod.HTTPError = type("HTTPError", (Exception,), {})
        mod.Timeout = lambda *args, **kwargs: None
        sys.modules["httpx"] = mod
    if missing("pydantic"):
        mod = types.ModuleType("pydantic")
        mod.BaseModel = type("BaseModel", (), {})
        mod.Field = lambda *args, **kwargs: None
        sys.modules["pydantic"] = mod
    if missing("ollama"):
        mod = types.ModuleType("ollama")
        mod.ResponseError = type("ResponseError", (Exception,), {"status_code": None})
        sys.modules["ollama"] = mod
    if missing("pypdf"):
        mod = types.ModuleType("pypdf")
        mod.PdfReader = object
        sys.modules["pypdf"] = mod
    if missing("langchain_core"):
        class _DummyPipe:
            def __or__(self, other):
                return self

        class _DummyPrompt(_DummyPipe):
            @classmethod
            def from_messages(cls, messages):
                inst = cls()
                inst.messages = messages
                return inst

        lc_core = types.ModuleType("langchain_core")
        lc_parsers = types.ModuleType("langchain_core.output_parsers")
        lc_parsers.StrOutputParser = _DummyPipe
        lc_prompts = types.ModuleType("langchain_core.prompts")
        lc_prompts.ChatPromptTemplate = _DummyPrompt
        lc_prompts.MessagesPlaceholder = lambda name: ("placeholder", name)
        sys.modules["langchain_core"] = lc_core
        sys.modules["langchain_core.output_parsers"] = lc_parsers
        sys.modules["langchain_core.prompts"] = lc_prompts
    if missing("langchain_ollama"):
        mod = types.ModuleType("langchain_ollama")
        mod.ChatOllama = lambda *args, **kwargs: object()
        mod.OllamaEmbeddings = lambda *args, **kwargs: object()
        sys.modules["langchain_ollama"] = mod
    if missing("langchain_text_splitters"):
        mod = types.ModuleType("langchain_text_splitters")
        mod.CharacterTextSplitter = lambda *args, **kwargs: object()
        sys.modules["langchain_text_splitters"] = mod
    if missing("weaviate"):
        weaviate_mod = types.ModuleType("weaviate")
        weaviate_mod.WeaviateAsyncClient = object
        classes_mod = types.ModuleType("weaviate.classes")
        config_mod = types.ModuleType("weaviate.classes.config")
        config_mod.DataType = object
        config_mod.Property = object
        data_mod = types.ModuleType("weaviate.classes.data")
        data_mod.DataObject = object
        query_mod = types.ModuleType("weaviate.classes.query")
        query_mod.Filter = object
        query_mod.HybridFusion = types.SimpleNamespace(RELATIVE_SCORE="relative_score")
        query_mod.MetadataQuery = object
        exc_mod = types.ModuleType("weaviate.exceptions")
        exc_mod.UnexpectedStatusCodeError = type("UnexpectedStatusCodeError", (Exception,), {})
        sys.modules["weaviate"] = weaviate_mod
        sys.modules["weaviate.classes"] = classes_mod
        sys.modules["weaviate.classes.config"] = config_mod
        sys.modules["weaviate.classes.data"] = data_mod
        sys.modules["weaviate.classes.query"] = query_mod
        sys.modules["weaviate.exceptions"] = exc_mod


_stub_missing_deps()

from app.config import Settings
from app.schemas import RetrievedChunk
from app.services.attachment_parser import (
    PendingOcrPage,
    PreparedAttachment,
    decode_hwp_para_text,
    extract_docx,
    extract_hwpx,
    extract_plain_text,
    flatten_prepared_pages,
    parse_hwp5_section,
    prepare_attachment,
)
from app.services.rag_service import RagService


def _make_docx(paragraphs: list[str], table: list[list[str]] | None = None) -> bytes:
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body_xml = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    if table:
        rows_xml = ""
        for row in table:
            cells_xml = "".join(
                f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in row
            )
            rows_xml += f"<w:tr>{cells_xml}</w:tr>"
        body_xml += f"<w:tbl>{rows_xml}</w:tbl>"
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{w_ns}"><w:body>{body_xml}</w:body></w:document>'
    )
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


def _make_hwpx(paragraphs: list[str], table: list[list[str]] | None = None) -> bytes:
    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    parts = [f"<hp:p><hp:run><hp:t>{p}</hp:t></hp:run></hp:p>" for p in paragraphs]
    if table:
        rows_xml = ""
        for row in table:
            cells_xml = "".join(
                f"<hp:tc><hp:subList><hp:p><hp:run><hp:t>{cell}</hp:t></hp:run></hp:p></hp:subList></hp:tc>"
                for cell in row
            )
            rows_xml += f"<hp:tr>{cells_xml}</hp:tr>"
        parts.append(f"<hp:p><hp:run><hp:tbl>{rows_xml}</hp:tbl></hp:run></hp:p>")
    sec_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" xmlns:hp="{hp}">'
        f'{"".join(parts)}</hs:sec>'
    )
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Contents/section0.xml", sec_xml.encode("utf-8"))
    return buf.getvalue()


def _pack_hwp_record(tag_id: int, level: int, payload: bytes) -> bytes:
    size = len(payload)
    header = (tag_id & 0x3FF) | ((level & 0x3FF) << 10) | ((size & 0xFFF) << 20)
    return struct.pack("<I", header) + payload


class AttachmentParserTests(unittest.TestCase):
    def test_extract_docx_with_table(self):
        data = _make_docx(
            ["2026 스타트업 서밋 참가 운영계획"],
            [["항목", "금액", "비고"], ["간식비", "5,000원", ""]],
        )
        pages = extract_docx(data)
        self.assertEqual(len(pages), 1)
        self.assertIn("2026 스타트업 서밋 참가 운영계획", pages[0])
        self.assertIn("[표 행] 항목: 간식비 | 금액: 5,000원 | 비고: 미기재", pages[0])

    def test_extract_hwpx_with_table(self):
        data = _make_hwpx(
            ["신산업 앵커 사업 결과보고서"],
            [["비목", "집행액"], ["식사비", "10,000원"]],
        )
        pages = extract_hwpx(data)
        self.assertEqual(len(pages), 1)
        self.assertIn("신산업 앵커 사업 결과보고서", pages[0])
        self.assertIn("[표 행] 비목: 식사비 | 집행액: 10,000원", pages[0])

    def test_hwp5_record_and_table_decoding(self):
        # 확장 제어 문자(코드 11, 16바이트)를 건너뛰고 한글 본문을 정확히 디코딩하는지 검증
        raw_para = struct.pack("<H", 11) + (b"\x00" * 14) + "운영계획서 본문".encode("utf-16le")
        self.assertEqual(decode_hwp_para_text(raw_para), "운영계획서 본문")

        # TABLE + LIST_HEADER + PARA_TEXT 바이너리 스트림 구성
        stream = bytearray()
        stream += _pack_hwp_record(67, 0, "기안 제목".encode("utf-16le"))
        stream += _pack_hwp_record(77, 1, struct.pack("<IHH", 0, 2, 2))
        cells = [(0, 0, "항목"), (0, 1, "단가"), (1, 0, "다과비"), (1, 1, "4,000원")]
        for r_addr, c_addr, text in cells:
            stream += _pack_hwp_record(72, 1, struct.pack("<IIHH", 0, 0, c_addr, r_addr))
            stream += _pack_hwp_record(67, 2, text.encode("utf-16le"))

        parsed = parse_hwp5_section(bytes(stream))
        self.assertIn("기안 제목", parsed)
        self.assertIn("[표 행] 항목: 다과비 | 단가: 4,000원", parsed)

    def test_plain_text_cp949_and_utf8(self):
        self.assertEqual(extract_plain_text("한글 규정 검토".encode("cp949")), ["한글 규정 검토"])
        self.assertEqual(extract_plain_text("UTF-8 텍스트".encode("utf-8")), ["UTF-8 텍스트"])

    def test_unsupported_extension_raises(self):
        with self.assertRaises(ValueError):
            prepare_attachment("malware.exe", b"MZ1234")

    def test_prepare_image_queues_ocr_task(self):
        with patch("app.services.attachment_parser.normalize_image_bytes", return_value=b"PNGDATA"):
            item = prepare_attachment("캡쳐-1.png", b"RAWIMAGE")
        self.assertEqual(item.pages, [""])
        self.assertEqual(len(item.ocr_tasks), 1)
        self.assertEqual(item.ocr_tasks[0].image_bytes, b"PNGDATA")

    def test_prepare_scanned_pdf_queues_ocr_for_blank_pages_and_respects_budget(self):
        with patch("app.services.attachment_parser.extract_pdf", return_value=["정상 텍스트가 충분한 1쪽 내용입니다.", "", ""]), \
             patch("app.services.attachment_parser.render_pdf_pages_to_png", return_value={1: b"PAGE2_PNG"}) as render_mock:
            item = prepare_attachment("스캔기안.pdf", b"%PDF-1.4 fake", remaining_ocr_budget=1)
        render_mock.assert_called_once_with(b"%PDF-1.4 fake", [1])
        self.assertEqual(len(item.ocr_tasks), 1)
        self.assertEqual(item.ocr_tasks[0].page_index, 1)
        self.assertEqual(item.skipped_ocr_pages, [3])

    def test_flatten_prepared_pages_labels_multiple_files(self):
        a = PreparedAttachment(filename="운영계획.hwp", pages=["계획 본문"])
        b = PreparedAttachment(filename="첨부1.pdf", pages=["1쪽 내용", "2쪽 내용"])
        merged = flatten_prepared_pages([a, b])
        self.assertEqual(len(merged), 3)
        self.assertIn("[첨부파일: 운영계획.hwp]", merged[0])
        self.assertIn("[첨부파일: 첨부1.pdf · 2쪽]", merged[2])


class VisionReviewPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_review_attachments_runs_vision_ocr_then_compares_with_regulations(self):
        rag = RagService.__new__(RagService)
        rag.settings = Settings()
        captured_inputs = []

        async def fake_astream(inputs):
            captured_inputs.append(inputs)
            yield "검토 완료 [[1]]"

        rag.review_chain = type("Chain", (), {"astream": staticmethod(fake_astream)})()
        rag.ocr_image = AsyncMock(return_value="[표 행] 항목: 간식비 | 단가: 6,000원")
        rag.embed = AsyncMock(return_value=[[0.1, 0.2]])
        rag.weaviate = AsyncMock()
        rag.weaviate.search.return_value = [
            RetrievedChunk("학생 간식비 5,000원 이내", "지침.pdf", "35", 0.1, uuid4())
        ]

        attachment = PreparedAttachment(
            filename="캡쳐.png",
            pages=[""],
            ocr_tasks=[PendingOcrPage(page_index=0, label="캡쳐.png", image_bytes=b"PNG")],
        )

        async def visible(chunks):
            return chunks

        events = [
            item async for item in rag.review_attachments("검토해 줘", [attachment], True, visible)
        ]
        rag.ocr_image.assert_awaited_once_with(b"PNG")
        self.assertTrue(any(ev == "status" and "이미지·스캔" in data["message"] for ev, data in events))
        self.assertIn("간식비", captured_inputs[0]["attachment"])
        self.assertIn("5,000원", captured_inputs[0]["context"])
        self.assertEqual(events[-1][0], "done")

    async def test_review_expands_core_regulation_queries_when_chain_present(self):
        rag = RagService.__new__(RagService)
        rag.settings = Settings()

        async def fake_expand(inputs):
            return "1. 수업운영규정 출석인정 공결 사유 절차\n2. 문서관리규정 협조전 결재"

        async def fake_astream(inputs):
            yield "검토 결과 [[1]]"

        rag.review_expand_chain = type("Expand", (), {"ainvoke": staticmethod(fake_expand)})()
        rag.review_chain = type("Chain", (), {"astream": staticmethod(fake_astream)})()
        rag.embed = AsyncMock(return_value=[[0.1], [0.2], [0.3]])
        rag.weaviate = AsyncMock()
        rag.weaviate.search.return_value = [
            RetrievedChunk("출석인정 사유", "3-4-16 수업운영규정.pdf", "5", 0.1, uuid4())
        ]

        async def visible(chunks):
            return chunks

        events = [
            item async for item in rag.review("검토해 줘", ["협조전 수업 결손 출석 인정 요청"], True, visible)
        ]
        embedded_queries = rag.embed.await_args.args[0]
        self.assertTrue(any("수업운영규정 출석인정" in q for q in embedded_queries))
        self.assertEqual(events[-1][0], "done")


if __name__ == "__main__":
    unittest.main()
