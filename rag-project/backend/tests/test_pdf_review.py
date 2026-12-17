from io import BytesIO
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import Settings
from app.schemas import RetrievedChunk
from app.services.pdf_review import extract_pdf, sections
from app.services.rag_service import RagService


def sample_pdf(text=True):
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    if text:
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                                 NameObject('/Subtype'): NameObject('/Type1'),
                                 NameObject('/BaseFont'): NameObject('/Helvetica')})
        page['/Resources'][NameObject('/Font')] = DictionaryObject({NameObject('/F1'): font})
        content = DecodedStreamObject()
        content.set_data(b'BT /F1 12 Tf 20 150 Td (Graduation: 130 credits) Tj ET')
        page[NameObject('/Contents')] = writer._add_object(content)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class PdfTests(unittest.TestCase):
    def test_extract(self):
        self.assertEqual(extract_pdf(sample_pdf()), ['Graduation: 130 credits'])

    def test_invalid_or_blank(self):
        for data in [b'bad', b'%PDF-broken', sample_pdf(False)]:
            with self.assertRaises(ValueError):
                extract_pdf(data)

    def test_sections_keep_pages(self):
        parts = list(sections(['a' * 810, '', 'last'], 400))
        self.assertTrue(all(len(p) <= 400 for p in parts))
        self.assertEqual(''.join(parts).count('a'), 811)
        self.assertIn('[첨부 3쪽]', parts[-1])


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.rag = RagService.__new__(RagService)
        self.rag.settings = Settings()
        self.inputs = []

        async def generate(inputs):
            self.inputs.append(inputs)
            yield '검토 결과'

        self.rag.review_chain = type('Chain', (), {'astream': staticmethod(generate)})()
        self.rag.embed = AsyncMock(return_value=[[1.0]])
        self.rag.weaviate = AsyncMock()
        self.rag.weaviate.search.return_value = [
            RetrievedChunk('140학점', '학칙.pdf', '3', 0.1, uuid4())
        ]

    async def test_attachment_only(self):
        events = [item async for item in self.rag.review('검토', ['130학점'], False, None)]
        self.rag.embed.assert_not_called()
        self.assertIn('130학점', self.inputs[0]['attachment'])
        self.assertEqual(events[-1][0], 'done')

    async def test_compare(self):
        async def visible(chunks):
            return chunks
        events = dict([item async for item in self.rag.review('비교', ['130학점'], True, visible)])
        self.assertIn('130학점', self.rag.embed.await_args.args[0][0])
        self.assertIn('140학점', self.inputs[0]['context'])
        self.assertEqual(events['sources']['items'][0]['page'], '3')

    async def test_hidden_sources(self):
        events = [item async for item in self.rag.review('비교', ['130학점'], True, AsyncMock(return_value=[]))]
        self.assertEqual(self.inputs[0]['context'], '')
        self.assertTrue(any('찾지 못해' in data.get('text', '') for _, data in events))
