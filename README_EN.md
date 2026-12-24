# DeepRAG

**Agentic RAG (Corrective RAG / CRAG) framework built on LangGraph 1.x** — hybrid retrieval with RRF fusion, Cross-Encoder reranking, a self-correcting retrieve→grade→generate→verify loop, JWT auth with user-level knowledge-base isolation, and a resumable ablation evaluation harness.

> 🇨🇳 中文文档：[README.md](README.md)（完整版）

## Why DeepRAG

Most RAG demos retrieve once and answer. DeepRAG implements **CRAG (Corrective Retrieval-Augmented Generation)** as an explicit state machine — and treats **evaluation as a first-class citizen**, so every retrieval/generation change can be measured, not vibes-reviewed.

## Features

### 🔄 Corrective RAG loop (LangGraph 1.x)
- `entry → pre_rewrite → retrieve → grade → generate → verify` with declarative `Command` routing
- Evidence gap → failure-aware **query rewrite** and re-retrieval; answer defect → verifier-feedback-driven regeneration
- Refusal calibration: rerank-score threshold (0.30, bimodal calibration) blocks the "answer anyway from weak evidence" hallucination path

### 🔀 Hybrid retrieval & reranking
- BGE-M3 dense + Qdrant **native BM25 sparse**, server-side weighted **RRF fusion** (`RETRIEVAL_SPARSE_WEIGHT`)
- Cross-Encoder reranking (BGE-Reranker-v2-M3) with self-heal retry and bad-window circuit breaker
- Ablated honestly: on short-document corpora sparse adds nothing (monotonically degrading), production default ≈ pure dense — reproducible conclusion, not a magic default

### 🧪 Evaluation as a first-class citizen
- **Golden ablation baseline**: 62 questions × 48 documents (incl. semantic near-duplicate distractors) + 10 unanswerable negatives
- **Independent cross-family LLM judge**: answer_correct / grounded / citation_correct
- **Honest-refusal rate**: unanswerable questions must refuse or flag unverified; fabricated citations count as dishonest
- **Chunk-resumable eval runner**: per-question checkpoint, bad-window circuit breaker, window fingerprint (rerank score drift across time windows identified and defended)

### 🔐 Auth & multi-user KB isolation
- Forced JWT auth (401, no anonymous fallback); **refuses to start without `JWT_SECRET`**; sliding-window rate limiting on login/register (429)
- KB ownership (`owner_id`): private KBs enforced across read/write/delete/upload/query (403 on violation); public KBs (including `default`) are **read-only** for signed-in users; explicit `kb_ids` validated one-by-one; **unselected scope resolved server-side to "public + own private"** so retrieval never crosses users
- Per-user cache keys; conversation history filtered by ownership

> Honest note: "multi-tenant" here is **user-level KB isolation** — all users register into the `default` tenant and isolation is enforced via KB `owner_id` through retrieval scope/cache/history. True tenant allocation is on the enterprise roadmap.

### 💬 Serving & documents
- FastAPI + dual-channel SSE (agent step events + token streaming)
- PyMuPDF parsing → **parent-child chunking** (small-to-big context expansion)
- MySQL 8.0 (aiomysql) + Qdrant (dense+sparse) + local storage or Alibaba OSS + Redis; ingestion runs in a dedicated worker process (leases, retries, fenced publish)

## Architecture

```mermaid
flowchart TB
  subgraph QUERY[CRAG query state machine]
    Q[question] --> PR[query pre-rewrite<br/>colloquial to keyword]
    PR --> R[hybrid retrieval<br/>RRF + parent dedup]
    R --> RR[cross-encoder rerank<br/>top5]
    RR --> GD{grade<br/>threshold + LLM relevance}
    GD -->|insufficient| FB[soft fallback<br/>tool agent]
    GD -->|relevant| GEN[generate<br/>citations + parent context]
    GEN --> V{verify<br/>grounded? citations valid?}
    V -->|pass| OUT[answer + citations]
    V -->|evidence gap| RW[failure-aware rewrite] --> R
    V -->|answer defect| GEN
  end
```

## Benchmarks (golden v3, self-built eval set — 62q × 48 docs + 10 unanswerable)

