from __future__ import annotations
from collections.abc import AsyncIterator, Awaitable, Callable
from itertools import zip_longest
from uuid import UUID

from app.config import Settings
from app.services.ollama_service import OllamaService
from app.services.query_analysis import Document, analyze_query, resolve_source_groups, select_documents
from app.schemas import RetrievedChunk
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
def build_context(chunks: list[RetrievedChunk], max_chars: int) -> tuple[str, list[RetrievedChunk]]:
    sections = []
    included = []
    remaining = max_chars
    for i, chunk in enumerate(chunks, start=1):
        prefix = f"[{i}] 출처: {chunk.title}" + (f", 페이지: {chunk.page}" if chunk.page else "") + "\n"
        capacity = remaining - len(prefix) - 1
        if capacity <= 0:
            break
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

    # SSE 이벤트를 유지하면서 검색 전에 질문과 대상 문서를 결정합니다.
    async def stream(
        self, question: str, history: list[dict[str, str]], source_history: list[list[dict]],
        searchable_documents: Callable[[], Awaitable[list[Document]]],
        visible_chunks: Callable[[list[RetrievedChunk]], Awaitable[list[RetrievedChunk]]],
    ) -> AsyncIterator[tuple[str, dict]]:
        yield "status", {"message": "질문과 대화 맥락을 분석하고 있습니다..."}
        documents = await searchable_documents()
        references = resolve_source_groups(source_history, documents)
        plan = await analyze_query(self.ollama, question, history, references)
        clarification = "어느 문서나 규정에 대해 질문하시는지 구체적으로 알려 주세요."
        selected = select_documents(plan, documents, references) if plan and plan.needs_retrieval else None
        if plan is None or plan.requires_clarification or (plan.needs_retrieval and selected is None):
            yield "sources", {"items": []}
            text = plan.clarification_question if plan and plan.requires_clarification else None
            yield "delta", {"text": text or clarification}
            yield "done", {}
            return

        chunks = []
        if plan.needs_retrieval and selected:
            yield "status", {"message": "질문을 임베딩하고 있습니다..."}
            vector = await self.ollama.embed(plan.search_query)
            yield "status", {"message": "학교 규정을 검색하고 있습니다..."}
            limit = self.settings.search_top_k
            legacy_ids = await self.weaviate.legacy_chunk_ids(selected)
            if plan.retrieval_scope == "MULTIPLE_DOCUMENTS":
                per_document = []
                for document in selected:
                    candidates = await self.weaviate.search(vector, limit * 3, [document], legacy_ids)
                    matches = (await visible_chunks(candidates))[:limit]
                    per_document.append(matches)
                # 첫 번째 근거부터 문서별로 번갈아 배치합니다.
                chunks = [
                    chunk for group in zip_longest(*per_document) for chunk in group if chunk is not None
                ][:max(limit, len(selected))]
            else:
                candidates = await self.weaviate.search(vector, limit * 3, selected, legacy_ids)
                chunks = (await visible_chunks(candidates))[:limit]

        context, included = build_context(chunks, self.settings.max_context_chars)
        # 실제 프롬프트에 포함된 청크만 출처로 표시하고 저장합니다.
        documents_by_filename = {document.filename: document for document in selected or [] if document.legacy}
        sources = []
        for index, chunk in enumerate(included, start=1):
            legacy = documents_by_filename.get(chunk.pdf_filename)
            document_id = chunk.document_id or (legacy.id if legacy else None)
            source = {"index": index, "title": chunk.title, "page": chunk.page, "distance": chunk.distance}
            if document_id:
                source["document_id"] = str(document_id)
            sources.append(source)
        yield "sources", {"items": sources}

        if plan.needs_retrieval and not included:
            yield "delta", {"text": "관련 학교 규정을 찾지 못했습니다. 문서 저장 여부와 질문을 확인해 주세요."}
            yield "done", {}
            return

        missing_documents = []
        if plan.retrieval_scope == "MULTIPLE_DOCUMENTS":
            cited_ids = {source.get("document_id") for source in sources}
            missing_documents = [doc.filename for doc in selected if str(doc.id) not in cited_ids]
        if missing_documents:
            context += "\n근거가 없는 요청 문서: " + ", ".join(missing_documents)
        yield "status", {"message": "답변을 작성하고 있습니다..."}
        generated = False
        async for text in self.ollama.stream_answer(
            question, context, history, search_query=plan.search_query, intent=plan.intent,
        ):
            generated = True
            yield "delta", {"text": text}
        if not generated:
            raise RuntimeError("LLM이 답변을 생성하지 않았습니다.")
        yield "done", {}
