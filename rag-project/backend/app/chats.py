import asyncio
from contextlib import aclosing
from dataclasses import replace
import json
import logging
import re
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse

from app.auth import User
from app.database import operation
from app.schemas import ChatRequest
from app.services import private_documents as private
from app.services.attachment_parser import (
    MAX_FILES,
    MAX_OCR_PAGES,
    MAX_TOTAL_BYTES,
    prepare_attachment,
)
from app.services.pdf_review import MAX_BYTES
from app.services.rag_service import EmbeddingError, VisionOcrError
from app.sse import encode_sse

router = APIRouter(prefix="/api/chat")
logger = logging.getLogger(__name__)


# 로그인 사용자가 소유한 대화만 조회합니다.
async def owned_conversation(db, conversation_id, user_id):
    chat = await db.fetchrow(
        "SELECT id, title, updated_at FROM conversations WHERE id=$1 AND user_id=$2", conversation_id, user_id
    )
    if not chat:
        raise HTTPException(404, "대화를 찾을 수 없습니다.")
    return chat


# 사용자의 대화 목록을 최신순으로 반환합니다.
@router.get("/conversations")
async def conversations(request: Request, user: User):
    return await request.app.state.db.fetch(
        "SELECT id, title, updated_at FROM conversations WHERE user_id=$1 ORDER BY updated_at DESC, id", user["id"]
    )


# 사용자에게 속한 새 대화를 생성합니다.
@router.post("/conversations", status_code=201)
async def create_conversation(request: Request, user: User):
    return await request.app.state.db.fetchrow(
        "INSERT INTO conversations (id, user_id) VALUES ($1,$2) RETURNING id, title, updated_at", uuid4(), user["id"]
    )


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: UUID, request: Request, user: User):
    db = request.app.state.db
    await owned_conversation(db, conversation_id, user["id"])
    async with operation(db, f"chat:{conversation_id}") as connection:
        if connection is None:
            raise HTTPException(409, "답변 생성이 끝난 뒤 대화를 삭제해 주세요.")
        await connection.execute(
            "DELETE FROM conversations WHERE id=$1 AND user_id=$2", conversation_id, user["id"]
        )


# 대화의 메시지와 출처를 시간순으로 반환합니다.
@router.get("/conversations/{conversation_id}")
async def conversation(conversation_id: UUID, request: Request, user: User):
    state = request.app.state
    db = state.db
    chat = await owned_conversation(db, conversation_id, user["id"])
    messages = await db.fetch(
        "SELECT id, role, content, sources, interrupted FROM messages WHERE conversation_id=$1 ORDER BY id",
        conversation_id,
    )
    messages = [{**message, "sources": json.loads(message["sources"])} for message in messages]
    # UUID가 없던 기존 출처에는 현재 검색 가능한 PDF의 정확한 파일명으로 링크를 연결합니다.
    legacy_sources = [
        source for message in messages if isinstance(message["sources"], list)
        for source in message["sources"]
        if isinstance(source, dict) and "document_id" not in source and isinstance(source.get("title"), str)
    ]
    if legacy_sources:
        documents = await db.fetch(
            """SELECT id, filename FROM pdf_documents
               WHERE collection=$1 AND status='ready' AND filename=ANY($2::text[])""",
            state.settings.weaviate_collection, list({source["title"] for source in legacy_sources}),
        )
        by_filename = {document["filename"]: document["id"] for document in documents}
        for source in legacy_sources:
            if source["title"] in by_filename:
                source["document_id"] = by_filename[source["title"]]
    return {**chat, "messages": messages, "attachments": await private.metadata(db, conversation_id)}


@router.delete("/conversations/{conversation_id}/attachments/{key}", status_code=204)
async def detach(conversation_id: UUID, key: int, request: Request, user: User):
    db = request.app.state.db
    async with operation(db, f"chat:{conversation_id}") as conn:
        if conn is None:
            raise HTTPException(409, "답변 생성이 끝난 뒤 해제해 주세요.")
        await owned_conversation(conn, conversation_id, user["id"])
        await conn.execute("DELETE FROM chat_attachments WHERE conversation_id=$1 AND id=$2", conversation_id, key)


