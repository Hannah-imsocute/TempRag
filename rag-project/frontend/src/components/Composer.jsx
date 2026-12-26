import { ArrowUp, FileText, Image as ImageIcon, Paperclip, Square, X } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';

const MAX_FILES = 5;
const MAX_FILE_BYTES = 10 * 1024 * 1024;
const MAX_TOTAL_BYTES = 25 * 1024 * 1024;
const SUPPORTED_EXT_RE = /\.(pdf|hwp|hwpx|docx|txt|md|png|jpe?g|webp|bmp|gif)$/i;
const IMAGE_EXT_RE = /\.(png|jpe?g|webp|bmp|gif)$/i;
const ACCEPT_ATTR = '.pdf,.hwp,.hwpx,.docx,.txt,.md,.png,.jpg,.jpeg,.webp,.bmp,.gif,application/pdf,image/*';

function isImageFile(file) {
  return Boolean(file?.type?.startsWith('image/') || IMAGE_EXT_RE.test(file?.name || ''));
}

function isSupportedFile(file) {
  return Boolean(file && (SUPPORTED_EXT_RE.test(file.name || '') || file.type?.startsWith('image/')));
}

function extFromMime(mime) {
  if (!mime) return 'png';
  if (mime.includes('jpeg') || mime.includes('jpg')) return 'jpg';
  if (mime.includes('webp')) return 'webp';
  if (mime.includes('gif')) return 'gif';
  if (mime.includes('bmp')) return 'bmp';
  return 'png';
}

function normalizePastedImage(file, index) {
  const hasRealName = file.name && !/^image\.[a-z0-9]+$/i.test(file.name);
  if (hasRealName) return file;
  const ext = extFromMime(file.type);
  return new File([file], `캡쳐-이미지-${index}.${ext}`, {
    type: file.type || `image/${ext}`,
    lastModified: Date.now(),
  });
}

