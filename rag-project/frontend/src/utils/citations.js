import { pdfUrl } from '../api/pdfs.js';

const SKIP_NODE_TYPES = new Set([
  'link',
  'linkReference',
  'definition',
  'code',
  'inlineCode',
  'html',
]);

const PAGE_SUFFIX =
  '(?:\\s*,?\\s*(?:페이지\\s*:?\\s*|제\\s*|p\\.\\s*)(\\d+)(?:\\s*[~\\-–]\\s*\\d+)?\\s*(?:쪽|페이지)?|\\s*,?\\s*(\\d+)(?:\\s*[~\\-–]\\s*\\d+)?\\s*(?:쪽|페이지))?';

function escapeRegex(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function normalizeKey(value) {
  return value.replace(/\s+/g, ' ').trim().toLowerCase();
}

function toFlexibleRegex(value) {
  return escapeRegex(value.replace(/\s+/g, ' ').trim()).replace(/\\ /g, '\\s+');
}

// 파일명에서 본문에 인용될 수 있는 대표 제목 변형 후보를 추출합니다.
function extractTitleCandidates(title) {
  const candidates = new Set();
  const base = title.replace(/\.pdf$/i, '').replace(/\s+/g, ' ').trim();
  if (!base) return [];
  candidates.add(base);

  const withoutSuffix = base
    .replace(/(?:\s*\([^)]*\)|\s*(?:전문개정|일부개정|개정))+$/g, '')
    .trim();
  if (withoutSuffix.length >= 4) {
    candidates.add(withoutSuffix);
  }

  for (const item of [...candidates]) {
    const withoutCode = item.replace(/^\d+(?:-\d+)+\s+/, '').trim();
    if (withoutCode !== item && withoutCode.length >= 5) {
      candidates.add(withoutCode);
    }
  }
  return [...candidates];
}

// 검색 출처 목록에서 본문 인용구 매칭용 정규식과 문서 맵을 생성합니다.
export function buildCitationMatcher(sources) {
  if (!Array.isArray(sources) || sources.length === 0) return null;

  const docsById = new Map();
  const categories = new Set();

  for (const source of sources) {
    if (!source?.document_id || !source?.title) continue;
    const id = String(source.document_id);
    let doc = docsById.get(id);
    if (!doc) {
      doc = { documentId: id, title: source.title, pages: new Set() };
      docsById.set(id, doc);
    }
    if (source.page) doc.pages.add(String(source.page));
    if (source.category) categories.add(String(source.category).trim());
  }

  if (docsById.size === 0) return null;

  // 여러 문서가 같은 짧은 후보를 공유하면 오매칭 방지를 위해 제외합니다.
  const candidateHits = new Map();
  for (const doc of docsById.values()) {
    for (const candidate of extractTitleCandidates(doc.title)) {
      const key = normalizeKey(candidate);
      let entry = candidateHits.get(key);
      if (!entry) {
        entry = { candidate, docIds: new Set() };
        candidateHits.set(key, entry);
      }
      entry.docIds.add(doc.documentId);
    }
  }

  const candidateToDoc = new Map();
  const uniqueCandidates = [];
  for (const [key, { candidate, docIds }] of candidateHits.entries()) {
    if (docIds.size !== 1) continue;
    const [docId] = docIds;
    candidateToDoc.set(key, docsById.get(docId));
    uniqueCandidates.push(candidate);
  }

  if (uniqueCandidates.length === 0) return null;

  uniqueCandidates.sort((a, b) => b.length - a.length);
  const categoryList = [...categories].filter(Boolean).sort((a, b) => b.length - a.length);
  const categoryPrefix = categoryList.length
    ? `(?:\\[(?:${categoryList.map(toFlexibleRegex).join('|')})\\]\\s*)?`
    : '';
  const titlePattern = uniqueCandidates.map(toFlexibleRegex).join('|');
  const regex = new RegExp(`${categoryPrefix}(${titlePattern})(?:\\.pdf)?${PAGE_SUFFIX}`, 'gi');

  return { regex, candidateToDoc };
}

// 일반 텍스트를 일반 텍스트 노드와 PDF 링크 노드의 배열로 분해합니다.
export function splitTextToCitationNodes(text, matcher) {
  if (!text || !matcher) return [{ type: 'text', value: text }];

  const { regex, candidateToDoc } = matcher;
  regex.lastIndex = 0;

  const nodes = [];
  let lastIndex = 0;
  let match;

  while ((match = regex.exec(text)) !== null) {
    const matchedText = match[0];
    const titlePart = match[1];
    const explicitPage = match[2] || match[3];
    const doc = candidateToDoc.get(normalizeKey(titlePart));
    if (!doc) continue;

    if (match.index > lastIndex) {
      nodes.push({ type: 'text', value: text.slice(lastIndex, match.index) });
    }

    const fallbackPage = doc.pages.size === 1 ? [...doc.pages][0] : undefined;
    const page = explicitPage || fallbackPage;
    const url = pdfUrl(doc.documentId, page);
    const tooltip = page
      ? `${doc.title} (${page}쪽) · PDF 새 탭에서 열기`
      : `${doc.title} · PDF 새 탭에서 열기`;

    nodes.push({
      type: 'link',
      url,
      title: tooltip,
      data: {
        hProperties: {
          className: ['inline-citation-link'],
          target: '_blank',
          rel: 'noopener noreferrer',
        },
      },
      children: [{ type: 'text', value: matchedText }],
    });

    lastIndex = match.index + matchedText.length;
  }

  if (nodes.length === 0) return [{ type: 'text', value: text }];
  if (lastIndex < text.length) {
    nodes.push({ type: 'text', value: text.slice(lastIndex) });
  }
  return nodes;
}

// ReactMarkdown에서 답변 본문 속 규정 출처를 클릭 가능한 PDF 링크로 변환하는 remark 플러그인입니다.
export function createCitationLinksPlugin(sources) {
  const matcher = buildCitationMatcher(sources);
  if (!matcher) return null;

  return function remarkCitationLinks() {
    return function transform(tree) {
      function visit(node) {
        if (!node || SKIP_NODE_TYPES.has(node.type) || !Array.isArray(node.children)) {
          return;
        }
        const nextChildren = [];
        for (const child of node.children) {
          if (child.type === 'text') {
            nextChildren.push(...splitTextToCitationNodes(child.value, matcher));
          } else {
            visit(child);
            nextChildren.push(child);
          }
        }
        node.children = nextChildren;
      }
      visit(tree);
    };
  };
}
