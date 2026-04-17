# Claude Chat Search

Claude CLI(claude code)에서 나눈 모든 대화를 Elasticsearch에 인덱싱하고, 웹 UI로 검색/열람하는 도구.

## 기술 스택

- **Python 3.13** — 인덱서, 웹 서버 (venv 사용)
- **Elasticsearch 9.0** — 전문 검색 엔진 (Docker)
- **FastAPI + Jinja2** — 웹 검색 UI

## 구조

```
claude-chat-search/
├── docker-compose.yml    # Elasticsearch 컨테이너
├── requirements.txt
├── indexer.py            # JSONL 파싱 → ES 인덱싱
├── analyzer.py           # 대화 분석 (실수율, 코드응답 비율)
├── app.py                # FastAPI 웹 서버 (검색 + 대화 열람)
├── templates/            # 검색 페이지, 대화 상세 페이지
└── static/               # CSS
```

## 데이터 소스

`~/.claude/` 하위의 대화 데이터를 인덱싱한다.

| 소스 | 경로 | 설명 |
|---|---|---|
| 메인 대화 | `projects/{project}/{uuid}.jsonl` | user/assistant/system 메시지 |
| Subagent 대화 | `projects/{project}/{uuid}/subagents/*.jsonl` | Agent 하위 대화 |
| 프롬프트 히스토리 | `history.jsonl` | 전체 입력 프롬프트 기록 |

## 실행 방법

### 1. Elasticsearch 시작

```bash
docker compose up -d
```

헬스 체크:
```bash
curl http://localhost:9200/_cluster/health
```

### 2. Python 의존성 설치

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 3. 인덱싱

```bash
source venv/bin/activate

# 변경분만 인덱싱 (증분)
python3 indexer.py

# 전체 재인덱싱
python3 indexer.py --force
```

### 4. 웹 서버 실행

```bash
source venv/bin/activate
python3 app.py
```

http://localhost:8000 에서 검색 가능.

### 5. 수동 동기화

웹 UI의 **Sync** 버튼으로 수동 동기화 가능.

## 검색 기능

- 한국어/영어 전문 검색
- 특수문자 검색 (`??`, `@`, `#` 등)
- 프로젝트별 필터링
- 검색 결과에서 클릭하면 대화 전체 원본 열람
- 하이라이트 표시