@router.post("/review")
async def review_documents(
    request: Request,
    user: User,
    conversation_id: UUID = Form(),
    question: str = Form(min_length=1, max_length=3000),
    compare: bool = Form(False),
    files: list[UploadFile] | None = File(default=None),
    file: UploadFile | None = File(default=None),
):
    await owned_conversation(request.app.state.db, conversation_id, user["id"])
    uploads = [upload for upload in (*(files or []), *( [file] if file else [] )) if upload is not None]
    if not uploads:
        raise HTTPException(422, "검토할 파일을 1개 이상 첨부해 주세요.")
    if len(uploads) > MAX_FILES:
        raise HTTPException(422, f"파일은 한 번에 최대 {MAX_FILES}개까지 첨부할 수 있습니다.")

    prepared = []
    names: list[str] = []
    total_bytes = 0
    remaining_ocr = MAX_OCR_PAGES

    for upload in uploads:
        name = " ".join((upload.filename or "").split()).replace("<", "[").replace(">", "]")
        if not name or len(name) > 255:
            raise HTTPException(422, "파일명이 255자 이하인 파일을 선택해 주세요.")
        data = await upload.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise HTTPException(422, f"'{name}'은(는) 10MB 이하로 첨부해 주세요.")
        total_bytes += len(data)
        if total_bytes > MAX_TOTAL_BYTES:
            raise HTTPException(422, "첨부 파일 총 크기는 25MB 이하여야 합니다.")
        try:
            item = await asyncio.to_thread(prepare_attachment, name, data, remaining_ocr)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        remaining_ocr -= len(item.ocr_tasks)
        prepared.append(item)
        names.append(name)

    body = ChatRequest(conversation_id=conversation_id, question=question)
    requested = requests_comparison(question)
    compare = requested if requested is not None else compare
    mode = "학교 규정과 비교" if compare else "첨부 문서 자체 검토"
    return await chat_response(body, request, user, attachments=prepared, compare=compare, prefix=f"{mode} · {', '.join(names)}\n")


# 질문을 접수하고 규정 기반 답변을 SSE로 반환합니다.
@router.post("/stream")
async def stream_chat(body: ChatRequest, request: Request, user: User):
    return await chat_response(body, request, user)


def requests_comparison(question) -> bool | None:
    if re.search(r"(비교|대조)\s*(없이|말고|하지|제외)", question):
        return False
    if re.search(r"(학교\s*규정|학칙|규정).{0,15}(비교|대조|부합|위반|맞는지)(?!하지\s*마)", question):
        return True
    return None