| Config | R@1 | R@5 | nDCG@5 |
|---|---|---|---|
| dense-only | 0.839 | 0.938 | 0.895 |
| hybrid (RRF) | 0.834 | 0.938 | 0.893 |
| **funnel top20 → rerank5** | **0.903** | **0.944** | **0.926** |
| +CRAG (independent judge answer_correct) | 0.885 ~ 0.903 across windows | | |
| honest-refusal rate on unanswerable negatives | **10/10** | | |

> Honest caveat: numbers are from the project's own golden v3 set, not a public academic benchmark. All trials are archived under `docs/trials/` with mean±std baselines. A public-benchmark track is in place — `deeprag bench longbench` runs DeepRAG on 12 LongBench document-QA / summarization datasets with the official metrics — but the full run has not been produced yet, so there are no comparable numbers to show for it.

## Quick Start

Prerequisites: Python 3.11+, Node.js ^20.19 or >=22.12 (Vite 8 requirement), Docker.

### One-command full stack (recommended, no Alibaba account needed)

```bash
cp .env.example .env
# fill LITELLM_* (LLM), EMBEDDING_API_KEY and JWT_SECRET (generate: python -c "import secrets; print(secrets.token_urlsafe(48))")
docker compose -f docker-compose.full.yml up -d
```

Open **http://localhost:5173** and register. Defaults: `STORAGE_BACKEND=local` (disk-backed object storage, no OSS required) and `SEED_DEMO=true` (48 demo docs auto-seeded on first start — click a suggestion card on the welcome screen to watch the CRAG loop with citations).

### Host dev mode

```bash
docker compose up -d          # MySQL / Redis / Qdrant (ports mapped to host)
pip install -e .              # backend
cd web && npm install && cd .. # frontend
cp .env.example .env          # JWT_SECRET is REQUIRED (startup fails without it)
deeprag init-db               # schema, idempotent (same as: python scripts/init_mysql.py)
bash start.sh                 # one command: ingestion worker + API :8000 + web :5173
#   (upload only enqueues a PENDING job; the dedicated worker process is REQUIRED —
#    run `python -m apps.worker.runner` separately if not using start.sh)
```

API docs at http://localhost:8000/docs .

### 🔌 MCP server: use DeepRAG as a knowledge backend for Claude Code / Cursor

Three steps: **① generate an access token** (the "MCP 接入" panel at the bottom of the sidebar — long-lived, 90 days; regenerating revokes the old one) → **② copy the client config the panel builds for your deployment** → **③** restart the client. The panel emits the complete JSON with the token filled in; this is what it looks like:

**Docker full stack (recommended)** — the MCP server runs inside a container (the image ships it; no host Python):

```json
{ "mcpServers": { "deeprag": {
    "command": "docker",
    "args": ["compose", "-f", "/path/to/DeepRAG/docker-compose.full.yml",
             "run", "--rm", "-T", "--no-deps", "-e", "DEEPRAG_MCP_TOKEN", "api", "deeprag-mcp"],
    "env": { "DEEPRAG_MCP_TOKEN": "<access token>" } } } }
```

**Host dev mode** — dependencies via `docker compose up -d`, API on your machine:

```bash
uv tool install "deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@v1.0.0"   # requires the v1.0.0 tag to be published
# or inside the repo: pip install -e ".[mcp]"
```

```json
{ "mcpServers": { "deeprag": { "command": "deeprag-mcp",
    "env": { "DEEPRAG_ENV_FILE": "/path/to/DeepRAG/.env", "DEEPRAG_MCP_TOKEN": "<access token>" } } } }
```

- **Three tools**: `kb_list` / `kb_search` (hybrid retrieval + cross-encoder rerank, no LLM call, ~1–2s) / `kb_ask` (full CRAG answer with citations and a `kb_grounded` verification flag — honest degradation is reported via `source`; usually 8–30s)
- **Same security scope as the web app**: the token only reaches "public + your own private KBs" and **cannot call the REST API**; structured auth errors otherwise
- **Config resolution**: reads `.env` from the launch directory by default. Launching from anywhere else (Claude Code usually runs in your own workspace) requires `DEEPRAG_ENV_FILE=/abs/path/to/DeepRAG/.env`; relative paths inside that file resolve against its directory
- **Self-check**: `deeprag mcp-check -- <launch command>` exercises all three tools and prints the cause (plus known-fix hints and the server log tail) on failure (`python scripts/test_mcp_stdio.py -- …` is the same thing)

