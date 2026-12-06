export function pdfUrl(documentId, page) {
  const pageNumber = String(page ?? '');
  const fragment = /^[1-9]\d*$/.test(pageNumber) ? `#page=${pageNumber}` : '';
  return `/api/pdfs/${encodeURIComponent(documentId)}/file${fragment}`;
}
