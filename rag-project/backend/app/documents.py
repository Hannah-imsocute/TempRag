import asyncio
import logging
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryFile
from typing import BinaryIO, Literal
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pypdf.errors import PyPdfError

from app.auth import Admin, User
from app.categories import DEFAULT_CATEGORY, PRESET_CATEGORIES, normalize_category
from app.database import operation
from app.schemas import CategoryCreateRequest, CategoryUpdateRequest
from app.services.rag_service import EmbeddingError, read_pdf_chunks

router = APIRouter(prefix="/api/pdfs")
logger = logging.getLogger(__name__)
FIELDS = "id, filename, category, size_bytes, uploaded_at, status, chunk_count"
ORDER = {
    "newest": "uploaded_at DESC",
    "oldest": "uploaded_at ASC",
    "name": "lower(filename), filename",
    "size": "size_bytes DESC",
    "category": "category, lower(filename), filename",
}


# In-process jobs for the single Uvicorn worker. Only the initiating admin may poll.
_jobs = {}
MAX_ADMIN_PDF_BYTES = 100 * 1024 * 1024


def _copy_bounded(src: BinaryIO, dst: BinaryIO, max_bytes: int = MAX_ADMIN_PDF_BYTES) -> int:
    total = 0
    while True:
        chunk = src.read(65536)
        if not chunk:
            return total
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(413, "PDF 파일 크기는 100MB 이하만 업로드할 수 있습니다.")
        dst.write(chunk)


@router.get("/jobs/{job_id}")
async def job_status(job_id: UUID, admin: Admin):
    job = _jobs.get(job_id)
    if not job or job["owner"] != admin["id"]:
        raise HTTPException(404, "작업을 찾을 수 없습니다.")
    return job


@router.post("/jobs", status_code=202)
async def schedule_pdf(request: Request, admin: Admin, tasks: BackgroundTasks,
                       file: UploadFile | None = File(None), document_id: UUID | None = Form(None),
                       category: str = Form(DEFAULT_CATEGORY), use_vision: bool = Form(False)):
    if (file is None) == (document_id is None):
        raise HTTPException(422, "PDF 또는 재색인할 문서 하나를 지정해 주세요.")
    job_id = uuid4()
    copy = None
    if file:
        copy = UploadFile(TemporaryFile(), filename=file.filename, size=file.size)
        try:
            await run_in_threadpool(_copy_bounded, file.file, copy.file)
            await copy.seek(0)
        except BaseException:
            await copy.close()
            raise
    job = _jobs[job_id] = dict(owner=admin["id"], state="running", message="페이지 분석 중")
    request.state.progress = lambda message: job.update(message=message)

    async def run():
        try:
            if copy:
                await upload_pdf(copy, request, admin, category, use_vision)
            else:
                await reindex_pdf(document_id, request, admin, use_vision)
            job.update(state="done", message="색인 완료")
        except HTTPException as exc:
            job.update(state="error", message=exc.detail)
        except Exception:
            logger.exception("PDF 처리 실패")
            job.update(state="error", message="PDF 처리 실패")
        finally:
            if copy:
                await copy.close()
            asyncio.get_running_loop().call_later(1800, _jobs.pop, job_id, None)

    tasks.add_task(run)
    return {"id": job_id}


# 기존 업로드 파일을 PostgreSQL 문서 목록에 등록합니다.
async def import_existing_files(pool, directory: Path, collection: str) -> None:
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        if path.suffix.lower() == ".pdf" and path.is_file() and not path.is_symlink():
            await pool.execute(
                """INSERT INTO pdf_documents (id, filename, collection, size_bytes, status, legacy)
                   VALUES ($1, $2, $3, $4, 'ready', true) ON CONFLICT (filename) DO NOTHING""",
                uuid4(), path.name, collection, path.stat().st_size,
            )


# PDF 원본을 업로드 폴더에 저장합니다.
def save_pdf(source: BinaryIO, path: Path) -> None:
    path.parent.mkdir(exist_ok=True)
    source.seek(0)
    with NamedTemporaryFile(dir=path.parent) as temporary:
        shutil.copyfileobj(source, temporary)
        temporary.flush()
        path.hardlink_to(temporary.name)


# 문서의 벡터, 원본 파일, 메타데이터를 정리합니다.
async def remove_document(connection, rag, path: Path, document) -> None:
    await rag.weaviate.delete_pdf(document["id"], document["filename"], document["collection"], document["legacy"])
    path.unlink(missing_ok=True)
    await connection.execute("DELETE FROM pdf_documents WHERE id=$1", document["id"])


