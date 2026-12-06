export function pdfUrl(documentId) {
  return `/api/pdfs/${encodeURIComponent(documentId)}/file`;
}
