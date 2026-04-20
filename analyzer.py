"""Claude CLI 대화 분석기 — 에이전트 실수/코드응답 비율 분석."""

import json
import re
from pathlib import Path

from elasticsearch import Elasticsearch

import embedder

CLAUDE_DIR = Path.home() / ".claude" / "projects"
ES_INDEX = "claude-conversations-v2"
DISMISSED_FILE = Path(__file__).parent / ".dismissed-mistakes.json"
SEMANTIC_THRESHOLD = 0.85
SEMANTIC_MIN_SEEDS = 3


def load_dismissed() -> set:
    if DISMISSED_FILE.exists():
        return set(json.loads(DISMISSED_FILE.read_text()))
    return set()


def save_dismissed(dismissed: set):
    DISMISSED_FILE.write_text(json.dumps(sorted(dismissed)))


def dismiss_mistake(uuid: str):
    d = load_dismissed()
    d.add(uuid)
    save_dismissed(d)


def restore_mistake(uuid: str):
    d = load_dismissed()
    d.discard(uuid)
    save_dismissed(d)

# 실수 인정 패턴 (assistant 텍스트에서 감지)
MISTAKE_PATTERNS_KO = [
    r"죄송",
    r"실수",
    r"잘못",
    r"수정하겠",
    r"문제가\s*(있|발생|생겼)",
    r"오류가",
    r"누락했",
    r"누락된\s*부분",
    r"빠뜨렸",
    r"빠졌",
    r"깜빡",
    r"잘\s*안\s*되",
    r"다시\s*(해보|시도|수정|작성)",
    r"틀렸",
    r"오진",
    r"착각",
    r"혼동했",
]

MISTAKE_PATTERNS_EN = [
    r"(?i)sorry.*(?:mistake|error|wrong|incorrect|oversight)",
    r"(?i)my\s+(?:bad|mistake|error)",
    r"(?i)let\s+me\s+(?:fix|correct)",
    r"(?i)I\s+was\s+wrong",
    r"(?i)incorrect(?:ly)?",
    r"(?i)should\s+have\s+(?:been|used)",
    r"(?i)overlooked",
    r"(?i)I\s+missed",
    r"(?i)that(?:'s|\s+is)\s+(?:a\s+)?(?:bug|mistake|error|wrong)",
    r"(?i)(?:oops|whoops)",
    r"(?i)you.re\s+right.*(?:wrong|incorrect|mistake|fix|correct)",
    r"(?i)I\s+(?:apologize|stand\s+corrected)",
    r"(?i)(?:that|this)\s+(?:was|is)\s+(?:my|a)\s+(?:mistake|error|oversight)",
    r"(?i)I\s+made\s+(?:a|an)\s+(?:mistake|error)",
]

MISTAKE_PATTERNS_KO_EXTRA = [
    r"맞습니다.*(?:수정|고치|잘못|실수)",
    r"제가.*(?:잘못|틀리|실수)",
    r"잘못된\s*정보",
    r"단정지은.*잘못",
    r"제\s*착오",
    r"알려드린.*(?:잘못|틀|부정확)",
    r"말씀드린.*(?:잘못|틀|부정확)",
    r"부정확한?\s*(?:정보|내용|답변)",
    r"정확하지\s*않",
]

MISTAKE_PATTERNS = [re.compile(p) for p in MISTAKE_PATTERNS_KO + MISTAKE_PATTERNS_EN + MISTAKE_PATTERNS_KO_EXTRA]

# 코드 작성 Bash 명령 패턴 (단순 읽기가 아닌 것)
BASH_CODE_PATTERNS = [
    r"(?:npm|pip|yarn)\s+install",
    r"git\s+(?:commit|push|merge|rebase|cherry-pick)",
    r"docker\s+(?:build|compose\s+up|run)",
    r"(?:mvn|gradle)\s+(?:clean|package|install|build)",
    r"python3?\s+(?:indexer|app|watcher|setup|manage)",
    r"mkdir\s+-p",
]
BASH_CODE_RE = [re.compile(p) for p in BASH_CODE_PATTERNS]

