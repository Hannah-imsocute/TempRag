from types import SimpleNamespace
import unittest

from app.services.docling_parser import markdown_tables_to_rows, merge_page, structured_page
from app.services.pdf_review import format_rows_with_headers
from app.services.rag_service import RagService
from app.services.table_checks import annotate
from app.chats import requests_comparison


class ReviewImprovements(unittest.IsolatedAsyncioTestCase):
    def test_continued_text(self):
        headers = ["계열", "허용 여부"]
        rows, labels = format_rows_with_headers([["문과","허용"],["이과","불가"]], headers)
        self.assertEqual(labels, headers)
        self.assertEqual(rows[0], "[표 행] 계열: 문과 | 허용 여부: 허용")
        self.assertEqual(len(rows), 2)

    def test_escaped_pipe(self):
        text, _ = markdown_tables_to_rows("| 항목 | 값 |\n|---|---|\n| A\\|B | 30 |")
        self.assertIn("항목: A|B | 값: 30", text)

    def test_grid(self):
        grid = [[SimpleNamespace(column_header=not i, text=t) for t in row]
                for i, row in enumerate([["항목", "값"], ["A|B", "30"]])]
        item = SimpleNamespace(data=SimpleNamespace(grid=grid))
        doc = SimpleNamespace(iterate_items=lambda page_no: [(item, 0)])
        self.assertEqual(structured_page(doc, 1)[0], "[표 행] 항목: A|B | 값: 30")

    def test_preserve_numbers_and_prose(self):
        page = "제1조\n[표 행] 금액: 30원\n각주"
        self.assertEqual(merge_page(page, "[표 행] 금액: 40원"), page)
        self.assertEqual(merge_page(page, "[표 행] 식비: 30원"), page.replace("금액","식비"))

    def test_sums(self):
        self.assertIn("불일치", annotate("[표 행] 전공: 60학점 | 교양: 30학점 | 계: 100학점"))
        self.assertIn("항목 합 3000원", annotate("[표 행] 항목: A | 금액: 1,000원\n[표 행] 항목: B | 금액: 2000원\n[표 행] 항목: 합계 | 금액: 3000원"))
        self.assertNotIn("검산", annotate("[표 행] A: 20원 | B: 30명 | 합계: 50원"))

    def test_mode(self):
        self.assertFalse(requests_comparison("PDF 검토해줘"))
        self.assertTrue(requests_comparison("학교 규정과 비교해줘"))

    async def test_summary(self):
        calls = []
        async def generate(inputs):
            calls.append(inputs)
            yield "검토"
        rag = RagService.__new__(RagService)
        rag.settings = SimpleNamespace(max_context_chars=500)
        rag.review_chain = SimpleNamespace(astream=generate)
        events = [e async for e in rag.review("전체 검토", ["A"*390,"B"*390], False, None)]
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[-1]["attachment"], "검토\n검토")
        self.assertEqual(events[-1][0], "done")

    def test_rate_and_units(self):
        self.assertIn("계산 25.000%", annotate("[표 행] 집행액: 25원 | 예산액: 100원 | 집행률: 25%"))
        self.assertNotIn("검산", annotate("[표 행] 집행액: 25원 | 예산액: 0원 | 집행률: 25%"))

    async def test_page_selection_and_full_review(self):
        from unittest.mock import AsyncMock
        from app.services.private_documents import load
        db = AsyncMock()
        db.fetch.return_value = [dict(id=1, filename="a.pdf", pages=["one","two"], skipped=[])]
        docs = await load(db, 1, "2쪽 확인", None, [])
        self.assertEqual(docs[0].selected, {2})
        docs = await load(db, 1, "문서 전체를 검토해줘", None, [])
        self.assertIsNone(docs[0].selected)