async def chat_response(body, request, user, attachments=None, compare=False, prefix=""):
    question = body.question.strip()
    if not question:
        raise HTTPException(422, "질문을 입력해 주세요.")
    state = request.app.state
    chat_id = body.conversation_id
    await owned_conversation(state.db, chat_id, user["id"])

    # 질문과 답변을 저장하며 생성 이벤트를 전달합니다.
    async def events():
        try:
            async with operation(state.db, f"chat:{chat_id}") as connection:
                if connection is None:
                    yield encode_sse("error", {"message": "이 대화에서 답변을 생성 중입니다."})
                    return
                await owned_conversation(connection, chat_id, user["id"])
                previous = await connection.fetch(
                    """SELECT role, left(content, 1000) AS content FROM messages
                       WHERE conversation_id=$1 AND NOT interrupted ORDER BY id DESC LIMIT 8""", chat_id,
                )
                history = [dict(message) for message in reversed(previous)]
                while history and history[0]["role"] != "user":
                    history.pop(0)
                async with connection.transaction():
                    first = await connection.fetchval("SELECT NOT EXISTS (SELECT 1 FROM messages WHERE conversation_id=$1)", chat_id)
                    await connection.execute(
                        "INSERT INTO messages (conversation_id, role, content) VALUES ($1, 'user', $2)", chat_id, prefix + question
                    )
                    await connection.execute(
                        "UPDATE conversations SET updated_at=now(), title=CASE WHEN $2 THEN $3 ELSE title END WHERE id=$1",
                        chat_id, first, question[:60],
                    )

                # 자료 상태를 확인해 검색 근거로 사용할 청크를 선별합니다.
                async def visible_chunks(chunks):
                    ids = [chunk.document_id for chunk in chunks if chunk.document_id]
                    names = [chunk.pdf_filename for chunk in chunks if chunk.pdf_filename and not chunk.document_id]
                    rows = await connection.fetch(
                        """SELECT id, filename, category, status, legacy FROM pdf_documents
                           WHERE collection=$1 AND (id=ANY($2::uuid[]) OR (legacy AND filename=ANY($3::text[])))""",
                        state.settings.weaviate_collection, ids, names,
                    )
                    ready = {row["id"] for row in rows if row["status"] == "ready"}
                    hidden = {row["filename"] for row in rows if row["legacy"] and row["status"] != "ready"}
                    legacy_ids = {row["filename"]: row["id"] for row in rows if row["legacy"] and row["id"] in ready}
                    category_by_id = {row["id"]: row["category"] for row in rows if row["status"] == "ready"}
                    category_by_name = {
                        row["filename"]: row["category"] for row in rows if row["legacy"] and row["status"] == "ready"
                    }
                    result = []
                    for chunk in chunks:
                        if not (chunk.document_id in ready if chunk.document_id else chunk.pdf_filename not in hidden):
                            continue
                        doc_id = (
                            legacy_ids[chunk.pdf_filename]
                            if not chunk.document_id and chunk.pdf_filename in legacy_ids
                            else chunk.document_id
                        )
                        chunk_category = (
                            category_by_id.get(doc_id)
                            or (category_by_name.get(chunk.pdf_filename) if chunk.pdf_filename else None)
                            or chunk.category
                        )
                        result.append(replace(chunk, document_id=doc_id, category=chunk_category))
                    return result

                fragments = []
                active = attachments
                comparing = compare
                if not active:
                    active = await private.load(connection, chat_id, question, state.rag, history)
                    if active:
                        saved_mode = await connection.fetchval("SELECT compare_documents FROM conversations WHERE id=$1", chat_id)
                        requested = requests_comparison(question)
                        comparing = requested if requested is not None else (saved_mode if body.compare is None else body.compare)
                        await connection.execute("UPDATE conversations SET compare_documents=$2 WHERE id=$1", chat_id, comparing)
                        yield encode_sse("attachments", {"items": await private.metadata(connection, chat_id)})

                async def persist():
                    fallback = await private.save(connection, chat_id, active, comparing, state.rag)
                    return {"items": await private.metadata(connection, chat_id), "fallback": fallback}

                sources = []
                saved = False
                try:
                    responses = (
                        state.rag.review_attachments(question, active, comparing, visible_chunks,
                            persist=persist if attachments else None, history=[] if attachments else history)
                        if active else state.rag.stream(question, history, visible_chunks)
                    )
                    async with aclosing(responses):
                        async for event, data in responses:
                            if event == "sources":
                                sources = data["items"]
                            elif event == "delta":
                                fragments.append(data["text"])
                            elif event == "done":
                                await connection.execute(
                                    """INSERT INTO messages (conversation_id, role, content, sources)
                                       VALUES ($1, 'assistant', $2, $3)""", chat_id, "".join(fragments), json.dumps(sources),
                                )
                                saved = True
                            yield encode_sse(event, data)
                finally:
                    if fragments and not saved:
                        with CancelScope(shield=True):
                            await connection.execute(
                                """INSERT INTO messages (conversation_id, role, content, sources, interrupted)
                                   VALUES ($1, 'assistant', $2, $3, true)""", chat_id, "".join(fragments), json.dumps(sources),
                            )
        except asyncio.CancelledError:
            raise
        except (EmbeddingError, VisionOcrError) as error:
            yield encode_sse("error", {"message": str(error)})
        except HTTPException as error:
            yield encode_sse("error", {"message": error.detail})
        except Exception:
            logger.exception("RAG 스트리밍 처리 실패")
            yield encode_sse("error", {"message": "답변 생성에 실패했습니다. 서버 상태를 확인해 주세요."})

    return StreamingResponse(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})
