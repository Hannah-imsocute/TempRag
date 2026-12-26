import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  buildCitationMatcher,
  createCitationLinksPlugin,
  splitTextToCitationNodes,
} from './citations.js';

const SAMPLE_SOURCES = [
  {
    index: 1,
    document_id: 'bc6f7427-8f58-4193-9048-10e6bb35b02d',
    category: '산학처(부트캠프, 신산업앵커)',
    title: '[2026 부트캠프] 연성대학교 자체운영지침(2026.11.01).pdf',
    page: '38',
  },
  {
    index: 2,
    document_id: '3c061abd-a432-45f2-b210-f755c2c0733f',
    category: '기획처(대학규정, 혁신, AID)',
    title: '연성대학교 전문대학 혁신지원사업 자체운영지침.pdf',
    page: '24',
  },
  {
    index: 3,
    document_id: '55c8b1c0-6470-4a0d-ae66-fe5da1dff938',
    category: '기획처(대학규정, 혁신, AID)',
    title: '[2026 AID] AID(AI+Digital) 전환 중점 전문대학 지원사업 자체운영지침.pdf',
    page: '25',
  },
  {
    index: 4,
    document_id: '55c8b1c0-6470-4a0d-ae66-fe5da1dff938',
    category: '기획처(대학규정, 혁신, AID)',
    title: '[2026 AID] AID(AI+Digital) 전환 중점 전문대학 지원사업 자체운영지침.pdf',
    page: '11',
  },
  {
    index: 5,
    document_id: '3c1b32df-ca05-4776-b602-9b1711ff4d5a',
    category: '교무처',
    title: '3-4-27 캡스톤디자인운영규정(20240821 전문개정).pdf',
    page: '2',
  },
];

test('부서·문서명·쪽수 인용을 해당 페이지 PDF 링크로 변환한다', () => {
  const matcher = buildCitationMatcher(SAMPLE_SOURCES);
  const text =
    '"[산학처(부트캠프, 신산업앵커)] [2026 부트캠프] 연성대학교 자체운영지침 38쪽"에 따르면 인정됩니다.';
  const nodes = splitTextToCitationNodes(text, matcher);

  assert.equal(nodes.length, 3);
  assert.equal(nodes[0].value, '"');
  assert.equal(nodes[1].type, 'link');
  assert.equal(
    nodes[1].url,
    '/api/pdfs/bc6f7427-8f58-4193-9048-10e6bb35b02d/file#page=38',
  );
  assert.equal(
    nodes[1].children[0].value,
    '[산학처(부트캠프, 신산업앵커)] [2026 부트캠프] 연성대학교 자체운영지침 38쪽',
  );
  assert.equal(nodes[2].value, '"에 따르면 인정됩니다.');
});

test('같은 PDF의 서로 다른 페이지 인용을 각각의 #page 앵커로 연결한다', () => {
  const matcher = buildCitationMatcher(SAMPLE_SOURCES);
  const text =
    '지원 항목([2026 AID] AID(AI+Digital) 전환 중점 전문대학 지원사업 자체운영지침 25쪽)과 제한 사항([2026 AID] AID(AI+Digital) 전환 중점 전문대학 지원사업 자체운영지침 11쪽)을 확인하세요.';
  const nodes = splitTextToCitationNodes(text, matcher);
  const links = nodes.filter((node) => node.type === 'link');

  assert.equal(links.length, 2);
  assert.equal(
    links[0].url,
    '/api/pdfs/55c8b1c0-6470-4a0d-ae66-fe5da1dff938/file#page=25',
  );
  assert.equal(
    links[1].url,
    '/api/pdfs/55c8b1c0-6470-4a0d-ae66-fe5da1dff938/file#page=11',
  );
});

test('규정 번호가 생략된 짧은 규정명도 단일 페이지로 연결한다', () => {
  const matcher = buildCitationMatcher(SAMPLE_SOURCES);
  const nodes = splitTextToCitationNodes('캡스톤디자인운영규정에 따라 운영됩니다.', matcher);
  const links = nodes.filter((node) => node.type === 'link');

  assert.equal(links.length, 1);
  assert.equal(
    links[0].url,
    '/api/pdfs/3c1b32df-ca05-4776-b602-9b1711ff4d5a/file#page=2',
  );
});

