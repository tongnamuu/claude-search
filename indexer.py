"""Claude CLI 대화 JSONL 파일을 Elasticsearch에 인덱싱하는 모듈."""

import json
import os
import re
import sys
import time
from pathlib import Path

from elasticsearch import Elasticsearch
from elasticsearch.helpers import bulk

import embedder

CLAUDE_DIR = Path.home() / ".claude" / "projects"
ES_INDEX = "claude-conversations-v2"
STATE_FILE = Path(__file__).parent / ".index-state.json"


def get_es_client() -> Elasticsearch:
    return Elasticsearch("http://localhost:9200")


def create_index(es: Elasticsearch):
    if es.indices.exists(index=ES_INDEX):
        return
    es.indices.create(
        index=ES_INDEX,
        settings={
            "number_of_shards": 1,
            "number_of_replicas": 0,
            "analysis": {
                "analyzer": {
                    "whitespace_preserve": {
                        "type": "whitespace",
                    }
                }
            },
        },
        mappings={
            "dynamic": "false",
            "properties": {
                "conversation_id": {"type": "keyword"},
                "project": {"type": "keyword"},
                "message_uuid": {"type": "keyword"},
                "parent_uuid": {"type": "keyword"},
                "role": {"type": "keyword"},
                "type": {"type": "keyword"},
                "content": {
                    "type": "text",
                    "fields": {
                        "exact": {
                            "type": "text",
                            "analyzer": "whitespace_preserve",
                        }
                    },
                },
                "timestamp": {"type": "date"},
                "session_id": {"type": "keyword"},
                "cwd": {"type": "keyword"},
                "git_branch": {"type": "keyword"},
                "cli_version": {"type": "keyword"},
                "slug": {"type": "keyword"},
                "is_subagent": {"type": "boolean"},
                "agent_type": {"type": "keyword"},
                "content_embedding": {
                    "type": "dense_vector",
                    "dims": 1024,
                    "index": True,
                    "similarity": "cosine",
                },
            },
        },
    )
    print(f"인덱스 '{ES_INDEX}' 생성 완료")


def extract_text_content(message: dict) -> str:
    """메시지의 content 배열에서 텍스트만 추출."""
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    parts.append(f"[tool: {block.get('name', '')}]")
                elif block.get("type") == "tool_result":
                    inner = block.get("content", "")
                    if isinstance(inner, str):
                        parts.append(inner)
                    elif isinstance(inner, list):
                        for ib in inner:
                            if isinstance(ib, dict) and ib.get("type") == "text":
                                parts.append(ib.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def parse_jsonl_file(
    filepath: Path,
    conversation_id: str = None,
    project_path: str = None,
    is_subagent: bool = False,
    agent_type: str = None,
) -> list[dict]:
    """JSONL 파일에서 user/assistant 메시지를 파싱."""
    if conversation_id is None:
        conversation_id = filepath.stem
    if project_path is None:
        project_path = filepath.parent.name

    docs = []
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue

            rec_type = record.get("type", "")
            if rec_type not in ("user", "assistant", "system"):
                continue

            message = record.get("message", {})
            if not isinstance(message, dict):
                continue

            text_content = extract_text_content(message)
            if not text_content.strip():
                continue

            doc = {
                "_index": ES_INDEX,
                "_id": record.get("uuid", ""),
                "conversation_id": conversation_id,
                "project": project_path,
                "message_uuid": record.get("uuid", ""),
                "parent_uuid": record.get("parentUuid"),
                "role": message.get("role", rec_type),
                "type": rec_type,
                "content": text_content,
                "timestamp": record.get("timestamp"),
                "session_id": record.get("sessionId"),
                "cwd": record.get("cwd"),
                "git_branch": record.get("gitBranch"),
                "cli_version": record.get("version"),
                "slug": record.get("slug"),
                "is_subagent": is_subagent,
                "agent_type": agent_type,
            }
            docs.append(doc)
    return docs


def load_state() -> dict:
    """인덱싱 상태 (파일별 mtime) 로드."""
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state))


def add_embeddings(docs: list[dict]):
    """assistant 메시지에 임베딩 벡터 추가."""
    assistant_docs = [d for d in docs if d.get("role") == "assistant"]
    if not assistant_docs:
        return
    texts = [d.get("content", "")[:400] for d in assistant_docs]
    vectors = embedder.embed_texts(texts)
    for doc, vec in zip(assistant_docs, vectors):
        doc["content_embedding"] = vec


def index_file(es: Elasticsearch, filepath: Path, **kwargs) -> int:
    """단일 JSONL 파일 인덱싱. 반환값: 인덱싱된 문서 수."""
    docs = parse_jsonl_file(filepath, **kwargs)
    if not docs:
        return 0
    add_embeddings(docs)
    success, errors = bulk(es, docs, raise_on_error=False)
    if errors:
        print(f"  경고: {len(errors)}건 오류 발생")
    return success


