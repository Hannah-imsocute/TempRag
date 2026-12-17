from io import BytesIO
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.pdf_review import extract_pdf, format_rows, search_passages, sections
from app.services.rag_service import read_pdf_chunks, split_page
from test_pdf_review import sample_pdf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject


def grid_pdf():
    writer = PdfWriter()
    page = writer.add_page(PdfReader(BytesIO(sample_pdf())).pages[0])
    commands = ["BT /F1 10 Tf 10 270 Td (Graduation) Tj ET"]
    rows = [('Course', 'Total', 'Major', 'General'), ('4-year', '130', '90', '25'),
            ('Advanced', '130', '', '')]
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            x, y = 10 + 70 * j, 230 - 25 * i
            commands.append(f"{x} {y} 70 25 re S")
            commands.append(f"BT /F1 10 Tf {x+4} {y+8} Td ({value}) Tj ET")
    commands.append("BT /F1 10 Tf 10 160 Td (Footer 13) Tj ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(commands).encode())
    page[NameObject('/Contents')] = writer._add_object(stream)
    data = BytesIO()
    writer.write(data)
    return data.getvalue()


class TableTests(unittest.TestCase):
    def test_grid_in_both_paths(self):
        data = grid_pdf()
        pages = extract_pdf(data)
        chunks = read_pdf_chunks(BytesIO(data))
        for texts in (pages, [text for _, text in chunks]):
            text = "\n".join(texts)
            self.assertEqual(text.count("Course: 4-year | Total: 130 | Major: 90 | General: 25"), 1)
            self.assertIn("Course: Advanced | Total: 130 | Major: 미기재 | General: 미기재", text)
            self.assertIn("Footer 13", text)
        self.assertFalse(any("Footer" in text and "4-year" in text for _, text in chunks))

    def test_korean_credit_rows(self):
        rows = format_rows([['학제', '전체', '전공학점', '교양학점'],
                            ['학사학위과정 (4년제)', '130학점 이상', '90학점 이상', '25학점 이상'],
                            ['전문기술석사과정', '27학점 이상', '', None]])
        self.assertEqual(rows[0], '[표 행] 학제: 학사학위과정 (4년제) | 전체: 130학점 이상 | 전공학점: 90학점 이상 | 교양학점: 25학점 이상')
        self.assertEqual(rows[1].count('미기재'), 2)

    def test_long_table_keeps_each_row(self):
        rows = format_rows([['과정', '최소학점']] + [[str(i), f'{i}학점 이상'] for i in range(100)])
        text = '졸업요건\n' + '\n'.join(rows)
        for parts in (list(split_page(text)), list(search_passages(text)), list(sections([text], 420))):
            self.assertGreater(len(parts), 1)
            self.assertEqual([line for part in parts for line in part.splitlines() if line.startswith('[표 행]')], rows)