# 등록된 카테고리 목록과 각 카테고리의 문서 수를 반환합니다.
@router.get("/categories")
async def list_categories(request: Request, user: User):
    state = request.app.state
    rows = await state.db.fetch(
        """SELECT category, COUNT(*)::int AS count FROM pdf_documents
           WHERE collection=$1 AND status='ready' GROUP BY category""",
        state.settings.weaviate_collection,
    )
    custom_rows = await state.db.fetch("SELECT name FROM pdf_categories ORDER BY created_at, name")
    counts = {row["category"]: row["count"] for row in rows}
    custom_names = [row["name"] for row in custom_rows]
    ordered = list(PRESET_CATEGORIES)
    for name in custom_names:
        if name not in ordered and name != DEFAULT_CATEGORY:
            ordered.append(name)
    for extra in sorted(counts):
        if extra not in ordered and extra != DEFAULT_CATEGORY:
            ordered.append(extra)
    if counts.get(DEFAULT_CATEGORY, 0) > 0:
        ordered.append(DEFAULT_CATEGORY)
    preset_set = set(PRESET_CATEGORIES)
    return {
        "presets": list(PRESET_CATEGORIES),
        "default": DEFAULT_CATEGORY,
        "categories": [
            {
                "name": name,
                "count": counts.get(name, 0),
                "custom": name not in preset_set and name != DEFAULT_CATEGORY,
            }
            for name in ordered
        ],
    }


# 새 카테고리 폴더를 등록합니다.
@router.post("/categories", status_code=201)
async def create_category(body: CategoryCreateRequest, request: Request, admin: Admin):
    try:
        name = normalize_category(body.name)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    if name == DEFAULT_CATEGORY or any(c in name for c in ("/", "\\")):
        raise HTTPException(400, "사용할 수 없는 카테고리 이름입니다.")
    if name in PRESET_CATEGORIES:
        raise HTTPException(409, "이미 존재하는 카테고리입니다.")
    inserted = await request.app.state.db.fetchval(
        "INSERT INTO pdf_categories (name) VALUES ($1) ON CONFLICT (name) DO NOTHING RETURNING name",
        name,
    )
    if not inserted:
        raise HTTPException(409, "이미 존재하는 카테고리입니다.")
    return {"name": name, "count": 0, "custom": True}


# 비어 있는 사용자 정의 카테고리를 삭제합니다.
@router.delete("/categories/{category_name}", status_code=204)
async def delete_category(category_name: str, request: Request, admin: Admin):
    name = category_name.strip()
    if name == DEFAULT_CATEGORY or name in PRESET_CATEGORIES:
        raise HTTPException(400, "기본 카테고리는 삭제할 수 없습니다.")
    state = request.app.state
    in_use = await state.db.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pdf_documents WHERE category=$1)",
        name,
    )
    if in_use:
        raise HTTPException(409, "문서가 들어 있는 카테고리는 삭제할 수 없습니다.")
    await state.db.execute("DELETE FROM pdf_categories WHERE name=$1", name)


# 파일명 검색과 카테고리, 정렬을 적용한 PDF 목록을 반환합니다.
@router.get("")
async def list_pdfs(
    request: Request, admin: Admin, q: str = Query(default="", max_length=255),
    category: str = Query(default="", max_length=100),
    sort: Literal["newest", "oldest", "name", "size", "category"] = "newest",
):
    return await request.app.state.db.fetch(
        f"""SELECT {FIELDS} FROM pdf_documents
            WHERE (strpos(lower(filename), lower($1)) > 0 OR strpos(lower(category), lower($1)) > 0 OR $1 = '')
              AND ($2 = '' OR category = $2)
            ORDER BY {ORDER[sort]}, id""",
        q.strip(), category.strip(),
    )


# 로그인한 사용자가 볼 수 있는 PDF 원본을 브라우저에 표시합니다.
@router.head("/{document_id}/file", include_in_schema=False)
@router.get("/{document_id}/file", response_class=FileResponse)
async def open_pdf(document_id: UUID, request: Request, user: User):
    state = request.app.state
    filename = await state.db.fetchval(
        """SELECT filename FROM pdf_documents
           WHERE id=$1 AND status='ready' AND (collection=$2 OR $3::boolean)""",
        document_id, state.settings.weaviate_collection, user["role"] == "admin",
    )
    if not filename or Path(filename).suffix.lower() != ".pdf" or any(c in filename for c in ("/", "\\", "\x00")):
        raise HTTPException(404, "열 수 있는 PDF 파일이 없습니다.")
    path = state.uploads_dir / filename
    if path.is_symlink() or not path.is_file():
        raise HTTPException(404, "열 수 있는 PDF 파일이 없습니다.")
    return FileResponse(
        path, media_type="application/pdf", filename=filename, content_disposition_type="inline",
        headers={"X-Content-Type-Options": "nosniff"},
    )


