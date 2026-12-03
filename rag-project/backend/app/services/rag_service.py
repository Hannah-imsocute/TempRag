from __future__ import annotations
from collections.abc import AsyncIterator, Awaitable, Callable
from itertools import zip_longest
from math import isfinite
from dataclasses import replace
import re
from uuid import UUID

from app.config import Settings
from app.services.ollama_service import OllamaService
from app.services.query_analysis import NOISE, Turn, clean, words
from app.schemas import Document, RetrievedChunk
from typing import BinaryIO, TYPE_CHECKING

from pypdf import PdfReader

if TYPE_CHECKING:
    from app.services.weaviate_service import WeaviateService

EMBEDDING_BATCH_SIZE = 4


# PDF에서 페이지별 텍스트 청크를 추출합니다.
def read_pdf_chunks(file: BinaryIO) -> list[tuple[int, str]]:
    reader = PdfReader(file)
    if reader.is_encrypted:
        raise ValueError("Encrypted PDF")
    chunks = []
    for page_number, page in enumerate(reader.pages, start=1):
        text = " ".join((page.extract_text() or "").split())
        for start in range(0, len(text), 850):
            chunks.append((page_number, text[start:start + 1000]))
            if start + 1000 >= len(text):
                break
    return chunks


# 검색 결과를 길이 제한에 맞춰 답변 근거로 조합합니다.
def build_context(chunks: list[RetrievedChunk], max_chars: int, balanced: bool = False) -> tuple[str, list[RetrievedChunk]]:
    sections = []
    included = []
    remaining = max_chars
    for chunk in chunks:
        prefix = f"[{len(included) + 1}] 출처: {chunk.title}" + (f", 페이지: {chunk.page}" if chunk.page else "") + "\n"
        capacity = remaining - len(prefix) - 1
        if capacity <= 0:
            break
        if balanced:
            capacity = min(capacity, max_chars // len(chunks) - len(prefix) - 1)
            if capacity <= 0:
                continue
        text = chunk.text[:capacity]
        section = prefix + text + "\n"
        sections.append(section)
        included.append(chunk)
        remaining -= len(section)
    return "".join(sections), included


class RagService:
    # 임베딩, 벡터 검색, 답변 생성에 필요한 의존성을 보관합니다.
    def __init__(self, ollama: OllamaService, weaviate: WeaviateService, settings: Settings):
        self.ollama = ollama
        self.weaviate = weaviate
        self.settings = settings

    # PDF 청크를 임베딩하고 Weaviate에 저장합니다.
    async def index_pdf(self, document_id: UUID, name: str, chunks: list[tuple[int, str]]) -> None:
        embedded = []
        for start in range(0, len(chunks), EMBEDDING_BATCH_SIZE):
            batch = chunks[start:start + EMBEDDING_BATCH_SIZE]
            vectors = await self.ollama.embed_many([text for _, text in batch])
            embedded.extend(
                (page, text, vector) for (page, text), vector in zip(batch, vectors, strict=True)
            )
        await self.weaviate.store_pdf(document_id, name, embedded)

    # 각 검색 결과에서 거리, 질문 속성, 필요 시 주제 일치를 확인합니다.
    async def _search(
        self, vector: list[float], documents: list[Document], turn: Turn, enforce_anchor: bool,
        visible_chunks: Callable[[list[RetrievedChunk]], Awaitable[list[RetrievedChunk]]],
    ) -> list[RetrievedChunk]:
        limit = self.settings.search_top_k
        candidates = await self.weaviate.search(vector, limit * 3, documents, self.settings.search_max_distance)
        candidates = await visible_chunks(candidates)
        focus = terms(turn.focus)
        query_terms = terms(turn.query)
        accepted = []
        for chunk in candidates:
            distance = chunk.distance
            if distance is None or not isfinite(distance) or distance > self.settings.search_max_distance:
                continue
            text = f"{chunk.title} {chunk.text}"
            if turn.anchor and enforce_anchor and not mentions_topic(turn.anchor, text):
                continue
            if conflicting_subject(turn.anchor, chunk.text):
                continue
            if focus and not any(matches(term, chunk.text) for term in focus):
                continue
            # 검색어가 실제 근거에 없을 때는 강한 벡터 유사도가 있는 경우에만 허용합니다.
            overlap = sum(matches(term, text) for term in query_terms)
            if query_terms and not overlap and distance > self.settings.search_max_distance * 0.65:
                continue
            accepted.append(chunk)
        return accepted[:limit]

    async def retrieve(
        self, turn: Turn, documents: list[Document],
        visible_chunks: Callable[[list[RetrievedChunk]], Awaitable[list[RetrievedChunk]]],
    ) -> list[RetrievedChunk]:
        if not documents:
            return []
        by_id = {doc.id: doc for doc in documents}
        restricted = [by_id[i] for i in turn.restricted_ids if i in by_id]
        if len(restricted) != len(turn.restricted_ids):
            return []
        if turn.compare_subjects:
            groups = []
            for subject in turn.compare_subjects:
                query = f"{subject} {turn.focus or '주요 내용'}"
                vector = await self.ollama.embed(query)
                groups.append(await self._search(
                    vector, documents, replace(turn, query=query, anchor=subject), True, visible_chunks,
                ))
            return balanced_chunks(groups, self.settings.search_top_k)
        vector = await self.ollama.embed(turn.query)
        if turn.mode == "compare":
            groups = [await self._search(vector, [doc], turn, False, visible_chunks) for doc in restricted]
            return balanced_chunks(groups, self.settings.search_top_k)
        if restricted:
            return await self._search(vector, restricted, turn, False, visible_chunks)

        preferred = [by_id[i] for i in turn.preferred_ids if i in by_id]
        if preferred:
            chunks = await self._search(vector, preferred, turn, False, visible_chunks)
            if chunks:
                return chunks
        others = [doc for doc in documents if doc.id not in turn.preferred_ids]
        if not others:
            return []
        # 우선 문서에 근거가 부족한 경우 같은 벡터와 주제로 남은 문서를 한 번만 검색합니다.
        return await self._search(vector, others, turn, True, visible_chunks)

    async def stream(
        self, turn: Turn, history: list[dict[str, str]], documents: list[Document],
        visible_chunks: Callable[[list[RetrievedChunk]], Awaitable[list[RetrievedChunk]]],
    ) -> AsyncIterator[tuple[str, dict]]:
        context = ""
        chunks = []
        if turn.mode in {"search", "compare"}:
            yield "status", {"message": "관련 규정을 검색하고 있습니다..."}
            chunks = await self.retrieve(turn, documents, visible_chunks)
            context, chunks = build_context(chunks, self.settings.max_context_chars, turn.mode == "compare")
        sources = [
            {"index": i, "title": c.title, "page": c.page, "distance": c.distance, "document_id": str(c.document_id)}
            for i, c in enumerate(chunks, 1)
        ]
        yield "sources", {"items": sources}

        message = turn.notice
        if turn.mode == "greeting":
            message = "네, 궁금한 학교 규정이 있으면 말씀해 주세요."
        elif turn.mode == "refine" and not history:
            message = "정리할 수 있는 이전 답변이 없습니다."
        elif turn.mode in {"search", "compare"} and not chunks:
            message = "검색한 문서에서 질문에 답할 관련 근거를 찾지 못했습니다."
        if message:
            yield "delta", {"text": message}
            yield "done", {}
            return

        if turn.mode == "compare":
            cited = {c.document_id for c in chunks}
            missing = [doc.filename for doc in documents if doc.id in turn.restricted_ids and doc.id not in cited]
            missing.extend(subject for subject in turn.compare_subjects
                           if not any(mentions_topic(subject, f"{c.title} {c.text}") for c in chunks))
            if missing:
                note = "비교할 근거를 확인하지 못한 대상: " + ", ".join(missing)
                yield "delta", {"text": note + "\n\n"}
                context += "\n" + note
        if turn.exhaustive:
            yield "delta", {"text": "아래 내용은 검색된 발췌문에 한정되며, 전체 문서의 순위나 극값을 확정할 수 없습니다.\n\n"}

        yield "status", {"message": "답변을 작성하고 있습니다..."}
        generated = False
        async for text in self.ollama.stream_answer(turn.question, context, history, search_query=turn.query):
            generated = True
            yield "delta", {"text": text}
        if not generated:
            raise RuntimeError("LLM이 답변을 생성하지 않았습니다.")
        yield "done", {}


def balanced_chunks(groups: list[list[RetrievedChunk]], limit: int) -> list[RetrievedChunk]:
    chunks = dict.fromkeys(chunk for row in zip_longest(*groups) for chunk in row if chunk is not None)
    return list(chunks)[:max(len(groups), limit)]


def conflicting_subject(topic: str, text: str) -> bool:
    # 파일 하나에 서로 다른 사업의 조항이 섞여 있어도 명시적으로 다른 사업의 근거는 제외합니다.
    pattern = r"(?<![a-z0-9])([a-z0-9]+)\s*(사업|프로그램|제도)"
    requested = set(re.findall(pattern, topic.casefold()))
    mentioned = set(re.findall(pattern, text.casefold()))
    return bool(requested and mentioned and requested.isdisjoint(mentioned))


def terms(text: str) -> set[str]:
    if re.fullmatch(r"몇\s*년(?:인가요|이죠|이에요|이나|이나요)?", clean(text)):
        return {"년", "기간", "임기"}
    tokens = set(words(clean(text))) - NOISE - {"가능해", "되나요", "언제", "몇", "알려줘", "경우", "pdf"}
    # '결제 방법'은 다른 주제의 '방법'만 일치하는 경우를 제외합니다.
    specific = tokens - {"방법", "기준", "조건", "절차", "설명", "대상"}
    return specific or tokens


def matches(term: str, text: str) -> bool:
    if term.isascii():
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text, re.I))
    return term in text.casefold()


def mentions_topic(topic: str, text: str) -> bool:
    anchors = terms(topic)
    return all(matches(term, text) for term in anchors)