> ⚠️ Fixed in v0.3.1, undocumented in v0.3.0: (1) **do not run the MCP server on the host against a Docker full-stack deployment** — document objects live in a container volume, so a host process silently loses parent-chunk context (answers still come back, just worse; `parent_chars: 0` in `kb_search` is the symptom); (2) upgrading from v0.3.0 needs `docker compose -f docker-compose.full.yml up -d --build` — old images have no `deeprag-mcp`.
>
> 📝 If it won't connect, run the self-check first. For how each of these bugs was tracked down: [MCP integration war story — seven bugs, with diagnosis and fixes](docs/articles/mcp-integration-war-story.en.md)（[中文](docs/articles/mcp-integration-war-story.md)）.

## CLI (`deeprag`)

One entry point once the package is installed (no extra dependencies; `deeprag --help` is instant — heavy imports load only when a sub-command runs). It also ships in the Docker image: `docker compose -f docker-compose.full.yml exec api deeprag <command>`.

| Command | What it does |
|---|---|
| `deeprag init-db` | Create/upgrade the MySQL schema, idempotently applying pending migrations tracked in `schema_migrations` (currently 001–004) |
| `deeprag seed` | Seed the 48 demo documents into the default KB (skipped if the KB is not empty) |
| `deeprag worker` | Run the dedicated ingestion worker polling `indexing_jobs` (leases, retries, fenced publish; same as `python -m apps.worker.runner`) |
| `deeprag eval run [--only all\|retrieval\|crag] [--resumable] [--max-q N]` | golden ablation trial, report written to `docs/trials/` |
| `deeprag eval aggregate [--v2] [trial_id …]` | aggregate trial CSVs into the mean±std baseline table |
| `deeprag eval calibrate-rerank [--pos-n N]` | rerank-score threshold calibration — **required after changing the rerank model** |
| `deeprag bench longbench …` | LongBench public long-document benchmark (see below) |
| `deeprag bench score --workspace <dir>` | re-score / re-render a finished LongBench workspace (no model calls) |
| `deeprag mcp-check -- <launch command>` | end-to-end MCP stdio self-check |
| `deeprag doctor [--no-call]` | deployment health check (config / MySQL tables and columns / Qdrant version and dimension / object storage / model endpoints) without printing secrets; `--no-call` checks configuration only |

> The old entry points under `scripts/` (`init_mysql.py` / `run_w2_eval.py` / `aggregate_baseline.py` / `calibrate_rerank.py` / `test_mcp_stdio.py`) are kept with unchanged arguments; they forward to the sub-commands above.

### Public benchmark: LongBench (harness ready, full results pending)

The self-built golden set measures "before vs. after" but cannot be compared with anyone else's numbers. `deeprag bench longbench` wires 12 document-QA / summarization datasets of [LongBench (v1)](https://github.com/THUDM/LongBench) into the same production pipeline:

- **Protocol**: each question's document is ingested the production way (paragraph blocks → parent/child chunking → hybrid retrieval + rerank; **final context = top-5 chunks after reranking**); the question uses the official prompt with the inline-context part removed; answers are scored with the **official metrics** (F1 / ROUGE-L, max over reference answers); predictions lose their `[n]` citation markers and are truncated to the official `max_gen`
- **What it compares to**: the *retrieval* setting of the LongBench paper (retriever + generator), not the long-context full-text setting
- **Isolation**: loopback Qdrant only by default (remote needs an explicit `--allow-remote-qdrant`), web search disabled (answers must come from the document); re-running with the same workspace resumes; questions that hit a transient endpoint error (5xx) or the per-question timeout are retried automatically at the end (`--retry-rounds`, default 2)
- **Report**: per dataset and per document-length bucket (0-4k / 4-8k / 8k+), with token usage, a cost estimate (`--price-in/--price-out`) and an "answer string present in the retrieved evidence" diagnostic