export default function Composer({ attachment, setAttachment, value, onChange, onSubmit, isStreaming, disabled, onStop }) {
  const picker = useRef(null);
  const pasteCounter = useRef(0);
  const [error, setError] = useState('');
  const [dragging, setDragging] = useState(false);
  const [previews, setPreviews] = useState([]);
  const busy = disabled || isStreaming;
  const files = attachment?.files ?? [];

  // 이미지 파일 미리보기 URL을 생성하고 정리합니다.
  useEffect(() => {
    const urls = files.map((file) => (isImageFile(file) ? URL.createObjectURL(file) : null));
    setPreviews(urls);
    return () => {
      urls.forEach((url) => {
        if (url) URL.revokeObjectURL(url);
      });
    };
  }, [files]);

  function addFiles(incoming, fromPaste = false) {
    if (!incoming?.length) return;
    const current = attachment?.files ?? [];
    const next = [...current];
    let totalBytes = next.reduce((sum, item) => sum + item.size, 0);

    for (const raw of incoming) {
      if (!isSupportedFile(raw)) {
        setError('PDF, HWP, HWPX, DOCX, TXT, 이미지(PNG/JPG/WEBP) 파일만 첨부할 수 있습니다.');
        return;
      }
      if (!raw.size || raw.size > MAX_FILE_BYTES) {
        setError('파일은 개당 10MB 이하로 첨부해 주세요.');
        return;
      }
      if (next.length >= MAX_FILES) {
        setError(`파일은 한 번에 최대 ${MAX_FILES}개까지 첨부할 수 있습니다.`);
        return;
      }
      if (totalBytes + raw.size > MAX_TOTAL_BYTES) {
        setError('첨부 파일 총 크기는 25MB 이하여야 합니다.');
        return;
      }
      const file = fromPaste && isImageFile(raw)
        ? normalizePastedImage(raw, ++pasteCounter.current)
        : raw;
      next.push(file);
      totalBytes += file.size;
    }

    setError('');
    setAttachment({
      files: next,
      compare: attachment ? attachment.compare : true,
    });
  }

  function selectFiles(event) {
    const picked = Array.from(event.target.files || []);
    event.target.value = '';
    addFiles(picked, false);
  }

  function removeFile(index) {
    const remaining = files.filter((_, i) => i !== index);
    setError('');
    if (remaining.length === 0) {
      setAttachment(null);
    } else {
      setAttachment({ ...attachment, files: remaining });
    }
  }

  // 클립보드에 이미지가 있으면 Ctrl+V로 바로 첨부합니다(HTTP 환경에서도 동작).
  function handlePaste(event) {
    if (busy) return;
    const items = Array.from(event.clipboardData?.items || []);
    const pastedImages = items
      .filter((item) => item.kind === 'file' && item.type.startsWith('image/'))
      .map((item) => item.getAsFile())
      .filter(Boolean);

    if (pastedImages.length > 0) {
      event.preventDefault();
      addFiles(pastedImages, true);
    }
  }

  function handleDragOver(event) {
    if (busy) return;
    if (event.dataTransfer?.types?.includes('Files')) {
      event.preventDefault();
      setDragging(true);
    }
  }

  function handleDragLeave(event) {
    if (!event.currentTarget.contains(event.relatedTarget)) {
      setDragging(false);
    }
  }

  function handleDrop(event) {
    event.preventDefault();
    setDragging(false);
    if (busy) return;
    const dropped = Array.from(event.dataTransfer?.files || []);
    addFiles(dropped, false);
  }

  // 질문 없이 첨부만 전송하면 선택한 검토 방식을 사용합니다.
  function send(event) {
    event.preventDefault();
    if (!busy && (value.trim() || files.length > 0)) {
      const fallbackQuestion = attachment?.compare
        ? '첨부 문서를 학교 규정과 비교해 검토해 줘.'
        : '첨부 문서를 검토해 줘.';
      onSubmit(value.trim() || fallbackQuestion, files.length > 0 ? attachment : null);
    }
  }

  // 줄바꿈과 입력기 조합을 구분해 Enter를 처리합니다.
  function handleKeyDown(event) {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      send(event);
    }
  }

  return (
    <form
      className={`composer${dragging ? ' dragging' : ''}`}
      onSubmit={send}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      <input hidden ref={picker} type="file" accept={ACCEPT_ATTR} multiple onChange={selectFiles} />
      {error && <div className="pdf-error" role="alert">{error}</div>}
      {files.length > 0 && (
        <div className="pdf-review">
          <div className="attachment-list">
            {files.map((file, idx) => (
              <div className="pdf-filename attachment-item" key={`${file.name}-${file.size}-${idx}`}>
                {previews[idx] ? (
                  <img className="attachment-thumb" src={previews[idx]} alt={file.name} />
                ) : isImageFile(file) ? (
                  <ImageIcon size={17} />
                ) : (
                  <FileText size={17} />
                )}
                <span title={file.name}>{file.name}</span>
                <button
                  type="button"
                  aria-label={`${file.name} 첨부 취소`}
                  disabled={busy}
                  onClick={() => removeFile(idx)}
                >
                  <X size={16} />
                </button>
              </div>
            ))}
          </div>
          <select
            aria-label="검토 방식"
            disabled={busy}
            value={attachment.compare ? 'compare' : 'review'}
            onChange={(e) => setAttachment({ ...attachment, compare: e.target.value === 'compare' })}
          >
            <option value="compare">학교 규정과 비교</option>
            <option value="review">첨부 문서 자체 검토</option>
          </select>
          <small>
            {isStreaming
              ? '첨부 문서를 읽고 있습니다…'
              : `이번 질문에만 사용 · PDF·HWP·HWPX·DOCX·이미지(OCR) 지원 (${files.length}/${MAX_FILES})`}
          </small>
        </div>
      )}
      <textarea
        readOnly={isStreaming}
        className="composer-textarea"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={handleKeyDown}
        onPaste={handlePaste}
        placeholder={
          files.length > 0
            ? '검토할 내용을 입력하거나 바로 전송하세요 (Ctrl+V로 이미지 추가 가능)'
            : '학교 규정에 대해 질문하거나 파일·캡쳐 이미지(Ctrl+V)를 첨부하세요'
        }
        aria-label="학교 규정 질문"
        enterKeyHint="send"
        rows={1}
        maxLength={3000}
      />
      <div className="composer-bottom">
        <button
          type="button"
          className="attach-pdf"
          disabled={busy || files.length >= MAX_FILES}
          title="PDF · HWP · HWPX · DOCX · 이미지 (최대 5개, 개당 10MB)"
          onClick={() => picker.current.click()}
        >
          <Paperclip size={16} /> 파일 첨부
        </button>
        <span className="composer-hint">
          <kbd>Ctrl</kbd>+<kbd>V</kbd> 캡쳐 첨부 · <kbd>Shift</kbd>+<kbd>Enter</kbd> 줄바꿈
        </span>
        {isStreaming ? (
          <button
            className="send-button stop-button"
            type="button"
            onClick={onStop}
            title="답변 생성 중단"
            aria-label="답변 생성 중단"
          >
            <Square size={15} fill="currentColor" />
          </button>
        ) : (
          <button
            className="send-button"
            type="submit"
            disabled={disabled || (!value.trim() && files.length === 0)}
            title="전송"
            aria-label="질문 전송"
          >
            <ArrowUp size={18} />
          </button>
        )}
      </div>
    </form>
  );
}
