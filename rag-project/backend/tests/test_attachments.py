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

    def test_bounded_decompression_blocks_hwp_and_zip_bombs(self):
        import zlib
        from app.services.attachment_parser import _decompress_hwp_stream_bounded, _read_zip_member_bounded

        raw_payload = b"A" * 50_000
        comp = zlib.compressobj(level=9, wbits=-15)
        bomb = comp.compress(raw_payload) + comp.flush()
        with self.assertRaises(ValueError):
            _decompress_hwp_stream_bounded(bomb, max_bytes=10_000)
        self.assertEqual(_decompress_hwp_stream_bounded(bomb, max_bytes=60_000), raw_payload)

        buf = BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", "B" * 30_000)
        with zipfile.ZipFile(BytesIO(buf.getvalue()), "r") as zf:
            with self.assertRaises(ValueError):
                _read_zip_member_bounded(zf, "word/document.xml", remaining_budget=5_000)
            self.assertEqual(len(_read_zip_member_bounded(zf, "word/document.xml", remaining_budget=40_000)), 30_000)

    def test_prepare_image_queues_ocr_task(self):
        with patch("app.services.attachment_parser.normalize_image_bytes", return_value=b"PNGDATA"):
            item = prepare_attachment("캡쳐-1.png", b"RAWIMAGE")
        self.assertEqual(item.pages, [""])
        self.assertEqual(len(item.ocr_tasks), 1)
        self.assertEqual(item.ocr_tasks[0].image_bytes, b"PNGDATA")

    def test_prepare_scanned_pdf_queues_ocr_for_blank_pages_and_respects_budget(self):
        with patch("app.services.attachment_parser.extract_pdf_with_complex_pages", return_value=(["정상 텍스트가 충분한 1쪽 내용입니다.", "", ""], [])), \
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

    async def test_read_pdf_chunks_with_vision_only_ocrs_blank_or_broken_table_pages(self):
        rag = RagService.__new__(RagService)
        rag.settings = Settings()
        rag.ocr_image = AsyncMock(side_effect=["[표 행] 구분: 제1호 | 식비: 25,000원", "스캔 4쪽 본문"])

        fake_pages = [
            "일반 텍스트 1쪽 내용입니다 충분히 깁니다.",
            "[표 행] 등급: A+ | 취득점수: 95점 이상 | 평점: 4.50",  # 정상 표 -> 비전 OCR 건너뜀!
            "[표 행] 1열: 미기재 | 일비: 20,000원 | 식비: 미기재",  # 깨진 헤더 + 미기재 -> 선별!
            "",  # 스캔 빈 페이지 -> 선별!
        ]
        fake_splitter = type("Splitter", (), {"split_text": staticmethod(lambda text: [text] if text else [])})()
        with patch("app.services.rag_service.PdfReader") as reader_cls, \
             patch("app.services.rag_service.PDF_SPLITTER", fake_splitter), \
             patch("app.services.rag_service.page_texts_with_flags", return_value=[(p, False) for p in fake_pages]), \
             patch("app.services.attachment_parser.render_pdf_pages_to_png", return_value={2: b"P3", 3: b"P4"}) as render_mock:
            reader_cls.return_value.is_encrypted = False
            chunks = await rag.read_pdf_chunks_with_vision(b"%PDF-1.4 fake")

        render_mock.assert_called_once_with(b"%PDF-1.4 fake", [2, 3])
        self.assertEqual(rag.ocr_image.await_count, 2)
        joined = "\n".join(text for _, text in chunks)
        self.assertIn("등급: A+ | 취득점수: 95점 이상", joined)
        self.assertIn("구분: 제1호 | 식비: 25,000원", joined)
        self.assertIn("스캔 4쪽 본문", joined)