def index_all(force: bool = False):
    """모든 대화 파일을 스캔하고 변경분만 인덱싱."""
    es = get_es_client()
    if not es.ping():
        print("Elasticsearch에 연결할 수 없습니다. docker-compose up -d 를 실행하세요.")
        sys.exit(1)

    create_index(es)

    state = {} if force else load_state()
    total_indexed = 0
    files_processed = 0

    for project_dir in CLAUDE_DIR.iterdir():
        if not project_dir.is_dir():
            continue
        project_path = project_dir.name

        # 1) 메인 대화 파일
        for jsonl_file in project_dir.glob("*.jsonl"):
            file_key = str(jsonl_file)
            file_mtime = jsonl_file.stat().st_mtime

            if not force and state.get(file_key) == file_mtime:
                continue

            count = index_file(es, jsonl_file, project_path=project_path)
            state[file_key] = file_mtime
            total_indexed += count
            files_processed += 1

            if count > 0:
                print(f"  {jsonl_file.name}: {count}건 인덱싱")

        # 2) subagent 대화 파일
        for conv_dir in project_dir.iterdir():
            if not conv_dir.is_dir():
                continue
            subagents_dir = conv_dir / "subagents"
            if not subagents_dir.exists():
                continue

            conversation_id = conv_dir.name  # 부모 대화 UUID

            for agent_jsonl in subagents_dir.glob("*.jsonl"):
                file_key = str(agent_jsonl)
                file_mtime = agent_jsonl.stat().st_mtime

                if not force and state.get(file_key) == file_mtime:
                    continue

                # 메타 파일에서 agent 타입 읽기
                agent_type = None
                meta_file = agent_jsonl.with_suffix(".meta.json")
                if meta_file.exists():
                    try:
                        meta = json.loads(meta_file.read_text())
                        agent_type = meta.get("agentType")
                    except Exception:
                        pass

                count = index_file(
                    es,
                    agent_jsonl,
                    conversation_id=conversation_id,
                    project_path=project_path,
                    is_subagent=True,
                    agent_type=agent_type,
                )
                state[file_key] = file_mtime
                total_indexed += count
                files_processed += 1

                if count > 0:
                    print(f"  [subagent] {agent_jsonl.name}: {count}건 인덱싱")

    # 3) history.jsonl (글로벌 프롬프트 히스토리)
    history_file = Path.home() / ".claude" / "history.jsonl"
    if history_file.exists():
        file_key = str(history_file)
        file_mtime = history_file.stat().st_mtime

        if force or state.get(file_key) != file_mtime:
            docs = parse_history_file(history_file)
            if docs:
                success, errors = bulk(es, docs, raise_on_error=False)
                total_indexed += success
                files_processed += 1
                print(f"  history.jsonl: {success}건 인덱싱")
                if errors:
                    print(f"  경고: {len(errors)}건 오류 발생")
            state[file_key] = file_mtime

    save_state(state)
    print(f"\n완료: {files_processed}개 파일에서 {total_indexed}건 인덱싱")


def parse_history_file(filepath: Path) -> list[dict]:
    """history.jsonl 파싱 — 글로벌 프롬프트 기록."""
    docs = []
    with open(filepath, "r", encoding="utf-8") as f:
        for i, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue

            display = record.get("display", "").strip()
            if not display or display.startswith("/"):
                continue  # 슬래시 명령어 제외

            # 프로젝트 경로를 디렉토리명 형식으로 변환
            project_raw = record.get("project", "")
            project_path = project_raw.replace("/", "-") if project_raw else ""

            # timestamp: milliseconds → ISO format
            ts_ms = record.get("timestamp")
            timestamp = None
            if ts_ms:
                from datetime import datetime, timezone
                timestamp = datetime.fromtimestamp(
                    ts_ms / 1000, tz=timezone.utc
                ).isoformat()

            session_id = record.get("sessionId", "")
            doc_id = f"history-{session_id}-{i}" if session_id else f"history-{i}"

            doc = {
                "_index": ES_INDEX,
                "_id": doc_id,
                "conversation_id": session_id,
                "project": project_path,
                "message_uuid": doc_id,
                "role": "user",
                "type": "history",
                "content": display,
                "timestamp": timestamp,
                "session_id": session_id,
                "is_subagent": False,
            }
            docs.append(doc)
    return docs


if __name__ == "__main__":
    force = "--force" in sys.argv
    if force:
        print("전체 재인덱싱 모드")
    start = time.time()
    index_all(force=force)
    print(f"소요시간: {time.time() - start:.1f}초")
