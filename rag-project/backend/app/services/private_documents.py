"""Conversation-local retrieval. Caller holds the chat lock and has checked ownership."""
import math
import re

from .attachment_parser import PreparedAttachment
from .rag_service import EmbeddingError, indexed_chunks


async def metadata(db, chat):
    rows = await db.fetch("""
        SELECT a.id, a.filename, count(*) AS pages, c.compare_documents AS compare
        FROM chat_attachments a JOIN conversations c ON c.id=a.conversation_id
        JOIN chat_attachment_pages p ON p.attachment_id=a.id
        WHERE a.conversation_id=$1 GROUP BY a.id,c.compare_documents ORDER BY a.id
    """, chat)
    return [dict(row) for row in rows]


async def save(db, chat, items, compare, rag):
    # Prepare vectors outside the transaction. A failed replacement leaves old pages intact.
    chunks = []
    vectors = []
    if sum(len(p) for item in items for p in item.pages) > rag.settings.max_context_chars // 2:
        chunks = [(i, n, text) for i, item in enumerate(items)
                  for n, text in indexed_chunks(item.pages)]
        try:
            for start in range(0, len(chunks), 8):
                batch = [f"{items[i].filename} {n}쪽\n{text}" for i, n, text in chunks[start:start+8]]
                vectors.extend(await rag.embed(batch))
        except EmbeddingError:
            vectors = []
    async with db.transaction():
        await db.execute("DELETE FROM chat_attachments WHERE conversation_id=$1", chat)
        await db.execute("UPDATE conversations SET compare_documents=$2 WHERE id=$1", chat, compare)
        ids = []
        for item in items:
            key = await db.fetchval("""INSERT INTO chat_attachments(conversation_id,filename,skipped)
                VALUES($1,$2,$3) RETURNING id""", chat, item.filename, item.skipped_ocr_pages)
            ids.append(key)
            await db.executemany("INSERT INTO chat_attachment_pages VALUES($1,$2,$3)",
                                 [(key, n, p.replace("\x00", "")) for n, p in enumerate(item.pages, 1)])
        if vectors:
            await db.executemany("""INSERT INTO chat_attachment_chunks
                (attachment_id,page_no,content,model,embedding) VALUES($1,$2,$3,$4,$5)""",
                [(ids[i], n, text, rag.settings.embedding_model, vector)
                 for (i, n, text), vector in zip(chunks, vectors, strict=True)])
    return bool(chunks and not vectors)


def cosine(x, y):
    if len(x) != len(y):
        return -1
    return sum(a*b for a, b in zip(x, y)) / (math.hypot(*x)*math.hypot(*y) or 1)


async def load(db, chat, question, rag, history):
    docs = await db.fetch("""SELECT a.id, filename, skipped, array_agg(p.content ORDER BY page_no) AS pages
        FROM chat_attachments a JOIN chat_attachment_pages p ON p.attachment_id=a.id
        WHERE conversation_id=$1 GROUP BY a.id ORDER BY a.id""", chat)
    items = [PreparedAttachment(d['filename'], d['pages'], skipped_ocr_pages=d['skipped']) for d in docs]
    if not docs or re.search(r"전체|종합|모든|전부|모순", question):
        return items
    pages = {int(n) for n in re.findall(r"(\d{1,5})\s*(?:쪽|페이지)", question)}
    if pages and not re.search(r"\d\s*[-~–]|부터", question):
        if all(any(1 <= n <= len(item.pages) for item in items) for n in pages):
            for item in items:
                item.selected = pages
        return items
    if re.search(r"요약|검토|비교|대조", question):
        return items
    rows = await db.fetch("""SELECT k.attachment_id,k.page_no,k.embedding FROM chat_attachment_chunks k
        JOIN chat_attachments a ON a.id=k.attachment_id WHERE a.conversation_id=$1 AND k.model=$2""",
        chat, rag.settings.embedding_model)
    if not rows:
        return items
    try:
        query, = await rag.embed(["\n".join([m['content'][:200] for m in history[-2:]] + [question])])
    except EmbeddingError:
        return items
    ranked = sorted(rows, key=lambda r: cosine(query, r['embedding']), reverse=True)
    selected = list(dict.fromkeys((r['attachment_id'], r['page_no']) for r in ranked))[:5]
    for d, item in zip(docs, items):
        item.selected = {n for key, n in selected if key == d['id']}
    return items