# 관리자 PDF를 검증하고 원본 및 벡터를 저장합니다.
@router.post("", status_code=201)
async def upload_pdf(
    file: UploadFile, request: Request, admin: Admin,
    category: str = Form(default=DEFAULT_CATEGORY),
    use_vision: bool = Form(default=False),
):
    try:
        normalized_category = normalize_category(category)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    name = file.filename or ""
    if Path(name).suffix.lower() != ".pdf" or any(c in name for c in ("/", "\\", "\x00")):
        raise HTTPException(400, "PDF 파일을 선택해 주세요.")
    if len(name.encode("utf-8")) > 255:
        raise HTTPException(400, "파일 이름이 너무 깁니다.")
    if await file.read(5) != b"%PDF-":
        raise HTTPException(400, "유효한 PDF 파일이 아닙니다.")
    await file.seek(0)
    state = request.app.state
    try:
        if use_vision:
            raw_bytes = await file.read()
            await file.seek(0)
            chunks = await state.rag.read_pdf_chunks_with_vision(raw_bytes, filename=name, progress=getattr(request.state, "progress", None))
        else:
            chunks = await run_in_threadpool(read_pdf_chunks, file.file, name, getattr(request.state, "progress", None))
    except (PyPdfError, ValueError) as error:
        raise HTTPException(400, "PDF를 읽을 수 없습니다.") from error
    if not chunks:
        raise HTTPException(422, "PDF에서 추출할 텍스트가 없습니다.")

    path = state.uploads_dir / name
    async with operation(state.db, f"pdf:{name}") as connection:
        if connection is None or path.exists():
            raise HTTPException(409, "같은 이름의 PDF가 이미 있거나 처리 중입니다.")
        if normalized_category != DEFAULT_CATEGORY and normalized_category not in PRESET_CATEGORIES:
            await connection.execute(
                "INSERT INTO pdf_categories (name) VALUES ($1) ON CONFLICT (name) DO NOTHING",
                normalized_category,
            )
        document = await connection.fetchrow(
            """INSERT INTO pdf_documents (id, filename, category, collection, size_bytes, status, uploaded_by)
               VALUES ($1, $2, $3, $4, $5, 'indexing', $6) ON CONFLICT (filename) DO NOTHING RETURNING *""",
            uuid4(), name, normalized_category, state.settings.weaviate_collection, file.size or 0, admin["id"],
        )
        if not document:
            raise HTTPException(409, "같은 이름의 PDF가 이미 있거나 처리 중입니다.")

        saved = False
        indexing_started = False
        try:
            with CancelScope(shield=True):
                await run_in_threadpool(save_pdf, file.file, path)
                saved = True
            getattr(request.state, "progress", lambda _: None)("벡터 저장 중")
            indexing_started = True
            await state.rag.index_pdf(document["id"], name, chunks, category=normalized_category)
            return await connection.fetchrow(
                f"UPDATE pdf_documents SET status='ready', chunk_count=$2 WHERE id=$1 RETURNING {FIELDS}",
                document["id"], len(chunks),
            )
        except (Exception, asyncio.CancelledError) as error:
            with CancelScope(shield=True):
                try:
                    if indexing_started:
                        await remove_document(connection, state.rag, path, document)
                    else:
                        if saved:
                            path.unlink(missing_ok=True)
                        await connection.execute("DELETE FROM pdf_documents WHERE id=$1", document["id"])
                except Exception:
                    logger.exception("PDF 정리 실패: %s", document["id"])
            if isinstance(error, asyncio.CancelledError):
                raise
            if isinstance(error, EmbeddingError):
                raise HTTPException(503, str(error)) from error
            logger.exception("PDF 업로드 실패: %s", document["id"])
            raise HTTPException(502, "PDF 저장에 실패했습니다. 자료 목록을 확인해 주세요.") from error


# 기존 PDF 문서의 카테고리를 변경합니다.
@router.patch("/{document_id}")
async def update_pdf_category(
    document_id: UUID, body: CategoryUpdateRequest, request: Request, admin: Admin,
):
    try:
        normalized_category = normalize_category(body.category)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    state = request.app.state
    document = await state.db.fetchrow("SELECT * FROM pdf_documents WHERE id=$1", document_id)
    if not document:
        raise HTTPException(404, "문서를 찾을 수 없습니다.")
    async with operation(state.db, f"pdf:{document['filename']}") as connection:
        if connection is None:
            raise HTTPException(409, "문서가 처리 중입니다. 잠시 후 다시 시도해 주세요.")
        if normalized_category != DEFAULT_CATEGORY and normalized_category not in PRESET_CATEGORIES:
            await connection.execute(
                "INSERT INTO pdf_categories (name) VALUES ($1) ON CONFLICT (name) DO NOTHING",
                normalized_category,
            )
        updated = await connection.fetchrow(
            f"UPDATE pdf_documents SET category=$2 WHERE id=$1 RETURNING {FIELDS}",
            document_id, normalized_category,
        )
        try:
            await state.rag.weaviate.update_pdf_category(
                document["id"], document["filename"], document["collection"], document["legacy"], normalized_category,
            )
        except Exception:
            logger.warning("Weaviate 카테고리 메타데이터 동기화 실패: %s", document_id, exc_info=True)
        return updated