test('remark 플러그인이 기존 링크와 코드 블록은 건드리지 않는다', () => {
  const plugin = createCitationLinksPlugin(SAMPLE_SOURCES);
  assert.ok(plugin);

  const tree = {
    type: 'root',
    children: [
      {
        type: 'paragraph',
        children: [
          { type: 'text', value: '연성대학교 전문대학 혁신지원사업 자체운영지침 24쪽 참고' },
        ],
      },
      {
        type: 'code',
        value: '연성대학교 전문대학 혁신지원사업 자체운영지침 24쪽',
      },
      {
        type: 'link',
        url: 'https://example.com',
        children: [{ type: 'text', value: '연성대학교 전문대학 혁신지원사업 자체운영지침 24쪽' }],
      },
    ],
  };

  plugin()(tree);

  assert.equal(tree.children[0].children[0].type, 'link');
  assert.equal(
    tree.children[0].children[0].url,
    '/api/pdfs/3c061abd-a432-45f2-b210-f755c2c0733f/file#page=24',
  );
  assert.equal(tree.children[1].type, 'code');
  assert.equal(tree.children[2].url, 'https://example.com');
  assert.equal(tree.children[2].children[0].type, 'text');
});

test('ReactMarkdown 실제 렌더링에서 대괄호가 포함된 본문 출처도 클릭 링크로 출력된다', () => {
  const plugin = createCitationLinksPlugin(SAMPLE_SOURCES);
  const md = [
    '- S/W: "[산학처(부트캠프, 신산업앵커)] [2026 부트캠프] 연성대학교 자체운영지침 38쪽"에 따르면 인정됩니다.',
    '- **캡스톤**: "[기획처(대학규정, 혁신, AID)] 연성대학교 전문대학 혁신지원사업 자체운영지침 24쪽" 참고.',
    '- 제한: "[기획처(대학규정, 혁신, AID)] [2026 AID] AID(AI+Digital) 전환 중점 전문대학 지원사업 자체운영지침 11쪽" 적용.',
  ].join('\n');

  const html = renderToStaticMarkup(
    React.createElement(ReactMarkdown, { remarkPlugins: [remarkGfm, plugin] }, md),
  );

  assert.match(html, /href="\/api\/pdfs\/bc6f7427-8f58-4193-9048-10e6bb35b02d\/file#page=38"/);
  assert.match(html, /href="\/api\/pdfs\/3c061abd-a432-45f2-b210-f755c2c0733f\/file#page=24"/);
  assert.match(html, /href="\/api\/pdfs\/55c8b1c0-6470-4a0d-ae66-fe5da1dff938\/file#page=11"/);
  assert.match(html, /class="inline-citation-link"/);
  assert.match(html, /target="_blank"/);
});

test('본문에 [N] 11쪽 형태의 내부 번호 인용이 남아 있어도 문서명·페이지 PDF 링크로 변환한다', () => {
  const matcher = buildCitationMatcher(SAMPLE_SOURCES);
  const nodes = splitTextToCitationNodes('실습 재료비 기준입니다 ([4] 11쪽).', matcher);
  const links = nodes.filter((node) => node.type === 'link');

  assert.equal(links.length, 1);
  assert.equal(
    links[0].url,
    '/api/pdfs/55c8b1c0-6470-4a0d-ae66-fe5da1dff938/file#page=11',
  );
  assert.equal(
    links[0].children[0].value,
    '[2026 AID] AID(AI+Digital) 전환 중점 전문대학 지원사업 자체운영지침 11쪽',
  );
});

test('[N] 뒤에 같은 문서명 인용이 바로 이어지면 중복 링크를 만들지 않는다', () => {
  const matcher = buildCitationMatcher(SAMPLE_SOURCES);
  const nodes = splitTextToCitationNodes(
    '기준은 [2] (연성대학교 전문대학 혁신지원사업 자체운영지침 24쪽)에 있습니다.',
    matcher,
  );
  const links = nodes.filter((node) => node.type === 'link');

  assert.equal(links.length, 1);
  assert.equal(
    links[0].url,
    '/api/pdfs/3c061abd-a432-45f2-b210-f755c2c0733f/file#page=24',
  );
});

test('앞의 [2026 AID] 대괄호 접두어가 생략된 문서명도 PDF 링크로 연결한다', () => {
  const matcher = buildCitationMatcher(SAMPLE_SOURCES);
  const nodes = splitTextToCitationNodes(
    'AID(AI+Digital) 전환 중점 전문대학 지원사업 자체운영지침 25쪽 참고',
    matcher,
  );
  const links = nodes.filter((node) => node.type === 'link');

  assert.equal(links.length, 1);
  assert.equal(
    links[0].url,
    '/api/pdfs/55c8b1c0-6470-4a0d-ae66-fe5da1dff938/file#page=25',
  );
});

