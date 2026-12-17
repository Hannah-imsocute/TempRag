import { ArrowUp, Square, Paperclip, X, FileText } from 'lucide-react';

import { useRef, useState } from 'react';

export default function Composer({ attachment, setAttachment, value, onChange, onSubmit, isStreaming, disabled, onStop }) {
  const picker = useRef(null);
  const [error, setError] = useState('');
  const busy = disabled || isStreaming;
  function selectPdf(event) {
    const file = event.target.files[0];
    event.target.value = '';
    if (!file) return;
    if (!/\.pdf$/i.test(file.name) || !file.size || file.size > 10 * 1024 * 1024) {
      setError('10MB 이하의 PDF 파일을 선택해 주세요.');
      return;
    }
    setError('');
    setAttachment({ file, compare: true });
  }

  // 질문 없이 첨부만 전송하면 선택한 검토 방식을 사용합니다.
  function send(event) {
    event.preventDefault();
    if (!busy && (value.trim() || attachment)) {
      onSubmit(value.trim() || (attachment.compare ? '첨부 PDF를 학교 규정과 비교해 줘.' : '첨부 PDF를 검토해 줘.'), attachment);
    }
  }

  // 줄바꿈과 입력기 조합을 구분해 Enter를 처리합니다.
  function handleKeyDown(event) {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      send(event);
    }
  }

  return (
    <form className="composer" onSubmit={send}>
      <input hidden ref={picker} type="file" accept=".pdf,application/pdf" onChange={selectPdf} />
      {error && <div className="pdf-error" role="alert">{error}</div>}
      {attachment && (
        <div className="pdf-review">
          <div className="pdf-filename">
            <FileText size={17} />
            <span title={attachment.file.name}>{attachment.file.name}</span>
            <button type="button" aria-label="첨부 취소" disabled={busy}
              onClick={() => { setAttachment(null); setError(''); }}><X size={17} /></button>
          </div>
          <select aria-label="검토 방식" disabled={busy} value={attachment.compare ? 'compare' : 'review'}
            onChange={e => setAttachment({ ...attachment, compare: e.target.value === 'compare' })}>
            <option value="compare">학교 규정과 비교</option>
            <option value="review">PDF 자체 검토</option>
          </select>
          <small>{isStreaming ? 'PDF를 읽고 있습니다…' : '이번 질문에만 사용 · 텍스트만 검토'}</small>
        </div>
      )}
      <textarea
        readOnly={isStreaming}
        className="composer-textarea"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={handleKeyDown}
        placeholder={attachment ? '검토할 내용을 입력하거나 바로 전송하세요' : '학교 규정에 대해 질문을 입력하세요'}
        aria-label="학교 규정 질문"
        enterKeyHint="send"
        rows={1}
        maxLength={3000}
      />
      <div className="composer-bottom">
        <button type="button" className="attach-pdf" disabled={busy || !!attachment}
          title="텍스트 PDF 한 개 · 최대 10MB" onClick={() => picker.current.click()}>
          <Paperclip size={16} /> PDF 첨부
        </button>
        <span className="composer-hint"><kbd>Shift</kbd> + <kbd>Enter</kbd> 줄바꿈</span>
        {isStreaming ? (
          <button className="send-button stop-button" type="button" onClick={onStop} title="답변 생성 중단" aria-label="답변 생성 중단"><Square size={15} fill="currentColor" /></button>
        ) : (
          <button className="send-button" type="submit" disabled={disabled || (!value.trim() && !attachment)} title="전송" aria-label="질문 전송"><ArrowUp size={18} /></button>
        )}
      </div>
    </form>
  );
}
