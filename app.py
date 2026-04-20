"""FastAPI 웹 서버 - Claude CLI 대화 검색 및 열람."""

import json
import re
from pathlib import Path

from elasticsearch import Elasticsearch
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

app = FastAPI(title="Claude Chat Search")
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

ES_INDEX = "claude-conversations-v2"


def get_es() -> Elasticsearch:
    return Elasticsearch("http://localhost:9200")


@app.get("/", response_class=HTMLResponse)
async def search_page(request: Request):
    return templates.TemplateResponse(request, "index.html", context={"active": "search"})


@app.get("/api/search")
async def search_api(
    q: str = Query("", description="검색어"),
    project: str = Query("", description="프로젝트 필터"),
    role: str = Query("", description="role 필터: user, assistant"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
):
    es = get_es()
    must = []

    # 특수문자가 포함된 검색어는 content.exact (whitespace analyzer) 필드 사용
    has_special = bool(q and re.search(r'[^\w\s가-힣ㄱ-ㅎㅏ-ㅣ]', q))

    if q:
        # ES wildcard 특수문자(?, *) 이스케이프
        escaped = q.replace("\\", "\\\\").replace("?", "\\?").replace("*", "\\*")
        must.append({
            "bool": {
                "should": [
                    {"match": {"content": {"query": q, "operator": "and"}}},
                    {"match": {"content.exact": {"query": q, "operator": "and"}}},
                    {"wildcard": {"content.exact": {"value": f"*{escaped}*"}}},
                ],
                "minimum_should_match": 1,
            }
        })
        # 항상 content.exact도 하이라이트
        has_special = True
    if project:
        must.append({"term": {"project": project}})
    if role:
        must.append({"term": {"role": role}})

    if not must:
        must.append({"match_all": {}})

    highlight_fields = {"content": {"fragment_size": 200, "number_of_fragments": 2}}
    if has_special:
        highlight_fields["content.exact"] = {"fragment_size": 200, "number_of_fragments": 2}

    body = {
        "query": {"bool": {"must": must}},
        "sort": [{"timestamp": {"order": "desc"}}],
        "from": (page - 1) * size,
        "size": size,
        "highlight": {
            "fields": highlight_fields,
            "pre_tags": ["<mark>"],
            "post_tags": ["</mark>"],
        },
        "aggs": {
            "projects": {"terms": {"field": "project", "size": 50}},
            "conversations": {"terms": {"field": "conversation_id", "size": 50}},
        },
    }

    result = es.search(index=ES_INDEX, body=body)

    hits = []
    for hit in result["hits"]["hits"]:
        src = hit["_source"]
        hl = hit.get("highlight", {})
        highlight = hl.get("content", []) or hl.get("content.exact", [])
        hits.append({
            "message_uuid": src.get("message_uuid"),
            "conversation_id": src.get("conversation_id"),
            "project": src.get("project"),
            "role": src.get("role"),
            "content": highlight[0] if highlight else src.get("content", "")[:300],
            "timestamp": src.get("timestamp"),
            "cwd": src.get("cwd"),
        })

    projects = [
        {"name": b["key"], "count": b["doc_count"]}
        for b in result["aggregations"]["projects"]["buckets"]
    ]

    return {
        "total": result["hits"]["total"]["value"],
        "hits": hits,
        "projects": projects,
        "page": page,
        "size": size,
    }


@app.get("/conversation/{conversation_id}", response_class=HTMLResponse)
async def conversation_page(request: Request, conversation_id: str):
    es = get_es()

    result = es.search(
        index=ES_INDEX,
        body={
            "query": {"term": {"conversation_id": conversation_id}},
            "sort": [{"timestamp": {"order": "asc"}}],
            "size": 1000,
        },
    )

    messages = []
    project = ""
    for hit in result["hits"]["hits"]:
        src = hit["_source"]
        if not project:
            project = src.get("project", "")
        messages.append({
            "role": src.get("role", ""),
            "content": src.get("content", ""),
            "timestamp": src.get("timestamp", ""),
        })

    return templates.TemplateResponse(
        request,
        "conversation.html",
        context={
            "active": "search",
            "conversation_id": conversation_id,
            "project": project,
            "messages": messages,
            "messages_json": json.dumps(messages, ensure_ascii=False),
        },
    )


@app.get("/api/projects")
async def list_projects():
    es = get_es()
    result = es.search(
        index=ES_INDEX,
        body={
            "size": 0,
            "aggs": {
                "projects": {
                    "terms": {"field": "project", "size": 100},
                    "aggs": {
                        "latest": {"max": {"field": "timestamp"}},
                        "conversations": {
                            "cardinality": {"field": "conversation_id"}
                        },
                    },
                }
            },
        },
    )
    return [
        {
            "name": b["key"],
            "message_count": b["doc_count"],
            "conversation_count": b["conversations"]["value"],
            "latest": b["latest"]["value_as_string"],
        }
        for b in result["aggregations"]["projects"]["buckets"]
    ]


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    return templates.TemplateResponse(request, "admin.html", context={"active": "admin"})


@app.get("/analyzer", response_class=HTMLResponse)
async def analyzer_page(request: Request):
    return templates.TemplateResponse(request, "analyzer.html", context={"active": "analyzer"})


@app.post("/api/analyze")
async def run_analysis():
    from analyzer import analyze_all
    return analyze_all()


@app.post("/api/dismiss-mistake")
async def dismiss_mistake_api(uuid: str = Query(...)):
    from analyzer import dismiss_mistake
    dismiss_mistake(uuid)
    return {"status": "dismissed", "uuid": uuid}


@app.post("/api/restore-mistake")
async def restore_mistake_api(uuid: str = Query(...)):
    from analyzer import restore_mistake
    restore_mistake(uuid)
    return {"status": "restored", "uuid": uuid}


@app.get("/api/stats")
async def stats_api():
    import os
    import sys
    import resource

    es = get_es()

    # 인덱스 정보
    idx_stats = es.indices.stats(index=ES_INDEX)
    primaries = idx_stats["_all"]["primaries"]
    doc_count = primaries["docs"]["count"]
    store_bytes = primaries["store"]["size_in_bytes"]

    # ES 노드 정보 (JVM, CPU, process)
    nodes = es.nodes.stats(metric=["jvm", "os", "process", "fs"])
    node = list(nodes["nodes"].values())[0]
    jvm = node["jvm"]["mem"]
    es_process = node["process"]
    es_os = node["os"]
    # ES CPU (process-level)
    es_cpu_percent = es_os.get("cpu", {}).get("percent", 0)

    # App (Python) 리소스
    rusage = resource.getrusage(resource.RUSAGE_SELF)
    app_rss = rusage.ru_maxrss
    if sys.platform == "darwin":
        # macOS: ru_maxrss is bytes
        app_mem_mb = round(app_rss / 1024 / 1024, 1)
    else:
        # Linux: ru_maxrss is KB
        app_mem_mb = round(app_rss / 1024, 1)

    # App CPU: user + system time
    app_cpu_user = round(rusage.ru_utime, 2)
    app_cpu_sys = round(rusage.ru_stime, 2)

    # 프로젝트별 집계
    agg_result = es.search(
        index=ES_INDEX,
        body={
            "size": 0,
            "aggs": {
                "projects": {
                    "terms": {"field": "project", "size": 100},
                    "aggs": {
                        "conversations": {"cardinality": {"field": "conversation_id"}},
                        "latest": {"max": {"field": "timestamp"}},
                        "oldest": {"min": {"field": "timestamp"}},
                    },
                }
            },
        },
    )

    projects = []
    for b in agg_result["aggregations"]["projects"]["buckets"]:
        projects.append({
            "name": b["key"],
            "doc_count": b["doc_count"],
            "conversation_count": b["conversations"]["value"],
            "latest": b["latest"].get("value_as_string"),
            "oldest": b["oldest"].get("value_as_string"),
        })

    return {
        "index": {
            "doc_count": doc_count,
            "store_size_bytes": store_bytes,
            "store_size_mb": round(store_bytes / 1024 / 1024, 1),
        },
        "es": {
            "mem_used_mb": round(jvm["heap_used_in_bytes"] / 1024**2, 1),
            "mem_max_mb": round(jvm["heap_max_in_bytes"] / 1024**2, 1),
            "mem_percent": round(jvm["heap_used_in_bytes"] / jvm["heap_max_in_bytes"] * 100, 1),
            "cpu_percent": es_cpu_percent,
        },
        "app": {
            "mem_mb": app_mem_mb,
            "cpu_user_sec": app_cpu_user,
            "cpu_sys_sec": app_cpu_sys,
        },
        "projects": projects,
    }


@app.delete("/api/project/{name:path}")
async def delete_project(name: str):
    es = get_es()
    result = es.delete_by_query(
        index=ES_INDEX,
        body={"query": {"term": {"project": name}}},
    )
    return {"deleted": result["deleted"]}


@app.delete("/api/conversation/{conversation_id}")
async def delete_conversation(conversation_id: str):
    es = get_es()
    result = es.delete_by_query(
        index=ES_INDEX,
        body={"query": {"term": {"conversation_id": conversation_id}}},
    )
    return {"deleted": result["deleted"]}


@app.post("/api/cleanup")
async def cleanup_old(before: str = Query(..., description="ISO 날짜 (예: 2026-03-01)")):
    es = get_es()
    result = es.delete_by_query(
        index=ES_INDEX,
        body={"query": {"range": {"timestamp": {"lt": before}}}},
    )
    return {"deleted": result["deleted"], "before": before}


@app.post("/api/sync")
async def sync_index():
    """수동으로 인덱싱 동기화 실행."""
    import time as _time
    from indexer import index_all

    start = _time.time()
    # stdout 캡처 대신 직접 카운트
    es = get_es()
    before_count = es.count(index=ES_INDEX)["count"]
    index_all(force=False)
    after_count = es.count(index=ES_INDEX)["count"]
    elapsed = _time.time() - start

    return {
        "status": "ok",
        "before": before_count,
        "after": after_count,
        "new_documents": after_count - before_count,
        "elapsed_seconds": round(elapsed, 1),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