test('NFD 파일명(macOS 업로드)·공백 차이·인라인 코드 백틱으로 감싼 출처도 PDF 링크로 변환한다', () => {
  const nfdSources = [
    {
      index: 1,
      document_id: '281afe8e-a5b7-480e-823c-b92fae2172e4',
      category: '기획처(대학규정, 혁신, AID)'.normalize('NFD'),
      title: '2-1-1 학칙 개정 전문(19770301제정,20260825개정).pdf'.normalize('NFD'),
      page: '1',
    },
  ];
  const matcher = buildCitationMatcher(nfdSources);
  const nodes = splitTextToCitationNodes(
    '"본 대학은 경기도 안양시 만안구 양화로 37번길 34에 둔다." [2-1-1  학칙 개정 전문 (19770301제정, 20260825개정) 1쪽]',
    matcher,
  );
  const links = nodes.filter((node) => node.type === 'link');
  assert.equal(links.length, 1);
  assert.equal(
    links[0].url,
    '/api/pdfs/281afe8e-a5b7-480e-823c-b92fae2172e4/file#page=1',
  );

  const plugin = createCitationLinksPlugin(nfdSources);
  const tree = {
    type: 'root',
    children: [
      {
        type: 'paragraph',
        children: [
          {
            type: 'inlineCode',
            value: '[2-1-1 학칙 개정 전문(19770301제정,20260825개정) 1쪽]',
          },
          {
            type: 'inlineCode',
            value: 'npm run build',
          },
        ],
      },
    ],
  };
  plugin()(tree);
  const children = tree.children[0].children;
  assert.equal(children.filter((node) => node.type === 'link').length, 1);
  assert.equal(children.at(-1).type, 'inlineCode');
  assert.equal(children.at(-1).value, 'npm run build');
});

test('고정 출처 토큰([[1]], [[1]][[3]], [[1, 3]])을 문서명·페이지 PDF 링크로 변환한다', () => {
  const matcher = buildCitationMatcher(SAMPLE_SOURCES);

  const single = splitTextToCitationNodes('인정됩니다 [[1]].', matcher);
  assert.equal(single.filter((node) => node.type === 'link').length, 1);
  assert.equal(
    single.find((node) => node.type === 'link').url,
    '/api/pdfs/bc6f7427-8f58-4193-9048-10e6bb35b02d/file#page=38',
  );
  assert.equal(
    single.find((node) => node.type === 'link').children[0].value,
    '[2026 부트캠프] 연성대학교 자체운영지침 38쪽',
  );

  const adjacent = splitTextToCitationNodes('근거는 [[1]][[3]]입니다.', matcher);
  const adjacentLinks = adjacent.filter((node) => node.type === 'link');
  assert.equal(adjacentLinks.length, 2);
  assert.equal(adjacent[2].type, 'text');
  assert.equal(adjacent[2].value, ', ');

  const grouped = splitTextToCitationNodes('참고 [[2, 4]]', matcher);
  const groupedLinks = grouped.filter((node) => node.type === 'link');
  assert.equal(groupedLinks.length, 2);
  assert.equal(
    groupedLinks[0].url,
    '/api/pdfs/3c061abd-a432-45f2-b210-f755c2c0733f/file#page=24',
  );
  assert.equal(
    groupedLinks[1].url,
    '/api/pdfs/55c8b1c0-6470-4a0d-ae66-fe5da1dff938/file#page=11',
  );
});

test('document_id가 없는 legacy 출처의 [[N]] 토큰도 문서명·쪽수 텍스트로 읽기 좋게 치환한다', () => {
  const legacySources = [
    {
      index: 1,
      title: '2-1-2 학칙시행세칙(20260304 개정).pdf',
      page: '5',
    },
  ];
  const matcher = buildCitationMatcher(legacySources);
  const nodes = splitTextToCitationNodes('졸업 기준입니다 [[1]].', matcher);
  assert.equal(
    nodes.map((node) => node.value).join(''),
    '졸업 기준입니다 2-1-2 학칙시행세칙 5쪽.',
  );
});

test('[[1]] 뒤에 같은 문서명 링크가 바로 이어지면 중복 [[1]] 토큰을 제거하고 4글자 규정명도 링크한다', () => {
  const sources = [
    {
      index: 1,
      document_id: '112ada14-23f6-409b-aebe-c656a55553ca',
      title: '3-1-7 문서관리규정(20200201 개정).pdf',
      page: '3',
    },
    {
      index: 2,
      document_id: '5f41e285-45dd-4c70-b630-fe5e9a41a20d',
      title: '3-2-1 직제규정(20260825 개정).pdf',
      page: '1',
    },
  ];
  const matcher = buildCitationMatcher(sources);

  const dedup = splitTextToCitationNodes('[[1]] 문서관리규정 (3-1-7)', matcher);
  assert.equal(dedup.filter((node) => node.type === 'link').length, 1);
  assert.equal(
    dedup.map((node) => (node.type === 'link' ? node.children[0].value : node.value)).join(''),
    '문서관리규정 (3-1-7)',
  );

  const fourChar = splitTextToCitationNodes('결재 권한은 직제규정에 따릅니다.', matcher);
  const links = fourChar.filter((node) => node.type === 'link');
  assert.equal(links.length, 1);
  assert.equal(links[0].url, '/api/pdfs/5f41e285-45dd-4c70-b630-fe5e9a41a20d/file#page=1');
});
