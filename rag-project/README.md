# 학교 규정 챗봇 실행 가이드

[서비스 흐름과 저장소 구조](../README.md)를 먼저 확인할 수 있습니다.

## 실행하기

### 1. 기존 서비스 확인

`rag-project/`에서 아래 명령을 실행합니다. Compose는 `rag-app`을 빌드하고 외부 Docker 네트워크 `db-connect`에 연결합니다.

| 컨테이너 | 연결 | 준비 사항 |
| --- | --- | --- |
| `postgre` | `postgre:5432` | PostgreSQL에 `rag` 데이터베이스와 `admin` 계정 준비 |
| `weaviate` | HTTP `weaviate:8080`, gRPC `weaviate:50051` | 두 포트로 앱 컨테이너에서 접속 가능해야 함 |
| `ollama` | `http://ollama:11434` | 임베딩과 답변 생성 모델 준비 |

```bash
cd rag-project
docker network inspect db-connect
docker exec ollama ollama list
docker exec ollama ollama pull qwen3-embedding:8b
docker exec ollama ollama pull gemma3:12b
```

### 2. 환경 변수 설정

`rag-project/.env`를 만들고 환경에 맞는 값을 지정합니다.

| 변수 | 설정 |
| --- | --- |
| `POSTGRES_PASSWORD` | 기존 PostgreSQL `admin` 계정의 비밀번호. 필수. |
| `ADMIN_PASSWORD` | 웹 관리자 계정을 처음 만들 때 쓰는 별도의 8자 이상 비밀번호. |
| `ADMIN_USERNAME` | 웹 관리자 아이디. 기본값 `admin`. |
| `COOKIE_SECURE` | 공개 HTTPS 환경에서 `true`. 기본값 `false`. |
| `EMBEDDING_MODEL` | PDF와 질문의 임베딩에 사용하는 모델. 기본값 `qwen3-embedding:8b`. |
| `LLM_MODEL` | 답변 생성·검색어 확장·이미지 OCR에 사용하는 모델. 기본값 `gemma3:12b`. |
| `WEAVIATE_COLLECTION` | 검색에 사용할 컬렉션. 기본값 `Qwen3Embedding8B`. |

웹 관리자 계정이 생성되면 환경에서 `ADMIN_PASSWORD`를 제거할 수 있습니다. 기존 웹 관리자 비밀번호는 앱을 재시작해도 유지됩니다. 검색에는 같은 임베딩 모델로 색인한 컬렉션을 사용합니다.

기존 모델로 색인한 PDF를 새 모델에서도 검색하려면 새 컬렉션에 다시 색인해야 합니다. 원본을 백업한 후 **자료 관리 → 전체 재색인**을 실행합니다. 기존 모델의 컬렉션은 유지되며 새 검색에서는 사용하지 않습니다. 기존 `.env`에 임베딩 모델이나 컬렉션을 명시했다면 새 설정에 맞춰 두 값을 함께 갱신합니다.

### 3. 앱 기동

```bash
docker compose up -d --build
curl --fail http://localhost:8000/api/health
```

브라우저에서 <http://localhost:8000>을 엽니다. 일반 사용자는 로그인 화면에서 회원가입할 수 있습니다. 관리자는 로그인 후 사이드바의 **자료 관리**에서 PDF를 여러 개 선택해 올리고 파일별 색인 결과를 확인할 수 있습니다.

## 저장과 삭제

- **PostgreSQL**은 시작 시 필요한 테이블(`users`, `login_sessions`, `conversations`, `messages`, `pdf_documents`)을 준비합니다. 로그인 쿠키에는 임의의 세션 토큰을 쓰고, DB에는 토큰 해시를 저장합니다. 대화 메시지에는 출처와 답변 중단 여부가 포함됩니다.
- **PDF 원본**은 `uploads/`에 저장합니다. 자료 관리에서 이름과 등록일 등을 확인하고, 목록을 검색하거나 정렬할 수 있습니다.
- **자료 삭제**는 원본과 해당 문서 ID의 Weaviate 벡터를 함께 제거합니다. 삭제가 중단되면 자료 관리에서 다시 시도할 수 있습니다.
- **이전 버전 자료**는 시작 시 `uploads/`에서 발견한 PDF를 자료 목록에 등록합니다. 삭제할 때는 기존 벡터의 `pdfFileName`과 정확히 일치하는 항목도 제거합니다. 파일만 저장한 문서는 재색인할 수 있습니다.

## 프런트엔드 확인

```bash
cd rag-project/frontend
npm install --no-package-lock
node --test src/api/sse.test.js
npm run build
```

`npm run dev`로 Vite 개발 서버를 실행할 수 있습니다. 개발 서버는 `/api` 요청을 `http://127.0.0.1:8000`으로 전달합니다.

## 채팅 문서 검토

한 번에 최대 5개, 개별 10MB, 합계 25MB까지 첨부합니다. PDF는 파일당 100쪽, 초기 추출 본문 5만 자가 한도입니다. 이미지와 스캔 OCR은 한 번에 최대 10쪽입니다.

- 기본값은 **첨부 문서 자체 검토**입니다. 학교 규정 비교를 선택하거나 “학교 규정과 비교해 줘”라고 요청하면 공용 규정에서 근거도 찾습니다.
- 원본 파일은 보관하지 않습니다. PostgreSQL의 chat_attachments, chat_attachment_pages, chat_attachment_chunks에 파일명, 페이지 본문, 긴 문서의 검색용 청크와 벡터를 저장합니다. 대화 소유자만 접근할 수 있습니다.
- 같은 대화에서 “3쪽 표를 확인해 줘”처럼 추가 질문을 할 수 있습니다. 긴 문서의 일반 질문은 코사인 유사도가 높은 최대 5쪽을 참조합니다. 문서 전체 검토와 요약은 모든 구간을 읽고 종합합니다. 임베딩을 만들지 못하면 전체 본문을 사용합니다.
- 새 첨부가 저장되면 이전 첨부 전체를 교체합니다. 문서 이름 옆 ×를 누르면 해당 문서의 본문과 벡터를 삭제합니다. 질문과 인용된 내용은 대화에 남습니다. 대화 삭제 시 첨부와 메시지도 삭제합니다.

## 표와 재색인

표의 헤더와 셀 값을 행별로 연결하고, 복합 표에는 Docling의 셀 구조를 사용합니다. 복합 표가 25쪽을 넘으면 10쪽씩 처리하며 FAST 결과가 부족하면 정밀 분석을 시도합니다. 이미지 표에는 비전 보조 옵션을 사용합니다. 관리자 화면은 단일 서버 프로세스의 백그라운드 작업을 조회하므로 서버를 재시작하면 진행 중 작업 상태가 사라집니다.

명시된 합계와 단위가 일치하는 항목, 집행액·예산액·집행률처럼 계산 관계가 명확한 표는 채팅 검토 시 Python으로 검산합니다. 병합 셀, 여러 페이지에 걸친 합계, 상하위 항목이 섞인 표와 OCR 결과는 원문을 대조하세요.

업데이트 후 `docker compose up -d --build`로 시작합니다. 모델 변경 시 `EMBEDDING_MODEL=qwen3-embedding:8b`, `WEAVIATE_COLLECTION=Qwen3Embedding8B`를 함께 적용하고 기존 규정 자료를 재색인하세요. 재색인은 문서 ID를 유지합니다. 이전 버전에서 대화에 올렸던 파일은 원문이 저장되지 않아 한 번 다시 첨부해야 합니다.