# 읽기 전용 Bash 명령 (이것만 있으면 코드응답 아님)
BASH_READONLY_PREFIXES = [
    "cat ", "head ", "tail ", "less ", "more ",
    "ls ", "ls\n", "pwd", "echo ",
    "find ", "grep ", "rg ",
    "curl -s", "curl --silent",
    "wc ", "du ", "df ",
    "git status", "git log", "git diff", "git branch", "git show",
    "which ", "type ", "file ",
    "ps ", "lsof ", "kill ",
]


def is_code_producing_tool(block: dict) -> bool:
    """tool_use 블록이 코드 작성에 해당하는지 판별."""
    name = block.get("name", "")

    if name in ("Edit", "Write"):
        return True

    if name == "Bash":
        cmd = block.get("input", {}).get("command", "")
        # 코드 작성 패턴 있으면 True
        for pat in BASH_CODE_RE:
            if pat.search(cmd):
                return True
        # 읽기 전용이면 False
        for prefix in BASH_READONLY_PREFIXES:
            if cmd.strip().startswith(prefix):
                return False
        # 그 외 Bash는 코드응답으로 간주하지 않음
        return False

    return False


def is_planning_message(record: dict) -> bool:
    """계획/토론 메시지인지 판별."""
    msg = record.get("message", {})
    if not isinstance(msg, dict):
        return False

    content = msg.get("content", [])
    stop_reason = msg.get("stop_reason", "")

    # EnterPlanMode/ExitPlanMode 도구 사용
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name", "")
                if name in ("EnterPlanMode", "ExitPlanMode", "AskUserQuestion"):
                    return True

    # text만 있고 end_turn인 assistant 메시지 = 토론/계획
    if isinstance(content, list) and stop_reason == "end_turn":
        has_tool = any(
            isinstance(b, dict) and b.get("type") == "tool_use"
            for b in content
        )
        if not has_tool:
            return True

    return False


def extract_text_from_message(msg: dict) -> str:
    """메시지에서 텍스트 부분만 추출."""
    content = msg.get("content", [])
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "\n".join(parts)
    return ""


def detect_mistakes(text: str) -> list[str]:
    """텍스트에서 실수 인정 패턴 탐지. 매칭된 패턴 목록 반환."""
    found = []
    for pat in MISTAKE_PATTERNS:
        if pat.search(text):
            found.append(pat.pattern)
    return found


def detect_mistakes_semantic(es: Elasticsearch, seed_embeddings: list[dict],
                             threshold: float = SEMANTIC_THRESHOLD,
                             min_seeds: int = SEMANTIC_MIN_SEEDS) -> dict:
    """ES knn + 다중 seed 합의 방식 시맨틱 실수 감지.
    단일 seed 매칭이 아닌, threshold 이상인 seed가 min_seeds개 이상일 때만 실수로 판정.
    반환: {message_uuid: {"score": float, "seed_text": str, "seed_count": int}}
    """
    # 1단계: knn으로 후보 수집 (uuid → seed별 score 리스트)
    candidates = {}  # {uuid: [(score, seed_text), ...]}

    for seed in seed_embeddings:
        resp = es.search(
            index=ES_INDEX,
            knn={
                "field": "content_embedding",
                "query_vector": seed["embedding"],
                "k": 50,
                "num_candidates": 200,
                "filter": {"term": {"role": "assistant"}},
            },
            size=50,
            source=["message_uuid"],
        )

        for hit in resp["hits"]["hits"]:
            score = hit["_score"]
            if score < threshold:
                continue
            uuid = hit["_source"]["message_uuid"]
            if uuid not in candidates:
                candidates[uuid] = []
            candidates[uuid].append((score, seed["text"]))

    # 2단계: min_seeds개 이상 seed에서 threshold를 넘은 것만 통과
    results = {}
    for uuid, hits in candidates.items():
        if len(hits) >= min_seeds:
            best = max(hits, key=lambda x: x[0])
            results[uuid] = {
                "score": best[0],
                "seed_text": best[1],
                "seed_count": len(hits),
            }

    return results


