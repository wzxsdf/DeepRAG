# DeepRAG

**Agentic RAG (Corrective RAG / CRAG) framework built on LangGraph 1.x** — hybrid retrieval with RRF fusion, Cross-Encoder reranking, a self-correcting retrieve→grade→generate→verify loop, multi-tenant JWT security, and a resumable ablation evaluation harness.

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
- KB ownership (`owner_id`): private KBs enforced across read/write/delete/upload/query (403 on violation); explicit `kb_ids` validated one-by-one; **unselected scope resolved server-side to "public + own private"** so retrieval never crosses users
- Per-user cache keys; conversation history filtered by ownership

> Honest note: "multi-tenant" here is **user-level KB isolation** — all users register into the `default` tenant and isolation is enforced via KB `owner_id` through retrieval scope/cache/history. True tenant allocation is on the enterprise roadmap.

### 💬 Serving & documents
- FastAPI + dual-channel SSE (agent step events + token streaming)
- PyMuPDF parsing → **parent-child chunking** (small-to-big context expansion)
- MySQL 8.0 (aiomysql) + Qdrant (dense+sparse) + Alibaba OSS + Redis; in-process async ingestion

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

> Honest caveat: numbers are from the project's own golden v3 set, not a public academic benchmark. All trials are archived under `docs/trials/` with mean±std baselines.

## Quick Start

Prerequisites: Python 3.11+, Node.js 18+, Docker.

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
python scripts/init_mysql.py  # schema
pip install -e .              # backend
cd web && npm install && cd .. # frontend
cp .env.example .env          # JWT_SECRET is REQUIRED (startup fails without it)
bash start.sh                 # one command: API :8000 + web :5173 (or run separately)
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
uv tool install "deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@v0.3.1"   # no clone needed
# or inside the repo: pip install -e ".[mcp]"
```

```json
{ "mcpServers": { "deeprag": { "command": "deeprag-mcp",
    "env": { "DEEPRAG_ENV_FILE": "/path/to/DeepRAG/.env", "DEEPRAG_MCP_TOKEN": "<access token>" } } } }
```

- **Three tools**: `kb_list` / `kb_search` (hybrid retrieval + cross-encoder rerank, no LLM call, ~1–2s) / `kb_ask` (full CRAG answer with citations and a `kb_grounded` verification flag — honest degradation is reported via `source`; usually 8–30s)
- **Same security scope as the web app**: the token only reaches "public + your own private KBs" and **cannot call the REST API**; structured auth errors otherwise
- **Config resolution**: reads `.env` from the launch directory by default. Launching from anywhere else (Claude Code usually runs in your own workspace) requires `DEEPRAG_ENV_FILE=/abs/path/to/DeepRAG/.env`; relative paths inside that file resolve against its directory
- **Self-check**: `python scripts/test_mcp_stdio.py -- <launch command>` exercises all three tools and prints the cause (plus known-fix hints and the server log tail) on failure

> ⚠️ Fixed in v0.3.1, undocumented in v0.3.0: (1) **do not run the MCP server on the host against a Docker full-stack deployment** — document objects live in a container volume, so a host process silently loses parent-chunk context (answers still come back, just worse; `parent_chars: 0` in `kb_search` is the symptom); (2) upgrading from v0.3.0 needs `docker compose -f docker-compose.full.yml up -d --build` — old images have no `deeprag-mcp`.
>
> 📝 If it won't connect, run the self-check first. For how each of these bugs was tracked down: [MCP integration war story — seven bugs, with diagnosis and fixes](docs/articles/mcp-integration-war-story.en.md)（[中文](docs/articles/mcp-integration-war-story.md)）.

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
- [ ] Reranker-side optimization: the remaining colloquial-question gap is localized to cross-encoder scoring (docs retrieved but scored <0.30) → local reranker / per-question threshold calibration
- [ ] Long-term memory A/B re-evaluation (code retained, off by default)
- [ ] English UI (i18n) + comparable numbers on a public long-document benchmark

## Docs

- [Baseline](docs/trials/baseline.md) · [Design](DESIGN.md) · [Trials archive](docs/trials/)

If DeepRAG helps your RAG engineering or learning, please consider giving it a **Star ⭐**.
