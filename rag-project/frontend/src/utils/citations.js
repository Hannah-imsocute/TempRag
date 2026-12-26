import { pdfUrl } from '../api/pdfs.js';

const SKIP_NODE_TYPES = new Set([
  'link',
  'linkReference',
  'definition',
  'code',
  'html',
]);

const PAGE_SUFFIX =
  '(?:\\s*,?\\s*(?:페이지\\s*:?\\s*|제\\s*|p\\.\\s*)(\\d+)(?:\\s*[~\\-–]\\s*\\d+)?\\s*(?:쪽|페이지)?|\\s*,?\\s*(\\d+)(?:\\s*[~\\-–]\\s*\\d+)?\\s*(?:쪽|페이지))?';

function toNfc(value) {
  return String(value).normalize('NFC');
}

function escapeRegex(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function normalizeSpacing(value) {
  return toNfc(value)
    .replace(/\s+/g, ' ')
    .replace(/\s*([(,])/g, '$1')
    .replace(/([(,])\s*/g, '$1')
    .replace(/\s+\)/g, ')')
    .trim();
}

function normalizeKey(value) {
  return normalizeSpacing(value).toLowerCase();
}

function toFlexibleRegex(value) {
  return escapeRegex(normalizeSpacing(value))
    .replace(/ /g, '\\s+')
    .replace(/\\\(/g, '\\s*\\(\\s*')
    .replace(/\\\)/g, '\\s*\\)')
    .replace(/,/g, '\\s*,\\s*');
}

const INDEX_CITATION_REGEX = new RegExp(
  `(?:\\[\\[(\\d{1,2}(?:\\s*,\\s*\\d{1,2})*)\\]\\]|\\[(\\d{1,2}(?:\\s*,\\s*\\d{1,2})*)\\])${PAGE_SUFFIX}`,
  'gi',
);

function formatDisplayTitle(title) {
  return toNfc(title)
    .replace(/\.pdf$/i, '')
    .replace(/(?:\s*\([^)]*\)|\s*(?:전문개정|일부개정|개정))+$/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

// 파일명에서 본문에 인용될 수 있는 대표 제목 변형 후보를 추출합니다.
function extractTitleCandidates(title) {
  const candidates = new Set();
  const base = toNfc(title).replace(/\.pdf$/i, '').replace(/\s+/g, ' ').trim();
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
    if (withoutCode !== item && withoutCode.length >= 4) {
      candidates.add(withoutCode);
    }
    const withoutBracketPrefix = item.replace(/^\[[^\]]+\]\s+/, '').trim();
    if (withoutBracketPrefix !== item && withoutBracketPrefix.length >= 6) {
      candidates.add(withoutBracketPrefix);
    }
  }
  return [...candidates];
}

// 검색 출처 목록에서 본문 인용구 매칭용 정규식과 문서 맵을 생성합니다.
export function buildCitationMatcher(sources) {
  if (!Array.isArray(sources) || sources.length === 0) return null;

  const docsById = new Map();
  const indexToSource = new Map();
  const categories = new Set();

  for (const source of sources) {
    if (!source?.title) continue;
    const title = toNfc(source.title);
    const id = source.document_id ? String(source.document_id) : null;
    if (id) {
      let doc = docsById.get(id);
      if (!doc) {
        doc = { documentId: id, title, pages: new Set() };
        docsById.set(id, doc);
      }
      if (source.page) doc.pages.add(String(source.page));
      if (source.category) categories.add(toNfc(source.category).trim());
    }
    const numericIndex = Number(source.index);
    if (Number.isInteger(numericIndex) && numericIndex > 0) {
      indexToSource.set(numericIndex, {
        documentId: id,
        title,
        displayTitle: formatDisplayTitle(title) || title.replace(/\.pdf$/i, ''),
        page: source.page ? String(source.page) : undefined,
      });
    }
  }

  if (docsById.size === 0 && indexToSource.size === 0) return null;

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

  if (uniqueCandidates.length === 0 && indexToSource.size === 0) return null;

  let regex = null;
  if (uniqueCandidates.length > 0) {
    uniqueCandidates.sort((a, b) => b.length - a.length);
    const categoryList = [...categories].filter(Boolean).sort((a, b) => b.length - a.length);
    const categoryPrefix = categoryList.length
      ? `(?:\\[(?:${categoryList.map(toFlexibleRegex).join('|')})\\]\\s*)?`
      : '';
    const titlePattern = uniqueCandidates.map(toFlexibleRegex).join('|');
    regex = new RegExp(`${categoryPrefix}(${titlePattern})(?:\\.pdf)?${PAGE_SUFFIX}`, 'gi');
  }

  return { regex, candidateToDoc, indexToSource };
}

function makeCitationLinkNode(url, tooltip, label, documentId) {
  return {
    type: 'link',
    url,
    title: tooltip,
    data: {
      documentId,
      hProperties: {
        className: ['inline-citation-link'],
        target: '_blank',
        rel: 'noopener noreferrer',
      },
    },
    children: [{ type: 'text', value: label }],
  };
}

// 본문의 [[N]], [[1, 3]], [N] 11쪽 형태의 고정·번호 출처 토큰을 문서명·페이지 PDF 링크로 변환합니다.
function replaceIndexCitations(nodes, indexToSource) {
  if (!indexToSource || indexToSource.size === 0) return nodes;

  const result = [];
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i];
    if (node.type !== 'text' || !node.value) {
      result.push(node);
      continue;
    }

    const nextNode = nodes[i + 1];
    const nextDocId = nextNode?.type === 'link' ? nextNode.data?.documentId : undefined;
    const text = node.value;
    INDEX_CITATION_REGEX.lastIndex = 0;

    let lastIndex = 0;
    let matchedAny = false;
    let match;

    while ((match = INDEX_CITATION_REGEX.exec(text)) !== null) {
      const matchedText = match[0];
      const doubleInner = match[1];
      const singleInner = match[2];
      const isDoubleBracket = Boolean(doubleInner);
      const explicitPage = match[3] || match[4];

      const indices = (doubleInner || singleInner)
        .split(',')
        .map((part) => Number(part.trim()));
      const resolved = indices.map((idx) => indexToSource.get(idx));
      if (resolved.some((source) => !source)) continue;

      // 단일 대괄호 [N]은 실제 PDF 링크가 하나라도 있을 때만 치환해 일반 번호 오탐을 피합니다.
      if (!isDoubleBracket && !resolved.some((source) => source.documentId)) {
        continue;
      }

      const after = text.slice(match.index + matchedText.length);
      // 바로 뒤에 같은 문서 링크가 이어지는 경우([[1]] 문서관리규정, [9] (학칙 13쪽)) 중복 치환을 피합니다.
      if (
        resolved.length === 1 &&
        nextDocId &&
        resolved[0].documentId &&
        nextDocId === resolved[0].documentId &&
        /^\s*\(?$/.test(after)
      ) {
        // 고정 토큰 [[N]]이 바로 뒤 같은 문서 링크와 중복되면 원문 [[N]]과 공백을 깔끔하게 제거합니다.
        if (isDoubleBracket) {
          if (match.index > lastIndex) {
            result.push({ type: 'text', value: text.slice(lastIndex, match.index) });
          }
          const trailingSpaces = after.match(/^\s+/)?.[0].length || 0;
          lastIndex = match.index + matchedText.length + trailingSpaces;
          matchedAny = true;
        }
        continue;
      }

      if (match.index > lastIndex) {
        result.push({ type: 'text', value: text.slice(lastIndex, match.index) });
      } else if (matchedAny && result.length > 0 && result[result.length - 1].type === 'link') {
        // [[1]][[3]]처럼 공백 없이 붙은 인접 토큰 사이에 구분자를 넣어 가독성을 유지합니다.
        result.push({ type: 'text', value: ', ' });
      }

      resolved.forEach((source, idx) => {
        if (idx > 0) {
          result.push({ type: 'text', value: ', ' });
        }
        const page = resolved.length === 1 ? explicitPage || source.page : source.page;
        const label = page ? `${source.displayTitle} ${page}쪽` : source.displayTitle;
        if (source.documentId) {
          const url = pdfUrl(source.documentId, page);
          const tooltip = page
            ? `${source.title} (${page}쪽) · PDF 새 탭에서 열기`
            : `${source.title} · PDF 새 탭에서 열기`;
          result.push(makeCitationLinkNode(url, tooltip, label, source.documentId));
        } else {
          result.push({ type: 'text', value: label });
        }
      });

      lastIndex = match.index + matchedText.length;
      matchedAny = true;
    }

    if (!matchedAny) {
      result.push(node);
    } else if (lastIndex < text.length) {
      result.push({ type: 'text', value: text.slice(lastIndex) });
    }
  }
  return result;
}

// 일반 텍스트를 일반 텍스트 노드와 PDF 링크 노드의 배열로 분해합니다.
export function splitTextToCitationNodes(rawText, matcher) {
  if (!rawText || !matcher) return [{ type: 'text', value: rawText }];

  const text = toNfc(rawText);
  const { regex, candidateToDoc, indexToSource } = matcher;
  const nodes = [];
  if (regex) {
    regex.lastIndex = 0;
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

      nodes.push(makeCitationLinkNode(url, tooltip, matchedText, doc.documentId));
      lastIndex = match.index + matchedText.length;
    }

    if (nodes.length === 0) {
      nodes.push({ type: 'text', value: text });
    } else if (lastIndex < text.length) {
      nodes.push({ type: 'text', value: text.slice(lastIndex) });
    }
  } else {
    nodes.push({ type: 'text', value: text });
  }

  return replaceIndexCitations(nodes, indexToSource);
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
          } else if (child.type === 'inlineCode') {
            const converted = splitTextToCitationNodes(child.value, matcher);
            const changed =
              converted.length !== 1 ||
              converted[0].type !== 'text' ||
              converted[0].value !== toNfc(child.value);
            if (changed) {
              nextChildren.push(...converted);
            } else {
              nextChildren.push(child);
            }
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
