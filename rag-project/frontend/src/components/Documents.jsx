import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Check,
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  FileText,
  Folder,
  FolderOpen,
  FolderPlus,
  FolderUp,
  GripVertical,
  RefreshCw,
  Search,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { requestJson } from '../api/request';
import { pdfUrl } from '../api/pdfs';

const dateFormat = new Intl.DateTimeFormat('ko-KR', { dateStyle: 'medium' });
const statusNames = { ready: '등록됨', indexing: '색인 중', deleting: '삭제 진행 중' };
const DEFAULT_CATEGORY = '미분류';
const DRAG_DOC_MIME = 'application/x-temprag-doc';

// 파일 크기를 KB 또는 MB로 표시합니다.
function fileSize(bytes) {
  return bytes >= 1048576 ? `${(bytes / 1048576).toFixed(1)} MB` : `${Math.ceil(bytes / 1024)} KB`;
}

// 폴더 일괄 업로드 시 상위 폴더명에서 카테고리를 추출합니다.
function inferCategoryFromPath(file, fallback) {
  const parts = (file.webkitRelativePath || '').split('/').filter(Boolean);
  if (parts.length >= 2) {
    return parts[parts.length - 2].trim() || fallback;
  }
  return fallback;
}

// VS Code 파일 탐색기 스타일의 카테고리별 PDF 관리 화면을 표시합니다.
export default function Documents() {
  const [categoryInfo, setCategoryInfo] = useState({ presets: [], categories: [], default: DEFAULT_CATEGORY });
  const [documents, setDocuments] = useState(null);
  const [query, setQuery] = useState('');
  const [sort, setSort] = useState('name');
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState('');
  const [errors, setErrors] = useState([]);
  const [listError, setListError] = useState('');

  // 폴더 열림/닫힘 상태, 카테고리 추가 입력, 드래그 앤 드롭 상태
  const [expanded, setExpanded] = useState(() => new Set(['교무처']));
  const [creatingCategory, setCreatingCategory] = useState(false);
  const [newCategoryName, setNewCategoryName] = useState('');
  const [dragOverCategory, setDragOverCategory] = useState(null);
  const [draggingDocId, setDraggingDocId] = useState(null);
  const [uploadTargetCategory, setUploadTargetCategory] = useState(DEFAULT_CATEGORY);
  const [useVision, setUseVision] = useState(false);

  const fileInputRef = useRef(null);
  const folderInputRef = useRef(null);
  const newCategoryInputRef = useRef(null);

  useEffect(() => {
    const controller = new AbortController();
    requestJson('/api/pdfs/categories', { signal: controller.signal })
      .then(setCategoryInfo)
      .catch(() => {});
    return () => controller.abort();
  }, [revision]);

  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => {
      const params = new URLSearchParams({ q: query, sort });
      requestJson(`/api/pdfs?${params}`, { signal: controller.signal })
        .then((data) => { setDocuments(data); setListError(''); })
        .catch((error) => { if (!controller.signal.aborted) setListError(error.message); });
    }, 150);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [query, sort, revision]);

  useEffect(() => {
    if (creatingCategory) {
      newCategoryInputRef.current?.focus();
    }
  }, [creatingCategory]);

  // 카테고리별 폴더 목록과 각 폴더에 속한 PDF 목록을 구성합니다.
  const folderEntries = useMemo(() => {
    const docs = documents || [];
    const grouped = new Map();
    const customMap = new Map();

    for (const item of categoryInfo.categories) {
      grouped.set(item.name, []);
      customMap.set(item.name, Boolean(item.custom));
    }
    for (const doc of docs) {
      const cat = doc.category || DEFAULT_CATEGORY;
      if (!grouped.has(cat)) {
        grouped.set(cat, []);
        customMap.set(cat, cat !== DEFAULT_CATEGORY && !categoryInfo.presets.includes(cat));
      }
      grouped.get(cat).push(doc);
    }

    const q = query.trim().toLowerCase();
    const entries = [];
    for (const [name, items] of grouped.entries()) {
      if (q && items.length === 0 && !name.toLowerCase().includes(q)) {
        continue;
      }
      entries.push({
        name,
        documents: items,
        custom: Boolean(customMap.get(name)),
      });
    }
    return entries;
  }, [categoryInfo, documents, query]);

  const allExpanded = folderEntries.length > 0 && folderEntries.every((folder) => expanded.has(folder.name));
  const totalDocs = documents?.length ?? 0;

  function toggleFolder(name) {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  }

  function expandFolder(name) {
    setExpanded((prev) => {
      if (prev.has(name)) return prev;
      const next = new Set(prev);
      next.add(name);
      return next;
    });
  }

  function toggleExpandAll() {
    if (allExpanded) {
      setExpanded(new Set());
    } else {
      setExpanded(new Set(folderEntries.map((folder) => folder.name)));
    }
  }

  // 여러 PDF 파일을 지정한 카테고리로 순서대로 업로드합니다.
  async function uploadFilesToCategory(fileList, categoryResolver) {
    const picked = Array.from(fileList || []);
    const pdfs = picked.filter((file) => file.name.toLowerCase().endsWith('.pdf'));
    const skipped = picked.length - pdfs.length;

    if (!pdfs.length) {
      setErrors(['PDF 파일(.pdf)만 업로드할 수 있습니다.']);
      return;
    }
    if (busy) return;

    setBusy(true);
    setErrors([]);
    let completed = 0;
    const failures = skipped > 0 ? [`PDF가 아닌 파일 ${skipped}개는 제외되었습니다.`] : [];
    const touchedFolders = new Set();

    try {
      for (const [index, file] of pdfs.entries()) {
        const category = categoryResolver(file);
        touchedFolders.add(category);
        setProgress(`색인 중 ${index + 1}/${pdfs.length} · [${category}] ${file.name}`);
        const body = new FormData();
        body.append('file', file);
        body.append('category', category);
        if (useVision) body.append('use_vision', 'true');
        try {
          await runIndexJob(file.name, body);
          completed++;
        } catch (error) {
          failures.push(`${file.name} · ${error.message}`);
        }
        setRevision((value) => value + 1);
      }
      setExpanded((prev) => new Set([...prev, ...touchedFolders]));
      setProgress(`${completed}개 등록 완료${failures.length ? ` · ${failures.length}건 안내` : ''}`);
      setErrors(failures);
    } finally {
      setBusy(false);
    }
  }

  async function runIndexJob(filename, body) {
    const { id } = await requestJson('/api/pdfs/jobs', { method: 'POST', body });
    while (true) {
      await new Promise(resolve => setTimeout(resolve, 1000));
      const job = await requestJson(`/api/pdfs/jobs/${id}`);
      if (job.state === 'done') return;
      if (job.state === 'error') throw new Error(job.message);
      setProgress(`${filename} · ${job.message}`);
    }
  }

  function reindex(doc) {
    const body = new FormData();
    body.append('document_id', doc.id);
    body.append('use_vision', String(useVision));
    return runIndexJob(doc.filename, body);
  }

  // 단일 PDF를 최신 표 파서(또는 비전 보조)로 재색인합니다.
  async function reindexDocument(doc) {
    if (busy || doc.status !== 'ready') return;
    setBusy(true);
    setErrors([]);
    const suffix = useVision ? ' (표 비전 보조)' : '';
    setProgress(`재색인 중 · ${doc.filename}${suffix}`);
    try {
      await reindex(doc);
      setProgress(`재색인 완료 · ${doc.filename}${suffix}`);
      setRevision((value) => value + 1);
    } catch (error) {
      setProgress('');
      setErrors([`${doc.filename} · ${error.message}`]);
    } finally {
      setBusy(false);
    }
  }

  // 등록된 모든 PDF를 순서대로 재색인합니다.
  async function reindexAllDocuments() {
    const readyDocs = (documents || []).filter((doc) => doc.status === 'ready');
    if (busy || readyDocs.length === 0) return;
    const modeLabel = useVision ? '표 비전(OCR) 보조 포함' : '최신 표 파서';
    if (!window.confirm(`등록된 PDF ${readyDocs.length}건을 ${modeLabel} 모드로 모두 재색인할까요?`)) return;

    setBusy(true);
    setErrors([]);
    let completed = 0;
    const failures = [];
    try {
      for (const [index, doc] of readyDocs.entries()) {
        setProgress(`재색인 중 ${index + 1}/${readyDocs.length} · ${doc.filename}`);
        try {
          await reindex(doc);
          completed++;
        } catch (error) {
          failures.push(`${doc.filename} · ${error.message}`);
        }
        setRevision((value) => value + 1);
      }
      setProgress(`${completed}/${readyDocs.length}건 재색인 완료${failures.length ? ` · ${failures.length}건 오류` : ''}`);
      setErrors(failures);
    } finally {
      setBusy(false);
    }
  }

  // 특정 폴더의 + 버튼으로 파일 선택창을 엽니다.
  function openFilePickerFor(categoryName) {
    if (busy) return;
    setUploadTargetCategory(categoryName);
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
      fileInputRef.current.click();
    }
  }

  function handlePickedFiles(event) {
    const target = uploadTargetCategory || DEFAULT_CATEGORY;
    uploadFilesToCategory(event.target.files, () => target);
    event.target.value = '';
  }

  function handlePickedFolder(event) {
    uploadFilesToCategory(event.target.files, (file) => inferCategoryFromPath(file, DEFAULT_CATEGORY));
    event.target.value = '';
  }

  // 새 카테고리를 추가합니다.
  async function submitNewCategory(event) {
    event.preventDefault();
    const trimmed = newCategoryName.trim();
    if (!trimmed || busy) return;
    setBusy(true);
    setErrors([]);
    try {
      const created = await requestJson('/api/pdfs/categories', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: trimmed }),
      });
      setNewCategoryName('');
      setCreatingCategory(false);
      expandFolder(created.name);
      setProgress(`카테고리 "${created.name}" 추가 완료`);
      setRevision((value) => value + 1);
    } catch (error) {
      setErrors([error.message]);
    } finally {
      setBusy(false);
    }
  }

  // 비어 있는 사용자 정의 카테고리를 삭제합니다.
  async function removeCategory(folder) {
    if (busy || !folder.custom || folder.documents.length > 0) return;
    if (!window.confirm(`빈 카테고리 “${folder.name}”을 삭제할까요?`)) return;
    setBusy(true);
    setErrors([]);
    setProgress('');
    try {
      await requestJson(`/api/pdfs/categories/${encodeURIComponent(folder.name)}`, { method: 'DELETE' });
      setProgress(`카테고리 "${folder.name}" 삭제 완료`);
      setRevision((value) => value + 1);
    } catch (error) {
      setErrors([error.message]);
    } finally {
      setBusy(false);
    }
  }

  // 드래그 앤 드롭으로 기존 PDF의 카테고리를 이동합니다.
  async function moveDocumentToCategory(doc, nextCategory) {
    if (busy || doc.category === nextCategory) return;
    setBusy(true);
    setErrors([]);
    setProgress('');
    try {
      await requestJson(`/api/pdfs/${doc.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ category: nextCategory }),
      });
      expandFolder(nextCategory);
      setProgress(`"${doc.filename}" → [${nextCategory}] 이동 완료`);
    } catch (error) {
      setErrors([error.message]);
    } finally {
      setRevision((value) => value + 1);
      setBusy(false);
    }
  }

  // 확인한 PDF를 삭제하고 목록을 갱신합니다.
  async function removeDocument(document) {
    if (!window.confirm(`“${document.filename}”과 검색 벡터를 삭제할까요?`)) return;
    setBusy(true);
    setErrors([]);
    setProgress('');
    try {
      await requestJson(`/api/pdfs/${document.id}`, { method: 'DELETE' });
      setProgress(`${document.filename} 삭제 완료`);
    } catch (error) {
      setErrors([error.message]);
    } finally {
      setRevision((value) => value + 1);
      setBusy(false);
    }
  }

  // 폴더 영역 드래그 진입/유지/이탈/드롭 이벤트 처리
  function handleFolderDragOver(event, categoryName) {
    event.preventDefault();
    event.stopPropagation();
    const isInternal = Array.from(event.dataTransfer.types || []).includes(DRAG_DOC_MIME);
    event.dataTransfer.dropEffect = isInternal ? 'move' : 'copy';
    if (dragOverCategory !== categoryName) {
      setDragOverCategory(categoryName);
    }
  }

  function handleFolderDragLeave(event, categoryName) {
    if (!event.currentTarget.contains(event.relatedTarget) && dragOverCategory === categoryName) {
      setDragOverCategory(null);
    }
  }

  function handleFolderDrop(event, categoryName) {
    event.preventDefault();
    event.stopPropagation();
    setDragOverCategory(null);
    if (busy) return;

    const internalRaw = event.dataTransfer.getData(DRAG_DOC_MIME);
    if (internalRaw) {
      try {
        const draggedDoc = JSON.parse(internalRaw);
        moveDocumentToCategory(draggedDoc, categoryName);
      } catch {
        // 무시
      }
      return;
    }

    if (event.dataTransfer.files?.length > 0) {
      uploadFilesToCategory(event.dataTransfer.files, () => categoryName);
    }
  }

  function handleFileDragStart(event, doc) {
    const payload = JSON.stringify({
      id: doc.id,
      filename: doc.filename,
      category: doc.category || DEFAULT_CATEGORY,
    });
    event.dataTransfer.setData(DRAG_DOC_MIME, payload);
    event.dataTransfer.effectAllowed = 'move';
    setDraggingDocId(doc.id);
  }

  function handleFileDragEnd() {
    setDraggingDocId(null);
    setDragOverCategory(null);
  }

  return (
    <section className="documents-page" aria-labelledby="documents-title">
      <div className="explorer-page-head">
        <div>
          <h1 id="documents-title">자료 관리</h1>
          <p className="explorer-subtitle">
            폴더를 클릭해 펼치거나 접고, PDF 파일을 원하는 부서 폴더로 드래그해 추가·이동할 수 있습니다.
          </p>
        </div>
        <div className="explorer-head-actions">
          <label className="vision-toggle" title="스캔 페이지나 병합이 깨진 표 페이지(최대 5쪽)만 선별해 설정된 비전 모델으로 보조 추출합니다">
            <input
              type="checkbox"
              checked={useVision}
              disabled={busy}
              onChange={(event) => setUseVision(event.target.checked)}
            />
            <span>표 비전(OCR) 보조</span>
          </label>
          <button
            type="button"
            className="secondary-button"
            disabled={busy || !totalDocs}
            onClick={reindexAllDocuments}
            title="등록된 모든 PDF를 최신 표 파서로 다시 색인합니다"
          >
            <RefreshCw size={15} />전체 재색인
          </button>
          <button
            type="button"
            className="primary-button"
            disabled={busy}
            onClick={() => { setCreatingCategory(true); setErrors([]); }}
          >
            <FolderPlus size={16} />카테고리 추가
          </button>
          <button
            type="button"
            className="secondary-button"
            disabled={busy}
            onClick={() => folderInputRef.current?.click()}
            title="부서별 폴더를 통째로 선택해 자동 분류 업로드"
          >
            <FolderUp size={16} />폴더 일괄 업로드
          </button>
          <input
            ref={fileInputRef}
            className="visually-hidden"
            type="file"
            accept=".pdf,application/pdf"
            multiple
            disabled={busy}
            onChange={handlePickedFiles}
          />
          <input
            ref={folderInputRef}
            className="visually-hidden"
            type="file"
            accept=".pdf,application/pdf"
            multiple
            webkitdirectory=""
            disabled={busy}
            onChange={handlePickedFolder}
          />
        </div>
      </div>

      {progress && <p className="document-progress" role="status">{progress}</p>}
      {errors.length > 0 && (
        <ul className="form-error" role="alert">
          {errors.map((error, index) => <li key={index}>{error}</li>)}
        </ul>
      )}

      <div className="explorer-shell">
        <div className="explorer-bar">
          <span className="explorer-bar-title">
            EXPLORER · 규정 문서 <span className="explorer-total">{totalDocs}개</span>
          </span>
          <div className="explorer-bar-controls">
            <label className="search-field explorer-search">
              <Search size={15} />
              <input
                type="search"
                aria-label="PDF 또는 카테고리 검색"
                placeholder="파일·카테고리 검색"
                value={query}
                maxLength={255}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
            <select aria-label="PDF 정렬" value={sort} onChange={(event) => setSort(event.target.value)}>
              <option value="name">이름순</option>
              <option value="newest">최신순</option>
              <option value="oldest">오래된순</option>
              <option value="size">크기순</option>
            </select>
            <button
              type="button"
              className="icon-button explorer-icon-btn"
              onClick={toggleExpandAll}
              title={allExpanded ? '모든 폴더 접기' : '모든 폴더 펼치기'}
              aria-label={allExpanded ? '모든 폴더 접기' : '모든 폴더 펼치기'}
            >
              {allExpanded ? <ChevronsDownUp size={16} /> : <ChevronsUpDown size={16} />}
            </button>
          </div>
        </div>

        {creatingCategory && (
          <form className="explorer-new-folder" onSubmit={submitNewCategory}>
            <FolderPlus size={16} className="explorer-folder-icon" aria-hidden="true" />
            <input
              ref={newCategoryInputRef}
              type="text"
              value={newCategoryName}
              maxLength={100}
              disabled={busy}
              placeholder="새 카테고리(부서) 이름을 입력하고 Enter"
              aria-label="새 카테고리 이름"
              onChange={(event) => setNewCategoryName(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Escape') {
                  setCreatingCategory(false);
                  setNewCategoryName('');
                }
              }}
            />
            <button type="submit" className="explorer-inline-confirm" disabled={busy || !newCategoryName.trim()} title="추가">
              <Check size={15} />추가
            </button>
            <button
              type="button"
              className="explorer-inline-cancel"
              disabled={busy}
              onClick={() => { setCreatingCategory(false); setNewCategoryName(''); }}
              title="취소"
            >
              <X size={15} />
            </button>
          </form>
        )}

        {listError && <p role="alert" className="form-error explorer-pad">{listError}</p>}
        {documents === null && !listError && <p className="muted explorer-pad">탐색기를 불러오는 중입니다.</p>}

        {documents !== null && folderEntries.length === 0 && (
          <p className="empty-documents explorer-empty">
            {query ? '검색 결과가 없습니다.' : '등록된 카테고리가 없습니다. 상단의 "카테고리 추가"를 눌러 폴더를 만들어 보세요.'}
          </p>
        )}

        {documents !== null && folderEntries.length > 0 && (
          <div className="explorer-tree" role="tree" aria-label="부서별 규정 폴더">
            {folderEntries.map((folder) => {
              const isOpen = Boolean(query.trim()) || expanded.has(folder.name);
              const isDropTarget = dragOverCategory === folder.name;
              return (
                <div
                  key={folder.name}
                  className={`explorer-folder ${isDropTarget ? 'is-drop-target' : ''}`}
                  role="treeitem"
                  aria-expanded={isOpen}
                  onDragOver={(event) => handleFolderDragOver(event, folder.name)}
                  onDragLeave={(event) => handleFolderDragLeave(event, folder.name)}
                  onDrop={(event) => handleFolderDrop(event, folder.name)}
                >
                  <div className="explorer-folder-row">
                    <button
                      type="button"
                      className="explorer-folder-toggle"
                      onClick={() => toggleFolder(folder.name)}
                    >
                      <span className="explorer-chevron" aria-hidden="true">
                        {isOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
                      </span>
                      <span className="explorer-folder-icon" aria-hidden="true">
                        {isOpen ? <FolderOpen size={16} /> : <Folder size={16} />}
                      </span>
                      <span className="explorer-folder-name">{folder.name}</span>
                      <span className="explorer-count">{folder.documents.length}</span>
                    </button>

                    {isDropTarget && (
                      <span className="explorer-drop-badge">여기에 놓아 추가/이동</span>
                    )}

                    <div className="explorer-folder-actions">
                      <button
                        type="button"
                        className="explorer-action-btn"
                        disabled={busy}
                        title={`${folder.name}에 PDF 추가`}
                        onClick={(event) => {
                          event.stopPropagation();
                          openFilePickerFor(folder.name);
                        }}
                      >
                        <Upload size={14} /><span>PDF 추가</span>
                      </button>
                      {folder.custom && folder.documents.length === 0 && (
                        <button
                          type="button"
                          className="explorer-action-btn danger"
                          disabled={busy}
                          title={`${folder.name} 빈 카테고리 삭제`}
                          aria-label={`${folder.name} 삭제`}
                          onClick={(event) => {
                            event.stopPropagation();
                            removeCategory(folder);
                          }}
                        >
                          <Trash2 size={14} />
                        </button>
                      )}
                    </div>
                  </div>

                  {isOpen && (
                    <div className="explorer-children" role="group">
                      {folder.documents.length === 0 ? (
                        <button
                          type="button"
                          className="explorer-empty-drop"
                          disabled={busy}
                          onClick={() => openFilePickerFor(folder.name)}
                        >
                          <Upload size={14} aria-hidden="true" />
                          <span>PDF 파일을 이 폴더로 드래그하거나 클릭해 추가하세요</span>
                        </button>
                      ) : (
                        folder.documents.map((doc) => {
                          const registeredOn = dateFormat.format(new Date(doc.uploaded_at));
                          const size = fileSize(doc.size_bytes);
                          const isDragging = draggingDocId === doc.id;
                          return (
                            <div
                              key={doc.id}
                              className={`explorer-file ${isDragging ? 'is-dragging' : ''}`}
                              draggable={doc.status === 'ready' && !busy}
                              onDragStart={(event) => handleFileDragStart(event, doc)}
                              onDragEnd={handleFileDragEnd}
                            >
                              <span className="explorer-drag-handle" title="다른 폴더로 드래그해 이동" aria-hidden="true">
                                <GripVertical size={14} />
                              </span>
                              <FileText size={15} className="explorer-file-icon" aria-hidden="true" />
                              <span className="explorer-file-name">
                                {doc.status === 'ready' ? (
                                  <a
                                    className="pdf-link"
                                    href={pdfUrl(doc.id)}
                                    target="_blank"
                                    rel="noopener"
                                    title="PDF 새 탭에서 열기"
                                  >
                                    {doc.filename}
                                  </a>
                                ) : (
                                  <span>{doc.filename}</span>
                                )}
                              </span>
                              <span className="explorer-file-meta">
                                {doc.status !== 'ready' && (
                                  <span className={`document-status status-${doc.status}`}>
                                    {statusNames[doc.status]}
                                  </span>
                                )}
                                <span className="explorer-meta-text">{registeredOn}</span>
                                <span className="explorer-meta-text">{size}</span>
                              </span>
                              <button
                                type="button"
                                className="explorer-file-reindex"
                                disabled={busy || doc.status !== 'ready'}
                                aria-label={`${doc.filename} 재색인`}
                                title={useVision ? 'Docling + 표 비전(OCR) 보조 재색인' : 'Docling 표 파서로 재색인'}
                                onClick={() => reindexDocument(doc)}
                              >
                                <RefreshCw size={14} />
                              </button>
                              <button
                                type="button"
                                className="explorer-file-delete"
                                disabled={busy}
                                aria-label={`${doc.filename} 삭제`}
                                title="삭제"
                                onClick={() => removeDocument(doc)}
                              >
                                <Trash2 size={14} />
                              </button>
                            </div>
                          );
                        })
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </section>
  );
}
