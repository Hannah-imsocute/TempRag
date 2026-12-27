import { useEffect, useMemo, useRef } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { BookOpenText, FileText } from 'lucide-react';
import { pdfUrl } from '../api/pdfs';
import { createCitationLinksPlugin } from '../utils/citations';

const MARKDOWN_COMPONENTS = {
  // 첨부 문서에서 유도한 외부 이미지 요청으로 대화 내용이 전송되지 않게 합니다.
  img({ alt }) { return alt || null; },
  a({ href, children, ...props }) {
    const isPdfLink = typeof href === 'string' && href.startsWith('/api/pdfs/');
    if (!isPdfLink) {
      // 첨부 문서 간접 인젝션으로 삽입된 외부 피싱 링크가 클릭되지 않도록 일반 텍스트로 무력화합니다.
      return <span>{children}</span>;
    }
    return (
      <a
        {...props}
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        className="inline-citation-link"
      >
        {children}
      </a>
    );
  },
};

function AssistantMarkdown({ content, sources }) {
  const remarkPlugins = useMemo(() => {
    const citationPlugin = createCitationLinksPlugin(sources);
    return citationPlugin ? [remarkGfm, citationPlugin] : [remarkGfm];
  }, [sources]);

  return (
    <div className="markdown-content">
      <ReactMarkdown remarkPlugins={remarkPlugins} components={MARKDOWN_COMPONENTS}>
        {content}
      </ReactMarkdown>
    </div>
  );
}

function sourcesByFile(sources) {
  const files = new Map();
  for (const source of sources) {
    const key = source.document_id
      ? `document:${source.document_id}`
      : `legacy:${JSON.stringify([source.category ?? '', source.title])}`;
    const file = files.get(key);
    if (file) {
      file.indices.push(source.index);
    } else {
      files.set(key, { key, source, indices: [source.index] });
    }
  }
  return [...files.values()];
}

// 질문, 답변, 출처를 대화 순서대로 표시합니다.
export default function MessageList({ messages, status }) {
  const scrollerRef = useRef(null);

  useEffect(() => {
    const scroller = scrollerRef.current;
    if (scroller) scroller.scrollTop = scroller.scrollHeight;
  }, [messages, status]);

  return (
    <div className="messages-scroller" ref={scrollerRef}>
      <div className="messages-inner" role="log" aria-live="polite" aria-relevant="additions text">
        {messages.map((message, index) => (
          <div key={message.id} className={`message-row ${message.role === 'user' ? 'message-user' : 'message-assistant'}`}>
            {message.role === 'assistant' && <div className="assistant-icon" aria-hidden="true"><BookOpenText size={17} /></div>}
            <div className="message-main">
              <div className={message.role === 'user' ? 'user-bubble' : 'assistant-answer'}>
                {message.role === 'user' ? (
                  <span>{message.content}</span>
                ) : message.content ? (
                  <AssistantMarkdown content={message.content} sources={message.sources} />
                ) : message.interrupted ? null : (
                  <span className="typing-indicator" aria-label="답변 생성 중" />
                )}
                {message.interrupted && <p className="muted">답변 생성이 중단되었습니다.</p>}
              </div>
              {message.role === 'assistant' && message.sources?.length > 0 && (
                <div className="sources-list">
                  <div className="sources-heading">참고한 학교 규정</div>
                  {sourcesByFile(message.sources).map(({ key, source, indices }) => {
                    const citation = `${source.title} · 출처 ${indices.map((index) => `[${index}]`).join(', ')}`;
                    return source.document_id ? (
                      <a className="source-chip pdf-link" href={pdfUrl(source.document_id)}
                        target="_blank" rel="noopener" title={`${citation} · PDF 새 탭에서 열기`} key={key}>
                        <FileText size={14} aria-hidden="true" />{source.title}
                      </a>
                    ) : (
                      <span className="source-chip" title={citation} key={key}>
                        <FileText size={14} aria-hidden="true" />{source.title}
                      </span>
                    );
                  })}
                </div>
              )}
              {message.role === 'assistant' && index === messages.length - 1 && status && (
                <div className="stream-status"><span className="status-dot" /> {status}</div>
              )}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
