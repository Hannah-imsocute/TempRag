import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx

from app.config import Settings
from app.conversation_state import ConversationState, PastAnswer, recent_answers
from app.schemas import Document, RetrievedChunk
from app.services.query_analysis import plan_turn, restore_state, rewrite_turn
from app.services.rag_service import RagService


class RetrievalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a, self.b, self.org = [
            Document(uuid4(), name, False) for name in ("A 사업 설명서.pdf", "B 사업 설명서.pdf", "학사 운영.pdf")
        ]
        self.docs = [self.a, self.b, self.org]
        self.prior = ConversationState("A 사업", (), "A 사업의 신청 기간은?", (self.a.id,), status="answered")
        self.ollama = Mock()
        self.ollama.embed = AsyncMock(return_value=[1.0, 0.0])
        self.ollama.rewrite = AsyncMock(return_value='{"search_query":"A 사업의 결제 방법은?"}')
        self.weaviate = AsyncMock()
        self.rag = RagService(self.ollama, self.weaviate, Settings())
        self.rows = {}
        self.weaviate.search.side_effect = self.search

    async def search(self, vector, limit, documents, max_distance):
        return [chunk for doc in documents for chunk in self.rows.get(doc.id, [])]

    def add_chunk(self, doc, text, distance=0.12):
        chunk = RetrievedChunk(text, doc.filename, "1", distance, doc.id, doc.filename)
        self.rows.setdefault(doc.id, []).append(chunk)

    def stages(self):
        return [[doc.id for doc in call.args[2]] for call in self.weaviate.search.await_args_list]

    def plan(self, question, state=None, history=()):
        return plan_turn(question, state or self.prior, self.docs, list(history))

    async def retrieve_turn(self, turn):
        async def visible(chunks):
            return chunks
        return await self.rag.retrieve(turn, self.docs, visible)

    async def test_standalone_questions_go_directly_to_search_even_after_another_topic(self):
        for state in (ConversationState(), self.prior):
            for question in ("한국어 교육센터장은 어떻게 되나요?", "휴학 신청 조건은 무엇인가요?",
                             "장학금 지급 기준은 무엇인가요?", "교직원의 휴가 규정은 무엇인가요?"):
                turn = await rewrite_turn(self.plan(question, state), state, self.ollama)
                await self.retrieve_turn(turn)
                self.ollama.embed.assert_awaited_with(question)
                self.assertEqual(self.stages()[-1], [doc.id for doc in self.docs])
        self.ollama.rewrite.assert_not_awaited()

    async def test_follow_up_falls_back_on_missing_relevant_evidence_with_one_embedding(self):
        self.add_chunk(self.a, "A 사업 연혁에는 1992년 개소라고 적혀 있다.")
        self.add_chunk(self.org, "A 사업 결제 방법은 카드 결제이다.")
        self.add_chunk(self.b, "B 사업 결제 방법은 송금이다.")
        turn = await rewrite_turn(self.plan("결제 방법은?"), self.prior, self.ollama)
        found = await self.retrieve_turn(turn)
        self.assertEqual([c.document_id for c in found], [self.org.id])
        self.assertEqual(self.stages(), [[self.a.id], [self.b.id, self.org.id]])
        self.ollama.embed.assert_awaited_once_with(turn.query)
        self.ollama.rewrite.assert_awaited_once()

    async def test_matching_prior_evidence_skips_second_search(self):
        self.add_chunk(self.a, "카드 결제가 가능하다.")
        await self.retrieve_turn(self.plan("결제 방법은?"))
        self.assertEqual(self.stages(), [[self.a.id]])

    async def test_bad_rewrite_still_searches_the_right_topic(self):
        for output in ("{}", "invalid json", '{"search_query":"B 사업의 신청 기간은?"}',
                       '{"search_query":"A 사업과 B 사업의 결제 방법은?"}', httpx.ReadTimeout("timeout")):
            self.ollama.rewrite.side_effect = output if isinstance(output, Exception) else None
            self.ollama.rewrite.return_value = output
            turn = self.plan("결제 방법은?")
            actual = await rewrite_turn(turn, self.prior, self.ollama)
            self.assertEqual(actual.query, turn.query)
            await self.retrieve_turn(actual)
            self.ollama.embed.assert_awaited_with(turn.query)

    async def test_switch_inherits_attribute_and_excludes_previous_subject_when_widening(self):
        self.add_chunk(self.a, "A 사업의 신청 기간은 4월이다.")
        turn = self.plan("B 사업은?")
        self.assertEqual(turn.preferred_ids, (self.b.id,))
        self.assertIn("신청 기간", turn.query)
        self.assertNotIn("A 사업", turn.query)
        self.assertEqual(await self.retrieve_turn(turn), [])
        state = turn.state("no_evidence")
        follow_up = self.plan("그러면 조건은?", state)
        self.assertIn("B 사업", follow_up.query)
        self.assertEqual(follow_up.preferred_ids, ())

    async def test_strict_scope_persists_for_followups_and_resets_for_a_new_topic(self):
        turn = self.plan("A 사업 설명서를 기준으로 답변해 줘.")
        state = turn.state("answered", (self.a.id,))
        follow_up = self.plan("결제 방법은?", state)
        await self.retrieve_turn(follow_up)
        self.assertEqual(self.stages(), [[self.a.id]])
        self.assertEqual(follow_up.restricted_ids, (self.a.id,))
        self.assertEqual(self.plan("교직원 휴가 신청 방법은?", state).restricted_ids, ())

    def test_clarification_only_for_explicit_ambiguity_and_handles_reply(self):
        self.docs.append(Document(uuid4(), "A 사업 지침.pdf", False))
        unclear = self.plan("A 사업 문서에서만 결제 방법을 찾아 줘.")
        self.assertEqual(unclear.mode, "clarify")
        self.assertIn("A 사업 설명서.pdf", unclear.notice)
        self.assertIn("A 사업 지침.pdf", unclear.notice)
        reply = self.plan("A 사업 설명서.pdf", unclear.state("clarify"))
        self.assertEqual(reply.restricted_ids, (self.a.id,))
        self.assertIn("결제 방법", reply.query)
        self.assertEqual(self.plan("없는 설명서에서만 찾아 줘").mode, "clarify")
        self.assertEqual(self.plan("새로운 센터장은 어떻게 임명되나요?").mode, "search")
        self.assertEqual(self.plan("성적을 기준으로 장학금을 답변해 줘.").mode, "search")
        self.assertEqual(self.plan("전체 문서에서만 찾아 줘.").mode, "search")

    def test_deleted_documents_are_checked_again(self):
        old_id = uuid4()
        pinned = replace(self.prior, active_document_ids=(old_id,))
        self.assertEqual(self.plan("결제 방법은?", pinned).mode, "clarify")
        soft = replace(self.prior, last_referenced_document_ids=(old_id,))
        self.assertEqual(self.plan("결제 방법은?", soft).preferred_ids, ())

    async def test_compare_searches_each_document_and_alternates_even_when_scores_differ(self):
        for _ in range(4):
            self.add_chunk(self.a, "A 사업 신청 조건", 0.01)
        self.add_chunk(self.b, "B 사업 신청 조건", 0.26)
        turn = self.plan("A 사업과 B 사업을 비교해 줘.")
        found = await self.retrieve_turn(turn)
        self.assertEqual(self.stages(), [[self.a.id], [self.b.id]])
        self.assertEqual([chunk.document_id for chunk in found[:2]], [self.a.id, self.b.id])
        self.ollama.embed.assert_awaited_once()

    def test_implicit_comparison_uses_recent_answered_documents(self):
        answers = [PastAnswer("B", "...", (self.b.id,)), PastAnswer("A", "...", (self.a.id,))]
        turn = self.plan("두 규정의 신청 조건을 비교해 줘.", history=answers)
        self.assertEqual(set(turn.restricted_ids), {self.a.id, self.b.id})
        turn = self.plan("두 규정의 신청 조건을 비교해 줘.", replace(self.prior, status="incomplete"), answers)
        self.assertEqual(turn.mode, "clarify")

    async def test_distance_and_ready_check_can_exclude_every_hit(self):
        self.add_chunk(self.a, "A 사업 결제 방법", 0.99)
        self.add_chunk(self.org, "A 사업 결제 방법", None)
        self.assertEqual(await self.retrieve_turn(self.plan("결제 방법은?")), [])
        self.add_chunk(self.a, "A 사업 결제 방법", 0.01)
        self.assertEqual(await self.rag.retrieve(self.plan("결제 방법은?"), self.docs, AsyncMock(return_value=[])), [])

    def test_only_social_and_simple_reformat_requests_skip_retrieval(self):
        self.assertEqual(self.plan("고마워.").mode, "greeting")
        self.assertEqual(self.plan("방금 답변을 표로 정리해 줘.").mode, "refine")
        self.assertEqual(self.plan("교직원 휴가 규정을 표로 정리해 줘.").mode, "search")
        self.assertTrue(self.plan("전체 사업 중 가장 저렴한 것은?").exhaustive)

    async def test_semantic_comparison_does_not_require_a_named_pdf(self):
        self.add_chunk(self.a, "휴학 조건은 사전에 승인을 받는 것이다.")
        self.add_chunk(self.b, "복학 조건은 등록을 완료하는 것이다.")
        turn = self.plan("휴학과 복학의 차이는?")
        self.assertEqual(turn.compare_subjects, ("휴학", "복학"))
        found = await self.retrieve_turn(turn)
        self.assertEqual({c.document_id for c in found}, {self.a.id, self.b.id})

    async def test_wrong_subject_within_preferred_pdf_is_rejected(self):
        self.add_chunk(self.a, "B 사업의 결제 방법은 무통장 입금이다.")
        self.assertEqual(await self.retrieve_turn(self.plan("결제 방법은?")), [])

    def test_restore_preexisting_conversation_and_interruption(self):
        rows = [
            {"role":"user", "content":"A 사업의 신청 기간은?"},
            {"role":"assistant", "content":"4월", "sources":json.dumps([{"title":self.a.filename}]), "interrupted":False},
            {"role":"user", "content":"결제 방법은?"},
            {"role":"assistant", "content":"카드 결제", "sources":json.dumps([{"title":self.a.filename}]), "interrupted":False},
        ]
        recovered = restore_state(rows, self.docs)
        self.assertEqual(recovered.current_topic, "A 사업")
        self.assertEqual(recovered.last_referenced_document_ids, (self.a.id,))
        rows.append({"role":"user", "content":"B 사업은?"})
        stopped = restore_state(rows, self.docs)
        self.assertEqual(stopped.status, "incomplete")
        self.assertEqual(stopped.current_topic, "B 사업")
        self.assertFalse(stopped.last_referenced_document_ids)

    def test_incomplete_question_can_remain_context_without_prior_sources(self):
        state = ConversationState("한국어 교육센터장", last_search_query="한국어 교육센터장은 어떻게 되나요?", status="no_evidence")
        turn = self.plan("그러면 임기는?", state)
        self.assertEqual(turn.preferred_ids, ())
        self.assertIn("한국어 교육센터장", turn.query)
        self.assertEqual(self.plan("그 문서는?", ConversationState()).mode, "clarify")

    def test_legacy_sources_require_identity_and_exclude_unfinished_turns(self):
        rows = []
        for source, interrupted in [
            ({"title": self.a.filename}, False),
            ({"title": self.a.filename, "document_id": str(uuid4())}, False),
            ({"document_id": str(self.b.id)}, True),
        ]:
            rows.extend([
                {"role":"user", "content":"질문"},
                {"role":"assistant", "content":"답변", "sources":json.dumps([source]), "interrupted":interrupted},
            ])
        self.assertEqual([a.document_ids for a in recent_answers(rows, self.docs)], [(self.a.id,)])


if __name__ == "__main__":
    unittest.main()