class AdvancedTableParserTests(unittest.TestCase):
    def test_multi_row_merged_header_combines_group_and_subheaders(self):
        from app.services.pdf_review import format_rows_with_headers

        matrix = [
            ["구분", "졸업학점", None, None],
            [None, "계", "전공", "교양"],
            ["4년제 학사", "130학점 이상", "90학점 이상", "25학점 이상"],
            ["전문기술석사", "27학점 이상", "", None],
        ]
        rows, headers = format_rows_with_headers(matrix)
        self.assertEqual(headers, ["구분", "졸업학점 - 계", "졸업학점 - 전공", "졸업학점 - 교양"])
        self.assertEqual(
            rows[0],
            "[표 행] 구분: 4년제 학사 | 졸업학점 - 계: 130학점 이상 | 졸업학점 - 전공: 90학점 이상 | 졸업학점 - 교양: 25학점 이상",
        )
        self.assertEqual(
            rows[1],
            "[표 행] 구분: 전문기술석사 | 졸업학점 - 계: 27학점 이상 | 졸업학점 - 전공: 미기재 | 졸업학점 - 교양: 미기재",
        )

    def test_cross_page_continuation_table_inherits_previous_headers(self):
        from app.services.pdf_review import format_rows_with_headers

        prev_headers = ["구분", "졸업학점 - 계", "졸업학점 - 전공", "졸업학점 - 교양"]
        next_page_matrix = [
            ["2년제 전문학사", "80학점 이상", "60학점 이상", "10학점 이상"],
            ["3년제 전문학사", "120학점 이상", "90학점 이상", "15학점 이상"],
        ]
        rows, headers = format_rows_with_headers(next_page_matrix, inherited_headers=prev_headers)
        self.assertEqual(headers, prev_headers)
        self.assertEqual(len(rows), 2)
        self.assertIn("구분: 2년제 전문학사 | 졸업학점 - 계: 80학점 이상", rows[0])

    def test_geometric_rowspan_inherits_only_merged_cells_and_keeps_empty_cells(self):
        from app.services.pdf_review import _extract_table_with_rowspans

        class _Row:
            def __init__(self, cells):
                self.cells = cells

        class _FakeTable:
            def __init__(self):
                # Row 0: header; Row 1: col0 spans y=20..60 (covers row1 y=20..40 and row2 y=40..60)
                # Row 2: col0 is None (merged!), col2 has its own box (40..60) with empty text (genuinely empty!)
                self.rows = [
                    _Row([(0, 0, 50, 20), (50, 0, 100, 20), (100, 0, 150, 20)]),
                    _Row([(0, 20, 50, 60), (50, 20, 100, 40), (100, 20, 150, 40)]),
                    _Row([None, (50, 40, 100, 60), (100, 40, 150, 60)]),
                ]

            def extract(self):
                return [
                    ["구분", "학제", "비고"],
                    ["전문학사", "2년제", "80학점"],
                    [None, "3년제", ""],
                ]

        resolved = _extract_table_with_rowspans(_FakeTable())
        # col0 of row 2 was geometrically merged -> inherited "전문학사"
        self.assertEqual(resolved[2][0], "전문학사")
        # col2 of row 2 had its own bordered box -> stays empty (becomes "미기재" in format_rows)
        self.assertEqual(resolved[2][2], "")

    def test_docling_markdown_tables_convert_to_structured_rows_and_strip_image_comments(self):
        from app.services.docling_parser import markdown_tables_to_rows

        md = "\n".join([
            "## 별표 7 국내여비 지급 기준",
            "<!-- image -->",
            "| 구분 | 철도운임 | 일비(1일당) | 식비(1일당) |",
            "| --- | --- | --- | --- |",
            "| 제1호 | KTX 일반실 | 20,000원 | 25,000원 |",
            "| 제2호 | KTX 일반실 | 20,000원 | 20,000원 |",
        ])
        text, headers = markdown_tables_to_rows(md)
        self.assertNotIn("<!-- image -->", text)
        self.assertEqual(headers, ["구분", "철도운임", "일비(1일당)", "식비(1일당)"])
        self.assertIn(
            "[표 행] 구분: 제1호 | 철도운임: KTX 일반실 | 일비(1일당): 20,000원 | 식비(1일당): 25,000원",
            text,
        )
        self.assertIn(
            "[표 행] 구분: 제2호 | 철도운임: KTX 일반실 | 일비(1일당): 20,000원 | 식비(1일당): 20,000원",
            text,
        )

    def test_extract_pdf_pages_for_indexing_refines_only_complex_merged_pages(self):
        from app.services.docling_parser import group_contiguous_pages
        from app.services.pdf_review import _has_geometric_merged_cells
        from app.services.rag_service import extract_pdf_pages_for_indexing

        self.assertEqual(group_contiguous_pages([31, 32, 33, 39]), [(31, 33), (39, 39)])

        class _Row:
            def __init__(self, cells):
                self.cells = cells

        simple_tbl = type("T", (), {"rows": [_Row([(0, 0, 10, 10), (10, 0, 20, 10)])]})()
        merged_tbl = type("T", (), {"rows": [_Row([(0, 0, 10, 10), None])]})()
        self.assertFalse(_has_geometric_merged_cells(simple_tbl))
        self.assertTrue(_has_geometric_merged_cells(merged_tbl))

        fake_reader = type("Reader", (), {"is_encrypted": False})()
        flagged = [("1쪽 일반 본문", False), ("2쪽 단순 표", False), ("3쪽 병합 별표(깨짐)", True)]
        with patch("app.services.rag_service.PdfReader", return_value=fake_reader), \
             patch("app.services.rag_service.page_texts_with_flags", return_value=flagged), \
             patch("app.services.docling_parser.extract_specific_pdf_pages_docling", return_value={3: "[표 행] 항목: 식비 | 금액: 100원"}) as docling_mock:
            pages = extract_pdf_pages_for_indexing(BytesIO(b"%PDF-1.4"), filename="test.pdf")
        docling_mock.assert_called_once_with(b"%PDF-1.4", [3], filename="test.pdf", fast=False)
        self.assertEqual(pages, ["1쪽 일반 본문", "2쪽 단순 표", "3쪽 병합 별표(깨짐)\n[표 행] 항목: 식비 | 금액: 100원"])

        # 11~25쪽 복합 표는 자동으로 fast=True(TableFormer FAST) 모드로 전환되는지 검증
        medium_flagged = [(f"{i}쪽 표", True) for i in range(1, 13)]
        with patch("app.services.rag_service.PdfReader", return_value=fake_reader), \
             patch("app.services.rag_service.page_texts_with_flags", return_value=medium_flagged), \
             patch("app.services.docling_parser.extract_specific_pdf_pages_docling", return_value={}) as fast_mock:
            extract_pdf_pages_for_indexing(BytesIO(b"%PDF-1.4"), filename="medium.pdf")
        self.assertEqual([call.kwargs["fast"] for call in fast_mock.call_args_list], [True, False])
        self.assertEqual(fast_mock.call_args.args[1], list(range(1, 13)))

        # 대형 문서는 10쪽씩 분석하고 결과가 없으면 원문을 보존합니다.
        giant_flagged = [(f"{i}쪽 결재표", True) for i in range(1, 31)]
        with patch("app.services.rag_service.PdfReader", return_value=fake_reader), \
             patch("app.services.rag_service.page_texts_with_flags", return_value=giant_flagged), \
             patch("app.services.docling_parser.extract_specific_pdf_pages_docling", return_value={}) as batch_mock:
            giant_pages = extract_pdf_pages_for_indexing(BytesIO(b"%PDF-1.4"), filename="giant.pdf")
        self.assertEqual([c.args[1] for c in batch_mock.call_args_list if c.kwargs["fast"]],
                         [list(range(n, n+10)) for n in (1, 11, 21)])
        self.assertEqual(giant_pages, [text for text, _ in giant_flagged])
        self.assertEqual(len(giant_pages), 30)

        with patch("app.services.rag_service.PdfReader", return_value=fake_reader), \
             patch("app.services.rag_service.page_texts_with_flags", return_value=flagged), \
             patch("app.services.docling_parser.extract_specific_pdf_pages_docling", side_effect=RuntimeError("boom")):
            pages = extract_pdf_pages_for_indexing(BytesIO(b"%PDF-1.4"), filename="test.pdf")
        self.assertEqual(pages, ["1쪽 일반 본문", "2쪽 단순 표", "3쪽 병합 별표(깨짐)"])


if __name__ == "__main__":
    unittest.main()
