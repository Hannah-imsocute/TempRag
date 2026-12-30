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
docker exec ollama ollama pull snowflake-arctic-embed2
docker exec ollama ollama pull exaone3.5:7.8b
```

### 2. 환경 변수 설정

`rag-project/.env`를 만들고 환경에 맞는 값을 지정합니다.

| 변수 | 설정 |
| --- | --- |
| `POSTGRES_PASSWORD` | 기존 PostgreSQL `admin` 계정의 비밀번호. 필수. |
| `ADMIN_PASSWORD` | 웹 관리자 계정을 처음 만들 때 쓰는 별도의 8자 이상 비밀번호. |
| `ADMIN_USERNAME` | 웹 관리자 아이디. 기본값 `admin`. |
| `COOKIE_SECURE` | 공개 HTTPS 환경에서 `true`. 기본값 `false`. |
| `EMBEDDING_MODEL` | PDF와 질문의 임베딩에 사용하는 모델. 기본값 `snowflake-arctic-embed2`. |
| `LLM_MODEL` | 답변 생성 모델. 기본값 `exaone3.5:7.8b`. |
| `WEAVIATE_COLLECTION` | 검색에 사용할 컬렉션. 기본값 `SnowflakeArcticEmbed2`. |

웹 관리자 계정이 생성되면 환경에서 `ADMIN_PASSWORD`를 제거할 수 있습니다. 기존 웹 관리자 비밀번호는 앱을 재시작해도 유지됩니다. 검색에는 같은 임베딩 모델로 색인한 컬렉션을 사용합니다.

기존 모델로 색인한 PDF를 새 모델에서도 검색하려면 새 컬렉션에 다시 색인해야 합니다. 같은 이름으로 다시 업로드할 때는 PDF 원본을 먼저 백업하고 **자료 관리**에서 기존 등록을 삭제한 뒤 다시 업로드합니다. 기존 `.env`에 임베딩 모델이나 컬렉션을 명시했다면 새 설정에 맞춰 두 값을 함께 갱신합니다.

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
- **이전 버전 자료**는 시작 시 `uploads/`에서 발견한 PDF를 자료 목록에 등록합니다. 삭제할 때는 기존 벡터의 `pdfFileName`과 정확히 일치하는 항목도 제거합니다. 이전에 파일만 저장한 문서는 삭제한 뒤 다시 업로드하면 색인할 수 있습니다.

## 프런트엔드 확인

```bash
cd rag-project/frontend
npm install --no-package-lock
node --test src/api/sse.test.js
npm run build
```

`npm run dev`로 Vite 개발 서버를 실행할 수 있습니다. 개발 서버는 `/api` 요청을 `http://127.0.0.1:8000`으로 전달합니다.

## 채팅 PDF 검토

로그인 후 **PDF 첨부**에서 텍스트 PDF 한 개를 선택합니다. 질문을 생략하고 전송하면 선택한 방식으로 검토합니다.

- **학교 규정과 비교**가 기본입니다. 질문과 첨부 본문을 사용해 기존 검색 자료에서 근거를 찾고 조항별 차이와 수정안을 요청합니다. 검색 결과가 없으면 안내 후 첨부만 검토합니다.
- **PDF 자체 검토**는 학교 규정을 검색하지 않습니다. 모호한 표현이나 누락된 조건 등 검토할 부분을 질문에 적을 수 있습니다.

한 번에 최대 10MB, 100쪽, 추출 본문 5만 자까지 지원합니다. 긴 문서는 구간별로 답하며 서로 다른 구간의 관계를 놓칠 수 있습니다. 첨부 쪽수는 PDF의 실제 페이지 순서입니다. 이미지·스캔 부분은 OCR 처리 후 이용하세요.

첨부는 이번 요청에만 사용합니다. 공용 자료나 벡터 DB에 등록하지 않으며 다음 질문에서 원문을 다시 검토하려면 재첨부해야 합니다. 대화 기록에는 검토 방식, 파일명, 질문, 답변(인용된 내용 포함)과 학교 규정 출처가 남습니다.

### 표가 있는 규정 PDF

채팅 첨부와 자료 등록 모두 선으로 구분된 텍스트 표의 첫 행을 열 제목으로 읽습니다. 각 행에 열 제목을 반복해 저장하고 빈칸은 ‘미기재’로 표시합니다. 예를 들어 전체, 전공학점, 교양학점의 기준이 각 숫자에 붙습니다. 선이 없는 표, 복잡한 병합 셀, 여러 페이지에 걸쳐 제목이 생략된 표는 원문과 대조하세요. 이미지로 된 표에는 OCR이 필요합니다.

업데이트 시 `docker compose up -d --build`로 새 의존성을 설치합니다. 채팅 첨부는 즉시 적용됩니다. 기존 등록 자료는 이전 추출 결과가 남아 있으므로 표가 있는 문서의 **원본을 먼저 백업**하고 카테고리를 기록한 뒤 자료 관리에서 삭제 후 다시 등록하세요. 재등록하면 문서 ID가 바뀌어 이전 대화의 해당 출처 링크는 열리지 않을 수 있습니다.
