import json
from typing import Any
from uuid import UUID, uuid4

from app.schemas import Document, RetrievedChunk
from weaviate import WeaviateAsyncClient
from weaviate.classes.config import DataType, Property
from weaviate.classes.data import DataObject
from weaviate.classes.query import Filter, MetadataQuery
from weaviate.exceptions import UnexpectedStatusCodeError

WRITE_BATCH_SIZE = 64


# 지정한 키 순서에서 첫 번째 비어 있지 않은 값을 찾습니다.
def first_nonempty(properties: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = properties.get(key)
        if value is not None and value != "":
            return value
    return None


# 현재 또는 기존 문서 구조에서 청크 텍스트를 찾습니다.
def extract_text(properties: dict[str, Any], text_property: str) -> str:
    value = first_nonempty(properties, text_property, "text", "content", "page_content", "chunk", "body")
    if isinstance(value, str) and value.strip():
        return value.strip()
    node = properties.get("_node_content")
    if isinstance(node, str):
        try:
            parsed = json.loads(node)
            if isinstance(parsed, dict):
                return str(parsed.get("text") or "").strip()
        except json.JSONDecodeError:
            pass
    return ""


class WeaviateService:
    # Weaviate 연결과 기본 컬렉션 설정을 보관합니다.
    def __init__(self, client: WeaviateAsyncClient, collection: str, text_property: str):
        self.client = client
        self.collection = collection
        self.text_property = text_property

    # PDF 청크 저장에 필요한 컬렉션 속성을 준비합니다.
    async def ensure_pdf_properties(self) -> None:
        config = self.client.collections.use(self.collection).config
        existing = {prop.name for prop in (await config.get()).properties}
        for name, data_type in (
            (self.text_property, DataType.TEXT),
            ("pdfFileName", DataType.TEXT),
            ("pdfPageNumber", DataType.INT),
            ("pdfDocumentId", DataType.UUID),
        ):
            if name not in existing:
                try:
                    await config.add_property(Property(name=name, data_type=data_type))
                except UnexpectedStatusCodeError as error:
                    if error.status_code != 422 or not any(
                        prop.name == name for prop in (await config.get()).properties
                    ):
                        raise

    # PDF 청크와 임베딩을 Weaviate에 저장합니다.
    async def store_pdf(self, document_id: UUID, name: str, chunks: list[tuple[int, str, list[float]]]) -> None:
        collection = self.client.collections.use(self.collection)
        for start in range(0, len(chunks), WRITE_BATCH_SIZE):
            objects = [
                DataObject(
                    uuid=uuid4(),
                    properties={
                        self.text_property: text, "pdfFileName": name,
                        "pdfPageNumber": page, "pdfDocumentId": document_id,
                    },
                    vector=vector,
                )
                for page, text, vector in chunks[start:start + WRITE_BATCH_SIZE]
            ]
            result = await collection.data.insert_many(objects)
            if result.has_errors:
                raise RuntimeError(f"Weaviate PDF insert failed for {len(result.errors)} chunks")

    # 문서 ID 또는 기존 파일명에 해당하는 청크를 제거합니다.
    async def delete_pdf(self, document_id: UUID, name: str, collection_name: str, legacy: bool) -> None:
        if not await self.client.collections.exists(collection_name):
            return
        collection = self.client.collections.use(collection_name)
        if not legacy:
            await self.delete_vectors(collection, Filter.by_property("pdfDocumentId").equal(document_id))
            return
        properties = {prop.name for prop in (await collection.config.get()).properties}
        if "pdfFileName" not in properties:
            return
        ids = [
            obj.uuid async for obj in collection.iterator(return_properties=list(properties & {"pdfFileName", "pdfDocumentId"}))
            if obj.properties.get("pdfFileName") == name and not obj.properties.get("pdfDocumentId")
        ]
        for start in range(0, len(ids), WRITE_BATCH_SIZE):
            await self.delete_vectors(collection, Filter.by_id().contains_any(ids[start:start + WRITE_BATCH_SIZE]))

    # 삭제 조건과 일치하는 벡터를 모두 제거합니다.
    @staticmethod
    async def delete_vectors(collection, where) -> None:
        while True:
            result = await collection.data.delete_many(where)
            if result.failed or (result.matches and not result.successful):
                raise RuntimeError("Weaviate PDF vector deletion failed")
            if result.matches == result.successful:
                return

    # UUID 및 파일명 역색인으로 후보를 한정한 뒤 레거시 파일명은 다시 정확히 대조합니다.
    async def search(
        self, vector: list[float], limit: int, documents: list[Document], max_distance: float,
    ) -> list[RetrievedChunk]:
        if not documents:
            return []
        by_id = {str(doc.id): doc for doc in documents}
        by_name = {doc.filename: doc for doc in documents if doc.legacy}
        filters = [Filter.by_property("pdfDocumentId").contains_any([doc.id for doc in documents])]
        filters.extend(Filter.by_property("pdfFileName").equal(name) for name in by_name)
        collection = self.client.collections.use(self.collection)
        response = await collection.query.near_vector(
            filters=Filter.any_of(filters),
            near_vector=vector, distance=max_distance,
            limit=limit,
            return_metadata=MetadataQuery(distance=True),
        )
        found: list[RetrievedChunk] = []
        for obj in response.objects:
            props = obj.properties or {}
            raw_id = props.get("pdfDocumentId")
            doc = by_id.get(str(raw_id)) if raw_id else by_name.get(props.get("pdfFileName"))
            if doc is None:
                continue
            text = extract_text(props, self.text_property)
            if not text:
                continue
            metadata = props.get("metadata") if isinstance(props.get("metadata"), dict) else {}
            page = first_nonempty(props, "pdfPageNumber", "page_label", "page", "page_number") or first_nonempty(
                metadata, "page_label", "page", "page_number"
            )
            distance = obj.metadata.distance if obj.metadata else None
            found.append(
                RetrievedChunk(
                    text=text,
                    title=doc.filename,
                    page=str(page) if page is not None else None,
                    distance=float(distance) if distance is not None else None,
                    document_id=doc.id,
                    pdf_filename=props.get("pdfFileName"),
                )
            )
        return found
