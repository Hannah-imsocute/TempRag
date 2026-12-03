import json
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from app.config import Settings
from app.schemas import RetrievedChunk
from app.services.ollama_service import OllamaService
from app.services.query_analysis import Document, resolve_source_groups
from app.services.rag_service import RagService


def plan(intent="FOLLOW_UP", scope="PREVIOUS_DOCUMENTS", names=(), query="A 사업 결제 방법"):
    return {
        "intent": intent, "retrieval_scope": scope, "target_document_names": list(names),
        "search_query": query, "needs_retrieval": scope != "NONE",
        "requires_clarification": intent == "CLARIFICATION", "clarification_question": None,
    }


class ContextualRagTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a, self.b, self.c = [Document(uuid4(), f"{name} 사업 설명서.pdf", False) for name in "ABC"]
        self.documents = [self.a, self.b, self.c]
        self.weaviate = AsyncMock()
        self.weaviate.legacy_chunk_ids.return_value = {}
        self.weaviate.search.side_effect = self.search
        self.calls = []
        self.history = [{"role": "user", "content": "A 사업 설명서를 설명해 줘."}]
        self.sources = [[{"title": self.a.filename}]]
        self.analysis = plan()
        self.empty = set()

    async def search(self, vector, limit, documents, legacy_ids):
        return [
            RetrievedChunk(f"{document.filename}의 근거", document.filename, "1", 0.1, document.id)
            for document in documents if document.id not in self.empty
        ]

    async def run_stream(self, question="결제 방법은?"):
        async def ollama(request):
            body = json.loads(request.content)
            self.calls.append(body)
            if request.url.path == "/api/embed":
                return httpx.Response(200, json={"embeddings": [[1.0, 0.0]]})
            if body["stream"]:
                return httpx.Response(200, text='{"message":{"content":"답변"},"done":true}\n')
            if self.analysis == "timeout":
                raise httpx.ReadTimeout("test timeout")
            content = json.dumps(self.analysis) if isinstance(self.analysis, dict) else self.analysis
            return httpx.Response(200, json={"message": {"content": content}})

        async def visible(chunks):
            return chunks

        async with httpx.AsyncClient(base_url="http://ollama.test", transport=httpx.MockTransport(ollama)) as http:
            rag = RagService(OllamaService(http, "embed", "chat"), self.weaviate, Settings())
            return [
                (event, data)
                async for event, data in rag.stream(
                    question, self.history, self.sources, AsyncMock(return_value=self.documents), visible,
                )
            ]

    def searched(self):
        return [call.args[2] for call in self.weaviate.search.await_args_list]

    async def test_follow_up_rewrites_before_embedding_and_preserves_original_question(self):
        events = await self.run_stream("카드도 가능해?")
        self.assertEqual(self.searched(), [[self.a]])
        self.assertIn("format", self.calls[0])
        self.assertEqual(self.calls[1]["input"], ["A 사업 결제 방법"])
        self.assertIn("카드도 가능해?", self.calls[2]["messages"][-1]["content"])
        self.assertIn(str(self.a.id), str(dict(events)["sources"]))
        self.assertEqual(events[-1][0], "done")

    async def test_document_switch(self):
        self.analysis = plan("DOCUMENT_SWITCH", "SPECIFIC_DOCUMENTS", ["B 사업"], "B 사업의 신청 기간")
        await self.run_stream("B 사업은?")
        self.assertEqual(self.searched(), [[self.b]])

    async def test_prior_document_reference(self):
        self.sources.append([{"document_id": str(self.b.id)}])
        self.analysis = plan("FOLLOW_UP", "SPECIFIC_DOCUMENTS", ["A 사업"])
        await self.run_stream("아까 첫 번째 사업은?")
        self.assertEqual(self.searched(), [[self.a]])

    async def test_compare_retrieves_evidence_independently(self):
        self.analysis = plan("DOCUMENT_COMPARE", "MULTIPLE_DOCUMENTS", ["A 사업", "B 사업"])
        events = await self.run_stream("두 사업의 차이는?")
        self.assertEqual(self.searched(), [[self.a], [self.b]])
        self.assertEqual(len([call for call in self.calls if "input" in call]), 1)
        self.assertEqual([source["title"] for source in dict(events)["sources"]["items"]],
                         [self.a.filename, self.b.filename])

    async def test_compare_reports_missing_evidence(self):
        self.analysis = plan("DOCUMENT_COMPARE", "MULTIPLE_DOCUMENTS", ["A 사업", "B 사업"])
        self.empty.add(self.b.id)
        await self.run_stream()
        self.assertIn(f"근거가 없는 요청 문서: {self.b.filename}", self.calls[-1]["messages"][-1]["content"])

    async def test_change_to_new_topic(self):
        self.analysis = plan("NEW_TOPIC", "SPECIFIC_DOCUMENTS", ["C 사업"])
        await self.run_stream("C 사업의 지원 조건은?")
        self.assertEqual(self.searched(), [[self.c]])

    async def test_global_search(self):
        self.analysis = plan("GLOBAL_SEARCH", "ALL_DOCUMENTS")
        await self.run_stream("전체 사업 중 가장 저렴한 것은?")
        self.assertEqual(self.searched(), [self.documents])
        self.assertIn("전체 문서에 대한 비교로 단정하지 마세요", self.calls[-1]["messages"][0]["content"])

    async def test_general_chat_and_refinement_skip_embedding(self):
        for intent in ("GENERAL_CHAT", "ANSWER_REFINEMENT"):
            with self.subTest(intent=intent):
                self.calls.clear()
                self.analysis = plan(intent, "NONE", query="")
                await self.run_stream()
                self.assertEqual(len(self.calls), 2)
                self.assertTrue(all("messages" in call for call in self.calls))
        self.weaviate.search.assert_not_awaited()

    async def test_no_hits_never_broadens_scope(self):
        self.empty.add(self.a.id)
        events = await self.run_stream()
        self.assertEqual(self.searched(), [[self.a]])
        self.assertIn("찾지 못했습니다", dict(events)["delta"]["text"])

    async def test_invalid_plan_and_timeout_do_not_search(self):
        for invalid in ("invalid JSON", "timeout", plan("FOLLOW_UP", "ALL_DOCUMENTS")):
            with self.subTest(invalid=invalid):
                self.analysis = invalid
                events = await self.run_stream()
                self.assertIn("구체적으로", dict(events)["delta"]["text"])
                self.assertEqual(events[-1][0], "done")
        self.weaviate.search.assert_not_awaited()

    async def test_unavailable_and_ambiguous_names_require_clarification(self):
        self.documents.append(Document(uuid4(), "A 사업 안내.pdf", False))
        for names in (["없는 사업"], ["A 사업"]):
            with self.subTest(names=names):
                self.analysis = plan("NEW_TOPIC", "SPECIFIC_DOCUMENTS", names)
                self.assertIn("구체적으로", dict(await self.run_stream())["delta"]["text"])
        self.weaviate.search.assert_not_awaited()

    async def test_ambiguous_previous_sources_require_clarification(self):
        self.sources = [[{"title": self.a.filename}, {"title": self.b.filename}]]
        self.assertIn("구체적으로", dict(await self.run_stream())["delta"]["text"])
        self.weaviate.search.assert_not_awaited()

    def test_stale_uuid_does_not_resolve_by_title(self):
        self.assertEqual(resolve_source_groups([
            [{"document_id": str(uuid4()), "title": self.a.filename}],
        ], self.documents), [[]])

    async def test_stale_latest_source_does_not_reuse_older_document(self):
        self.sources.append([{"document_id": str(uuid4()), "title": self.b.filename}])
        self.assertIn("구체적으로", dict(await self.run_stream())["delta"]["text"])
        self.weaviate.search.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