```bash
pip install -e ".[bench]"            # ROUGE-L dependency (the same rouge implementation the official eval uses)
deeprag bench longbench --list       # supported datasets
# Data: data.zip (114 MB) from huggingface.co/datasets/THUDM/LongBench → data/<dataset>.jsonl (hf-mirror.com works in mainland China)
docker run -d --name deeprag-bench-qdrant -p 127.0.0.1:16333:6333 qdrant/qdrant:v1.15.5
deeprag bench longbench --data <path>/data --plan --per-dataset 15        # sampling plan only, no API calls
deeprag bench longbench --data <path>/data --per-dataset 15 \
    --qdrant-host 127.0.0.1 --qdrant-port 16333 --price-in 2 --price-out 8  # small pilot run
deeprag bench score --workspace data/bench/longbench/<dir>                 # re-score / re-render the report only, no model calls
```

> **Two observations from the 180-question pilot** (`smoke_180b`, 2026-12-07), to settle before the full run: (1) the 4 summarization datasets (gov_report / qmsum / multi_news / vcsum) are 34% of the questions but ~52% of the LLM cost, and "read-everything-then-summarize" tasks structurally mismatch the "top-5 chunks after rerank" evidence supply (kb_grounded only 11/60) — either raise their context budget / go map-reduce, or label them a known weakness; (2) for QA datasets the bottleneck sits earlier, at recall: narrativeqa / qasper / musique show "answer in top-5 evidence" of only 13% / 29% / 27% — same thread as the reranker-side Roadmap item.

## Screenshots

![CRAG answer with execution trace and citations](docs/screenshots/chat_citation.png)

More screenshots in the [Chinese README](README.md#-界面一览).

Query (auth required since P3):

```bash
TOKEN=$(curl -s -X POST http://localhost:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"a@b.c","password":"secret66"}' | python -c "import sys,json;print(json.load(sys.stdin)['token'])")

curl -X POST http://localhost:8000/api/v1/query \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"What retrieval stack does DeepRAG use?","mode":"kb"}'
```

## Roadmap

- [x] Security hardening (server-side retrieval scoping + JWT fail-fast + auth rate limiting)
- [x] **Deployment** (20261204): app-level Dockerfile + full-stack compose one-command up; local disk object storage backend (no OSS required); demo corpus seeded on first start (`SEED_DEMO=true`)
- [x] **MCP server** (20261206): `kb_list` / `kb_search` / `kb_ask`, plug-and-play with Claude Code / Cursor; v0.3.1 completes the setup experience (long-lived access token + panel, in-container MCP, `DEEPRAG_ENV_FILE`, stdio self-check script)
- [x] **`deeprag` CLI** (20261207): schema init / demo seed / golden eval / MCP self-check as sub-commands; plus a LongBench public-benchmark runner (official protocol, isolated, resumable)
- [ ] **Pending decision: golden-set re-run** (high priority) — the CJK token-estimator fix effectively shrank the multi-turn governance window; golden v5 judge 0.950 was measured on the old chars/4 estimator, so re-run to confirm no regression (~¥5-8 / 120 questions / 20-40 min, `deeprag eval run --only crag`); the same run covers the 600-char tool-snippet and plan-parallelism behavior changes
- [ ] **Pending decision: summarization handling before the full LongBench run** — the 4 summarization datasets are 34% of questions / ~52% of LLM cost and structurally mismatch the "top-5 chunks after rerank" evidence supply (kb_grounded 11/60): bigger context budget / map-reduce / label as a known weakness and run QA-only
- [ ] Reranker-side optimization: the remaining colloquial-question gap is localized to cross-encoder scoring (docs retrieved but scored <0.30) → local reranker / per-question threshold calibration
- [ ] Long-term memory A/B re-evaluation (code retained, off by default)
- [x] English UI (i18n) (20261207, community PR #9: dependency-free bilingual dictionary; initial language follows `navigator.language`, falling back to Chinese when unmatched)
- [ ] Full LongBench results written into this README (harness ready; see the summarization decision above)

## Docs

- [Baseline](docs/trials/baseline.md) · [Design](DESIGN.md) · [Trials archive](docs/trials/)
- [v1.0 release acceptance record](docs/V1_RELEASE_ACCEPTANCE.md) (Chinese; actual verification scope, known limitations, and the deferred 1.0.1 fix)

If DeepRAG helps your RAG engineering or learning, please consider giving it a **Star ⭐**.
