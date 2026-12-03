from dataclasses import dataclass
import json
from uuid import UUID

import asyncpg

from app.schemas import Document


@dataclass(frozen=True)
class ConversationState:
    current_topic: str = ""
    # 사용자가 명시적으로 제한한 범위와 실제 근거는 수명이 다릅니다.
    active_document_ids: tuple[UUID, ...] = ()
    last_search_query: str = ""
    last_referenced_document_ids: tuple[UUID, ...] = ()
    pending_question: str = ""
    status: str = "empty"


async def load_state(connection: asyncpg.Connection, chat_id: UUID) -> ConversationState | None:
    row = await connection.fetchrow(
        """SELECT current_topic, active_document_ids, last_search_query,
                  last_referenced_document_ids, pending_question, status
           FROM conversation_state WHERE conversation_id=$1""", chat_id,
    )
    if not row:
        return None
    return ConversationState(
        row["current_topic"], tuple(row["active_document_ids"]), row["last_search_query"],
        tuple(row["last_referenced_document_ids"]), row["pending_question"], row["status"],
    )


async def save_state(connection: asyncpg.Connection, chat_id: UUID, state: ConversationState) -> None:
    await connection.execute(
        """INSERT INTO conversation_state (conversation_id, current_topic, active_document_ids,
               last_search_query, last_referenced_document_ids, pending_question, status)
           VALUES ($1,$2,$3,$4,$5,$6,$7)
           ON CONFLICT (conversation_id) DO UPDATE SET current_topic=excluded.current_topic,
               active_document_ids=excluded.active_document_ids, last_search_query=excluded.last_search_query,
               last_referenced_document_ids=excluded.last_referenced_document_ids,
               pending_question=excluded.pending_question, status=excluded.status, updated_at=now()""",
        chat_id, state.current_topic, state.active_document_ids, state.last_search_query,
        state.last_referenced_document_ids, state.pending_question, state.status,
    )


@dataclass(frozen=True)
class PastAnswer:
    question: str
    answer: str
    document_ids: tuple[UUID, ...]


# 완료된 질문·답변 쌍만 복원합니다. UUID가 없는 예전 출처는 정확한 파일명으로 확인합니다.
def recent_answers(messages: list, documents: list[Document]) -> list[PastAnswer]:
    by_id = {str(doc.id): doc.id for doc in documents}
    by_name = {doc.filename: doc.id for doc in documents}
    answers = []
    question = ""
    for message in messages:
        if message["role"] == "user":
            question = message["content"]
            continue
        if question and not message["interrupted"]:
            ids = []
            sources = json.loads(message["sources"])
            for source in sources if isinstance(sources, list) else []:
                if not isinstance(source, dict):
                    break
                if "document_id" in source:
                    doc_id = by_id.get(str(source["document_id"]))
                else:
                    title = source.get("title")
                    doc_id = by_name.get(title) if isinstance(title, str) else None
                if not doc_id:
                    break
                if doc_id not in ids:
                    ids.append(doc_id)
            else:
                answers.append(PastAnswer(question, message["content"], tuple(ids)))
        question = ""
    return answers
