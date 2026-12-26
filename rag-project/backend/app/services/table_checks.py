"""Check explicit sums only, with consistent units and unambiguous headers."""
from decimal import Decimal
import re

from .pdf_review import ROW

NUMBER = re.compile(r"(-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(학점|만원|천원|원|명|%)?")
TOTAL = {"합계", "총계", "계", "총액", "총학점", "졸업학점"}


def number(text):
    match = NUMBER.fullmatch(text.strip())
    if match:
        return Decimal(match[1].replace(",", "")), match[2] or ""


def check(label, total, parts):
    if not total or not parts or any(not p or p[1] != total[1] for p in parts):
        return ""
    actual = sum(p[0] for p in parts)
    unit = total[1]
    result = "일치" if actual == total[0] else "불일치 가능성"
    return f"[산술 검산] {label} 기재 {total[0]}{unit}, 항목 합 {actual}{unit} ({result})"


def annotate(text):
    lines, records = [], []
    for line in text.splitlines():
        lines.append(line)
        if not line.startswith(ROW):
            records.clear()
            continue
        pairs = [cell.partition(": ") for cell in line[len(ROW):].split(" | ")]
        row = {k: v for k, sep, v in pairs if sep}
        if len(row) != len(pairs) or len(row) < 2:
            records.clear()
            continue
        first, *keys = row
        if records and list(records[-1]) != list(row):
            records.clear()
        if row[first] in TOTAL:
            for key in keys:
                result = check(key, number(row[key]), [number(r[key]) for r in records])
                if result:
                    lines.append(result)
            records.clear()
            continue
        records.append(row)
        # Only verify ratios whose numerator and denominator are explicitly labelled.
        for part, whole, label in [("집행액", "예산액", "집행률"), ("부분", "전체", "비율")]:
            if not {part, whole, label} <= row.keys():
                continue
            a, b, ratio = (number(row[k]) for k in (part, whole, label))
            if a and b and ratio and b[0] and a[1] == b[1] and ratio[1] == "%":
                computed = a[0] * 100 / b[0]
                tolerance = Decimal("0.5") * Decimal(10) ** ratio[0].as_tuple().exponent
                result = "일치" if abs(computed - ratio[0]) <= tolerance else "불일치 가능성"
                lines.append(f"[산술 검산] {label} 기재 {ratio[0]}%, 계산 {computed:.3f}% ({result})")
        totals = [k for k in row if k in TOTAL or k.endswith(" - 계")]
        if len(totals) == 1:
            key = totals[0]
            group = key[:-1] if key.endswith(" - 계") else ""
            parts = [number(v) for k, v in row.items() if k != key and k.startswith(group)
                     and (k != first or number(v))]
            if len(parts) >= 2:
                result = check(key, number(row[key]), parts)
                if result:
                    lines.append(result)
    return "\n".join(lines)