# 기존 PDF 문서를 최신 표 파서(선택적 비전 보조 포함)로 다시 색인합니다.
@router.post("/{document_id}/reindex")
async def reindex_pdf(
    document_id: UUID,
    request: Request,
    admin: Admin,
    use_vision: bool = Query(default=False),
):
    state = request.app.state
    document = await state.db.fetchrow("SELECT * FROM pdf_documents WHERE id=$1", document_id)
    if not document:
        raise HTTPException(404, "문서를 찾을 수 없습니다.")
    name = document["filename"]
    path = state.uploads_dir / name
    if path.is_symlink() or not path.is_file():
        raise HTTPException(404, "서버에 원본 PDF 파일이 없어 재색인할 수 없습니다.")

    async with operation(state.db, f"pdf:{name}") as connection:
        if connection is None:
            raise HTTPException(409, "문서가 처리 중입니다. 잠시 후 다시 시도해 주세요.")
        try:
            if use_vision:
                raw_bytes = await run_in_threadpool(path.read_bytes)
                chunks = await state.rag.read_pdf_chunks_with_vision(raw_bytes, filename=name, progress=getattr(request.state, "progress", None))
            else:
                def _read_from_disk():
                    with path.open("rb") as fp:
                        return read_pdf_chunks(fp, filename=name, progress=getattr(request.state, "progress", None))
                chunks = await run_in_threadpool(_read_from_disk)
        except (PyPdfError, ValueError) as error:
            raise HTTPException(400, "PDF를 읽을 수 없습니다.") from error
        if not chunks:
            raise HTTPException(422, "PDF에서 추출할 텍스트가 없습니다.")

        getattr(request.state, "progress", lambda _: None)("임베딩 계산 중")
        try:
            embedded = await state.rag.embed_pdf(name, chunks)
        except EmbeddingError as error:
            raise HTTPException(503, str(error)) from error
        # Leave the prior model's collection untouched during migration.
        target = state.settings.weaviate_collection
        await connection.execute("UPDATE pdf_documents SET status='indexing' WHERE id=$1", document_id)
        try:
            await state.rag.weaviate.delete_pdf(document_id, name, target,
                                                document["legacy"] and target == document["collection"])
            await state.rag.weaviate.store_pdf(document_id, name, embedded, category=document["category"])
            return await connection.fetchrow(
                f"""UPDATE pdf_documents
                    SET status='ready', legacy=false, collection=$2, chunk_count=$3
                    WHERE id=$1 RETURNING {FIELDS}""",
                document_id, state.settings.weaviate_collection, len(chunks),
            )
        except (Exception, asyncio.CancelledError) as error:
            if target != document["collection"]:
                with CancelScope(shield=True):
                    await connection.execute("UPDATE pdf_documents SET status='ready' WHERE id=$1", document_id)
            if isinstance(error, asyncio.CancelledError):
                raise
            if isinstance(error, EmbeddingError):
                raise HTTPException(503, str(error)) from error
            logger.exception("PDF 재색인 실패: %s", document_id)
            raise HTTPException(502, "PDF 재색인에 실패했습니다. 잠시 후 다시 시도해 주세요.") from error


# 선택한 PDF와 연결된 벡터를 삭제합니다.
@router.delete("/{document_id}", status_code=204)
async def delete_pdf(document_id: UUID, request: Request, admin: Admin):
    state = request.app.state
    document = await state.db.fetchrow("SELECT filename FROM pdf_documents WHERE id=$1", document_id)
    if not document:
        return
    name = document["filename"]
    async with operation(state.db, f"pdf:{name}") as connection:
        if connection is None:
            raise HTTPException(409, "문서가 처리 중입니다. 잠시 후 다시 시도해 주세요.")
        document = await connection.fetchrow(
            "UPDATE pdf_documents SET status='deleting' WHERE id=$1 RETURNING *", document_id
        )
        if document:
            try:
                await remove_document(connection, state.rag, state.uploads_dir / name, document)
            except Exception as error:
                logger.exception("PDF 삭제 실패: %s", document_id)
                raise HTTPException(502, "자료 삭제를 완료하지 못했습니다. 다시 시도해 주세요.") from error
