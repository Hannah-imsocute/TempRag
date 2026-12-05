import importlib.util
from pathlib import Path
import sys
import types
import unittest
from uuid import uuid4

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _ensure_optional_dependencies() -> None:
    if importlib.util.find_spec("httpx") is None:
        httpx_mod = types.ModuleType("httpx")
        httpx_mod.HTTPError = type("HTTPError", (Exception,), {})
        httpx_mod.Timeout = lambda *args, **kwargs: None
        sys.modules["httpx"] = httpx_mod

    if importlib.util.find_spec("pydantic") is None:
        pydantic_mod = types.ModuleType("pydantic")
        pydantic_mod.BaseModel = type("BaseModel", (), {})
        pydantic_mod.Field = lambda *args, **kwargs: None
        sys.modules["pydantic"] = pydantic_mod

    if importlib.util.find_spec("ollama") is None:
        ollama_mod = types.ModuleType("ollama")
        ollama_mod.ResponseError = type("ResponseError", (Exception,), {"status_code": None})
        sys.modules["ollama"] = ollama_mod

    if importlib.util.find_spec("pypdf") is None:
        pypdf_mod = types.ModuleType("pypdf")
        pypdf_mod.PdfReader = object
        sys.modules["pypdf"] = pypdf_mod

    if importlib.util.find_spec("langchain_core") is None:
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

    if importlib.util.find_spec("langchain_ollama") is None:
        lc_ollama = types.ModuleType("langchain_ollama")
        lc_ollama.ChatOllama = lambda *args, **kwargs: object()
        lc_ollama.OllamaEmbeddings = lambda *args, **kwargs: object()
        sys.modules["langchain_ollama"] = lc_ollama

    if importlib.util.find_spec("langchain_text_splitters") is None:
        lc_splitters = types.ModuleType("langchain_text_splitters")
        lc_splitters.CharacterTextSplitter = lambda *args, **kwargs: object()
        sys.modules["langchain_text_splitters"] = lc_splitters

    if importlib.util.find_spec("weaviate") is None:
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
        query_mod.MetadataQuery = object
        exc_mod = types.ModuleType("weaviate.exceptions")
        exc_mod.UnexpectedStatusCodeError = type("UnexpectedStatusCodeError", (Exception,), {})
        sys.modules["weaviate"] = weaviate_mod
        sys.modules["weaviate.classes"] = classes_mod
        sys.modules["weaviate.classes.config"] = config_mod
        sys.modules["weaviate.classes.data"] = data_mod
        sys.modules["weaviate.classes.query"] = query_mod
        sys.modules["weaviate.exceptions"] = exc_mod


_ensure_optional_dependencies()

from app.categories import DEFAULT_CATEGORY, PRESET_CATEGORIES, normalize_category  # noqa: E402
from app.config import Settings  # noqa: E402
from app.schemas import RetrievedChunk  # noqa: E402
from app.services.rag_service import RagService, build_context  # noqa: E402


class _FakeAnswerChain:
    def __init__(self, chunks: list[str]):
        self.chunks = chunks
        self.calls: list[dict] = []

    async def astream(self, inputs: dict):
        self.calls.append(inputs)
        for text in self.chunks:
            yield text


class _FakeEmbeddings:
    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in texts]


class _FakeWeaviate:
    def __init__(self, chunks: list[RetrievedChunk]):
        self.chunks = chunks

    async def search(self, vector: list[float], limit: int) -> list[RetrievedChunk]:
        return self.chunks[:limit]


async def _identity_visible(chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
    return chunks


class CategoryHelpersTests(unittest.TestCase):
    def test_normalize_category_defaults_and_trims(self):
        self.assertEqual(normalize_category(None), DEFAULT_CATEGORY)
        self.assertEqual(normalize_category("   "), DEFAULT_CATEGORY)
        self.assertEqual(normalize_category("  교무처  "), "교무처")
        self.assertIn("교무처", PRESET_CATEGORIES)
        self.assertEqual(len(PRESET_CATEGORIES), 11)
        with self.assertRaises(ValueError):
            normalize_category("가" * 101)

    def test_build_context_includes_category_label(self):
        chunk = RetrievedChunk(
            text="본문 내용",
            title="학칙.pdf",
            page="2",
            distance=0.1,
            category="교무처",
        )
        ctx = build_context([chunk], 1000)
        self.assertIn("[1] 출처: [교무처] 학칙.pdf, 페이지: 2", ctx)


class CategoryStreamTests(unittest.IsolatedAsyncioTestCase):
    def _make_service(self):
        chunk = RetrievedChunk(
            text="휴학 규정 본문입니다.",
            title="학칙.pdf",
            page="7",
            distance=0.2,
            document_id=uuid4(),
            pdf_filename="학칙.pdf",
            category="교무처",
        )
        service = RagService.__new__(RagService)
        service.weaviate = _FakeWeaviate([chunk])
        service.settings = Settings()
        service.embeddings = _FakeEmbeddings()
        service.answer_chain = _FakeAnswerChain(["답변입니다."])
        return service

    async def test_stream_emits_category_in_sources(self):
        service = self._make_service()
        events = [
            item async for item in service.stream("휴학 알려줘", [], _identity_visible)
        ]
        sources_event = next(data for event, data in events if event == "sources")
        self.assertEqual(sources_event["items"][0]["category"], "교무처")
        self.assertEqual(events[-1][0], "done")


if __name__ == "__main__":
    unittest.main()