def detect_tool_retry(records: list[dict], idx: int) -> bool:
    """Edit 실패 후 같은 파일에 대한 재시도 패턴 감지."""
    current = records[idx]
    curr_msg = current.get("message", {})
    curr_content = curr_msg.get("content", [])

    if not isinstance(curr_content, list):
        return False

    # 현재 메시지의 Edit/Write 대상 파일
    curr_files = set()
    for block in curr_content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            name = block.get("name", "")
            if name in ("Edit", "Write"):
                fp = block.get("input", {}).get("file_path", "")
                if fp:
                    curr_files.add(fp)

    if not curr_files:
        return False

    # 이전 메시지에서 같은 파일에 대한 Edit/Write 에러가 있었는지 확인 (최근 4개 메시지)
    # 조건: (1) 이전 assistant가 같은 파일을 편집 AND (2) 그 결과에 에러 발생
    prev_edited_same = False
    has_error = False
    for prev_idx in range(max(0, idx - 4), idx):
        prev = records[prev_idx]
        if prev.get("type") == "assistant":
            prev_msg = prev.get("message", {})
            prev_content = prev_msg.get("content", [])
            if isinstance(prev_content, list):
                for block in prev_content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        if block.get("name", "") in ("Edit", "Write"):
                            fp = block.get("input", {}).get("file_path", "")
                            if fp in curr_files:
                                prev_edited_same = True
        else:
            tool_result = prev.get("toolUseResult", {})
            if isinstance(tool_result, dict):
                result_content = str(tool_result.get("content", ""))
                if any(kw in result_content.lower() for kw in ["error", "failed", "not unique"]):
                    has_error = True

    return prev_edited_same and has_error


def analyze_conversation(filepath: Path, semantic_uuids: dict = None) -> dict:
    """단일 대화 파일 분석. semantic_uuids: {uuid: {"score", "seed_text"}} from knn."""
    if semantic_uuids is None:
        semantic_uuids = {}
    records = []
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    # 플래그: plan mode 구간 추적
    in_plan_mode = False

    total_assistant = 0
    code_responses = 0
    planning_messages = 0
    mistakes = 0
    mistakes_detail = []

    for i, record in enumerate(records):
        rec_type = record.get("type", "")

        # plan mode 진입/퇴장 추적
        if rec_type == "assistant":
            msg = record.get("message", {})
            content = msg.get("content", [])
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        name = block.get("name", "")
                        if name == "EnterPlanMode":
                            in_plan_mode = True
                        elif name == "ExitPlanMode":
                            in_plan_mode = False

        if rec_type != "assistant":
            continue

        msg = record.get("message", {})
        if not isinstance(msg, dict):
            continue

        total_assistant += 1

        # 계획 모드 구간이면 제외
        if in_plan_mode or is_planning_message(record):
            planning_messages += 1
            continue

        # 코드응답 판별
        content = msg.get("content", [])
        is_code = False
        tool_names = []

        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool_names.append(block.get("name", ""))
                    if is_code_producing_tool(block):
                        is_code = True

        if is_code:
            code_responses += 1

        # 실수 감지 1: regex + semantic 합집합
        text = extract_text_from_message(msg)
        uuid = record.get("uuid", "")
        regex_matched = detect_mistakes(text)
        semantic_hit = semantic_uuids.get(uuid)

        if regex_matched or semantic_hit:
            # mistake_type 결정: regex, semantic, regex+semantic
            if regex_matched and semantic_hit:
                mistake_type = "regex+semantic"
            elif regex_matched:
                mistake_type = "regex"
            else:
                mistake_type = "semantic"

            mistakes += 1
            mistakes_detail.append({
                "timestamp": record.get("timestamp", ""),
                "content_preview": text[:150].strip(),
                "mistake_type": mistake_type,
                "patterns": regex_matched[:3] if regex_matched else [],
                "semantic_score": round(semantic_hit["score"], 3) if semantic_hit else None,
                "semantic_seed": semantic_hit["seed_text"] if semantic_hit else None,
                "tool_names": tool_names,
                "uuid": uuid,
            })
            continue

        # 실수 감지 2: Edit 재시도 패턴
        if is_code and detect_tool_retry(records, i):
            mistakes += 1
            mistakes_detail.append({
                "timestamp": record.get("timestamp", ""),
                "content_preview": f"[retry] {', '.join(tool_names)}: {text[:100].strip()}",
                "mistake_type": "tool_retry",
                "patterns": [],
                "tool_names": tool_names,
                "uuid": uuid,
            })

    return {
        "total_assistant": total_assistant,
        "code_responses": code_responses,
        "planning_messages": planning_messages,
        "mistakes": mistakes,
        "mistake_rate": round(mistakes / code_responses * 100, 1) if code_responses > 0 else 0,
        "mistakes_detail": mistakes_detail,
    }


