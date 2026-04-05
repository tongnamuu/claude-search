# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Claude Chat Search indexes all Claude CLI (`~/.claude/`) conversation data into Elasticsearch and provides a web UI for full-text search and browsing. It also includes a conversation analyzer that detects agent mistakes and code-response ratios.

The project is in Korean — all UI text, comments, and log messages use Korean.

## Commands

```bash
# Start Elasticsearch (required first)
docker compose up -d

# Always use the venv (Python 3.13)
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Index conversations (incremental by default)
python3 indexer.py
python3 indexer.py --force  # full re-index

# Run web server (http://localhost:8000)
python3 app.py

# Run analyzer standalone
python3 analyzer.py
```

There are no tests in this project.

## Architecture

Three main modules, all talking to a single Elasticsearch index (`claude-conversations`):

- **indexer.py** — Scans `~/.claude/projects/` for JSONL conversation files (main conversations, subagent conversations, and `history.jsonl`). Uses mtime-based incremental indexing tracked in `.index-state.json`. The ES index uses a dual-analyzer mapping: standard analyzer on `content` and a `whitespace_preserve` analyzer on `content.exact` for special-character searches.

- **app.py** — FastAPI web server with Jinja2 templates. Serves search UI, conversation viewer, admin panel, and analyzer page. Also exposes REST APIs (`/api/search`, `/api/sync`, `/api/analyze`, `/api/stats`, etc.). The `/api/sync` endpoint calls `indexer.index_all()` directly for in-process re-indexing.

- **analyzer.py** — Reads raw JSONL files (not ES) to detect assistant "mistakes" via regex patterns (Korean + English) and tool-retry heuristics. Tracks dismissed mistakes in `.dismissed-mistakes.json`. Classifies assistant messages as code-producing (Edit/Write tools, certain Bash commands) vs planning/discussion.

## Data Flow

1. Claude CLI writes JSONL files under `~/.claude/projects/{project}/{uuid}.jsonl`
2. `indexer.py` parses these into ES documents keyed by message UUID
3. `app.py` queries ES for search/browse, and calls `analyzer.py` for mistake analysis
4. The analyzer works directly on JSONL files, not on ES data

## Key Details

- ES index name: `claude-conversations` (hardcoded as `ES_INDEX` in both `indexer.py` and `app.py`)
- ES runs single-node with security disabled on port 9200
- The `.index-state.json` file maps file paths to mtime for incremental indexing — delete it to force re-index
- Subagent conversations are detected by the `{uuid}/subagents/*.jsonl` directory structure
- The `content.exact` sub-field enables searching for special characters (`??`, `@`, `#`) that the standard analyzer would strip
