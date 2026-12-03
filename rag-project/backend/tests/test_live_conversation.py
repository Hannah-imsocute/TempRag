"""RUN_LIVE_RAG=1일 때 실제 PostgreSQL, Weaviate, Ollama로 채팅 API를 검증합니다."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import secrets
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg
import httpx
import uvicorn

from app import main
from app.conversation_state import load_state


@asynccontextmanager
async def serve():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(main.app, log_level="error", timeout_graceful_shutdown=10))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(60):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("FastAPI 기동 실패")
                    await asyncio.sleep(0.05)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=240) as http:
                yield http
        finally:
            server.should_exit = True
            await task


async def chat(http, conversation_id, question):
    response = await http.post("/api/chat/stream", json={"conversation_id": conversation_id, "question": question})
    response.raise_for_status()
    events = []
    for record in response.text.strip().split("\n\n"):
        event, data = record.split("\n", 1)
        events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    if events[-1][0] != "done":
        raise AssertionError(events)
    sources = dict(events)["sources"]["items"]
    return "".join(data["text"] for event, data in events if event == "delta"), [UUID(s["document_id"]) for s in sources]


async def add_document(name, text, *, legacy=False):
    db, rag = main.app.state.db, main.app.state.rag
    doc_id = uuid4()
    if legacy:
        vector = await rag.ollama.embed(text)
        collection = rag.weaviate.client.collections.use(main.settings.weaviate_collection)
        await collection.data.insert(properties={"text": text, "pdfFileName": name}, vector=vector)
    else:
        await rag.index_pdf(doc_id, name, [(1, text)])
    await db.execute(
        """INSERT INTO pdf_documents (id,filename,collection,status,legacy,size_bytes)
           VALUES ($1,$2,$3,'ready',$4,1)""", doc_id, name, main.settings.weaviate_collection, legacy,
    )
    return doc_id


@unittest.skipUnless(os.getenv("RUN_LIVE_RAG") == "1", "별도 서비스가 필요한 실제 모델 테스트")
class LiveConversationTest(unittest.IsolatedAsyncioTestCase):
    async def test_search_follow_up_recovery_and_ownership(self):
        base = main.settings
        uid = uuid4().hex
        db_name, collection = "temprag_test_" + uid, "RagTest" + uid
        admin = await asyncpg.connect(host=base.postgres_host, port=base.postgres_port, database=base.postgres_db,
                                      user=base.postgres_user, password=base.postgres_password)
        self.addAsyncCleanup(admin.close)
        await admin.execute(f'CREATE DATABASE "{db_name}"')
        self.addAsyncCleanup(admin.execute, f'DROP DATABASE "{db_name}"')
        isolated = replace(base, postgres_db=db_name, weaviate_collection=collection, admin_password="", cookie_secure=False)
        with TemporaryDirectory() as tmp, patch.object(main, "settings", isolated), patch.object(main, "uploads_dir", Path(tmp)):
            async with serve() as http:
                store = main.app.state.rag.weaviate.client
                # 생성한 테스트 컬렉션만 종료 시 정리합니다.
                async def cleanup_collection():
                    async with store:
                        await store.collections.delete(collection)
                self.addAsyncCleanup(cleanup_collection)
                org = await add_document("보직 인사.pdf", "한국어 교육센터장은 총장이 임명한다. 센터장은 교육센터의 업무를 총괄한다.")
                await add_document("복무 규정.pdf", "교직원은 휴가 신청서를 인사팀에 제출한다.")
                credentials = {"username": "test_" + uid[:10], "password": secrets.token_hex(20)}
                (await http.post("/api/auth/register", json=credentials)).raise_for_status()
                cid = (await http.post("/api/chat/conversations")).raise_for_status().json()["id"]
                answer, sources = await chat(http, cid, "한국어 교육센터장은 어떻게 되나요?")
                self.assertIn("총장", answer)
                self.assertIn(org, sources)
                term = await add_document("위원회 결정.pdf", "한국어 교육센터장의 임기는 3년이다.", legacy=True)
                cookies = http.cookies

            async with serve() as http:
                http.cookies.update(cookies)
                answer, sources = await chat(http, cid, "그러면 임기는?")
                self.assertEqual(sources, [term])
                self.assertRegex(answer, r"3\s*년|삼\s*년")
                pool = main.app.state.db
                state = await load_state(pool, UUID(cid))
                self.assertEqual(state.current_topic, "한국어 교육센터장")
                self.assertIn("임기", state.last_search_query)
                self.assertEqual(state.last_referenced_document_ids, (term,))
                self.assertFalse(state.active_document_ids)

                _, pinned = await chat(http, cid, "보직 인사.pdf에서만 한국어 교육센터장의 임기를 찾아 줘.")
                self.assertNotIn(term, pinned)
                pinned_state = await load_state(pool, UUID(cid))
                self.assertEqual(pinned_state.active_document_ids, (org,))
                await pool.execute("UPDATE pdf_documents SET status='deleting' WHERE id=$1", org)
                _, sources = await chat(http, cid, "그러면 임기는?")
                self.assertFalse(sources)
                self.assertEqual((await load_state(pool, UUID(cid))).status, "clarify")

                answer, sources = await chat(http, cid, "교직원 휴가 신청 방법은?")
                self.assertTrue(sources)
                self.assertIn("인사팀", answer)
                self.assertFalse((await load_state(pool, UUID(cid))).active_document_ids)

                async with http.stream("POST", "/api/chat/stream",
                                       json={"conversation_id": cid, "question": "한국어 교육센터장의 임기는?"}) as stream:
                    async for line in stream.aiter_lines():
                        if line.startswith("event: delta"):
                            busy = await http.post("/api/chat/stream", json={"conversation_id": cid, "question": "동시 요청"})
                            self.assertIn("event: error", busy.text)
                            break
                    else:
                        self.fail("실제 답변 조각을 받지 못했습니다.")
                async with asyncio.timeout(10):
                    while not await pool.fetchval(
                        "SELECT interrupted FROM messages WHERE conversation_id=$1 ORDER BY id DESC LIMIT 1", UUID(cid),
                    ):
                        await asyncio.sleep(0.05)
                stopped = await load_state(pool, UUID(cid))
                self.assertEqual(stopped.status, "incomplete")
                self.assertFalse(stopped.last_referenced_document_ids)

                other_cid = (await http.post("/api/chat/conversations")).raise_for_status().json()["id"]
                self.assertIsNone(await load_state(pool, UUID(other_cid)))
                outsider = {"username": "other_" + uid[:10], "password": secrets.token_hex(20)}
                (await http.post("/api/auth/register", json=outsider)).raise_for_status()
                response = await http.post("/api/chat/stream", json={"conversation_id": cid, "question": "임기는?"})
                self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