def analyze_all() -> dict:
    """모든 프로젝트의 대화를 분석. regex + semantic 합집합."""
    dismissed = load_dismissed()

    # 시맨틱 실수 감지: ES knn 일괄 조회
    semantic_uuids = {}
    try:
        es = Elasticsearch("http://localhost:9200")
        if es.ping() and es.indices.exists(index=ES_INDEX):
            seed_embeddings = embedder.load_seed_embeddings()
            semantic_uuids = detect_mistakes_semantic(es, seed_embeddings)
            print(f"시맨틱 감지: {len(semantic_uuids)}건 후보")
    except Exception as e:
        print(f"시맨틱 감지 건너뜀 (ES 연결 실패): {e}")

    projects = {}
    totals = {
        "code_responses": 0,
        "mistakes": 0,
        "dismissed": 0,
        "planning_messages": 0,
        "total_assistant": 0,
        "conversations": 0,
    }
    all_mistakes = []

    for project_dir in sorted(CLAUDE_DIR.iterdir()):
        if not project_dir.is_dir():
            continue

        project_name = project_dir.name
        proj_stats = {
            "code_responses": 0,
            "mistakes": 0,
            "dismissed": 0,
            "planning_messages": 0,
            "total_assistant": 0,
            "conversations": 0,
        }

        for jsonl_file in project_dir.glob("*.jsonl"):
            result = analyze_conversation(jsonl_file, semantic_uuids=semantic_uuids)
            proj_stats["code_responses"] += result["code_responses"]
            proj_stats["planning_messages"] += result["planning_messages"]
            proj_stats["total_assistant"] += result["total_assistant"]
            proj_stats["conversations"] += 1

            for detail in result["mistakes_detail"]:
                detail["project"] = project_name
                detail["conversation_id"] = jsonl_file.stem
                if detail["uuid"] in dismissed:
                    detail["dismissed"] = True
                    proj_stats["dismissed"] += 1
                else:
                    detail["dismissed"] = False
                    proj_stats["mistakes"] += 1
                all_mistakes.append(detail)

        if proj_stats["conversations"] > 0:
            proj_stats["mistake_rate"] = (
                round(proj_stats["mistakes"] / proj_stats["code_responses"] * 100, 1)
                if proj_stats["code_responses"] > 0
                else 0
            )
            projects[project_name] = proj_stats
            for key in ["code_responses", "mistakes", "dismissed", "planning_messages", "total_assistant", "conversations"]:
                totals[key] += proj_stats[key]

    totals["mistake_rate"] = (
        round(totals["mistakes"] / totals["code_responses"] * 100, 1)
        if totals["code_responses"] > 0
        else 0
    )

    # 실수 목록을 최신순 정렬
    all_mistakes.sort(key=lambda x: x.get("timestamp", ""), reverse=True)

    return {
        "totals": totals,
        "projects": projects,
        "mistakes": all_mistakes[:200],
    }


if __name__ == "__main__":
    import time
    start = time.time()
    result = analyze_all()
    t = result["totals"]
    print(f"전체: 코드응답 {t['code_responses']}건, 실수 {t['mistakes']}건, 실수율 {t['mistake_rate']}%")
    print(f"대화 {t['conversations']}개, 소요시간 {time.time()-start:.1f}초")
    print(f"\n프로젝트별:")
    for name, s in sorted(result["projects"].items(), key=lambda x: x[1]["mistakes"], reverse=True):
        if s["code_responses"] > 0:
            print(f"  {name}: 코드 {s['code_responses']}건, 실수 {s['mistakes']}건 ({s['mistake_rate']}%)")
