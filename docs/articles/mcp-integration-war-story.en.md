# Wiring a self-hosted knowledge base into Claude Code: seven bugs my MCP server shipped with

> This is the story of DeepRAG's MCP server between v0.3.0 and v0.3.1. v0.3.0 passed every tool on my dev machine and had a tidy release note. In a clean environment and under the recommended Docker deployment, a new user would get stuck on step one. Every bug below comes with the symptom, the diagnosis, the fix, and measured numbers.

## Background

DeepRAG is a RAG system with a corrective loop (CRAG: retrieve → grade evidence → generate → verify; insufficient evidence triggers a query rewrite and re-retrieval). v0.3.0 wrapped it as an MCP server exposing three tools to Claude Code / Cursor:

- `kb_list` — list the knowledge bases you can see
- `kb_search` — hybrid retrieval + reranking, returns snippets, no LLM call
- `kb_ask` — a full CRAG answer with citations and a verification flag

Transport is stdio: the client spawns the server as a child process and speaks JSON-RPC over stdin/stdout. Sounds trivial. Every trap lived outside "works on my machine".

## Bug 1: crashes on install in a clean environment

**Symptom**: follow the v0.3.0 docs (`pip install -e ".[mcp]"`), start `deeprag-mcp`, get `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`.

**Diagnosis**: the dependency was `mcp>=1.2.0` with no upper bound. My dev machine had 1.28 installed long ago; a clean environment resolves to mcp 2.x, which removed `mcp.server.fastmcp` (renamed to `MCPServer`, API changed).

**Fix**: `mcp>=1.2.0,<2`.

**Lesson**: an unbounded dependency outsources your compatibility testing to upstream. The control was easy — install the published v0.3.0 tag in an isolated environment; it crashes every time.

## Bug 2: `uv tool install` skips extras

**Symptom**: `uv tool install "git+…"` finishes, the `deeprag-mcp` entry point exists, but the `mcp` package is not in the environment at all.

**Diagnosis**: uv does not install extras by default.

**Fix**: `uv tool install "deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@v0.3.1"`.

I wrote the docs first and tested them second. **Run every command in your docs verbatim.**

## Bug 3: the token expired after 24 hours

v0.3.0 told users to paste their login JWT into the client config. Login JWTs live 24 hours, so the integration died with `auth_error` the next day. Getting the token was also unpleasant: dig it out of localStorage, or curl.

**Fix**: an "MCP access" panel in the web UI that issues a long-lived token (90 days by default):

- **Single active token, revocable**: only a sha256 fingerprint is stored; regenerating overwrites it and kills the old token immediately
- **Least privilege**: the token carries a `typ=mcp` claim and the REST API rejects it — a leaked token can only retrieve, it has no write paths (no password change, no deleting knowledge bases)
- The panel emits the complete client config for your deployment, token included

## Bug 4: "invalid token" when the real problem was a missing config file

**Symptom**: a non-editable install (via uv), launched from an unrelated directory, returns `auth_error: DEEPRAG_MCP_TOKEN not configured or invalid`. The token is fine.

**Diagnosis**: config discovery relied on two coincidences — pydantic's `env_file=".env"` resolves against the current directory, and each module's `load_dotenv()` walks up from the calling file's directory. With an editable install the source tree is inside the repo, so it finds `.env`; with a regular install the source lives under site-packages and the walk never finds it. No `.env` means no signing secret, so verification fails — and the error blames the token.

**Fix**: `DEEPRAG_ENV_FILE=/abs/path/to/DeepRAG/.env`; relative paths in that file resolve against its directory; when config is missing, the error points at the actual cause.

**Lesson**: error messages should name the cause, not the symptom. "Invalid token" sends users off to regenerate a perfectly good token.

## Bug 5: no error, worse answers

The sneakiest one.

**Symptom**: a Docker full-stack user runs the MCP server on the host, as the docs described. All three tools "succeed"; `kb_ask` even returns `kb_grounded`.

**Diagnosis**: an in-process probe showed that all 5 retrieved hits had empty parent context. Document objects live in a container volume the host process cannot read, and the `except` on the fetch returned an empty string — **a silent downgrade**. Parent-child chunking (hit on the child, expand with the parent) is the small-to-big strategy here; without the parent the model sees a fraction of the context, and nothing complains.

**Fix**:

- Run the MCP server inside the container: the image ships the `mcp` extra, `docker compose … run --rm -T --no-deps -e DEEPRAG_MCP_TOKEN api deeprag-mcp`; config and object storage come from the `api` service definition, no host Python needed
- Log a warning instead of swallowing the failure
- Every `kb_search` result now carries `parent_chars` (how much parent context is available); all zeros is this symptom

**Lesson**: make degradation visible. Either fail, or at least leave a trace in the return value.

## Bug 6: the first call idled for a minute

**Symptom**: the first `kb_ask` took 84.5 seconds. The docs said "10–30s".

**Diagnosis**: server log timestamps showed a 56-second gap between the tool being called and the graph's entry node starting, then another 10 seconds before the first LLM call. That time went to the first import of the `langgraph` / `langchain` dependency chain **inside the event-loop thread**. On the same machine, importing that chain synchronously before the loop starts takes 12 seconds; inside the running server it took 56.

**Trade-off**: prewarm everything at startup? That adds about 20 seconds on a Windows host and `initialize` may hit the MCP client's startup timeout. No prewarm? The first call waits more than a minute.

**Fix**: start a background thread before `mcp.run()` that prewarms; `kb_ask` waits for it if needed. The wait happens on a worker thread, so the loop keeps serving `kb_list` / `kb_search`.

**Measured**: first call 84.5s → 15.7s, steady state 8.3s (inside a Linux container the prewarm takes about 5 seconds and the first call is already in the 8-second range).

## Bug 7: one import shadowed a variable

```python
mcp = FastMCP("deeprag", ...)

def main():
    import mcp.server.stdio  # preload the transport
    mcp.run()                # AttributeError: module 'mcp' has no attribute 'run'
```

Inside the function, `import mcp.server.stdio` rebinds the local name `mcp` to the SDK package, shadowing the module-level FastMCP instance. Unit tests never call `main()`, so only a real launch exposed it — the in-container e2e blew up immediately.

**Fix**: `from mcp.server import stdio as _stdio`, plus an AST check to keep it from coming back.

## Bonus: on Windows, numpy can hang a stdio server forever

Found while debugging v0.3.0: if a C extension like numpy is imported for the first time after the stdio anyio event loop is already running, Windows can stall indefinitely inside loading `multiarray.pyd`. Consecutive py-spy dumps stopped on the same line every time. Importing synchronously before the loop starts takes two or three seconds. Hence the "prewarm imports" block in `main()`.

## Three reusable lessons

1. **Under stdio, stdout is the protocol channel.** Any `print` or log line written to stdout makes the client spam `Failed to parse JSONRPC message`. Send logs to stderr.
2. **Ship a self-check script.** `scripts/test_mcp_stdio.py` drives all three tools through the official SDK's stdio client and, on failure, prints the cause, known fixes, and the server's stderr tail. Of the seven bugs above it now diagnoses three outright (wrong mcp version, stale image, unreadable parent chunks). When a user says "it won't connect", have them run this first.
3. **Run e2e in an isolated compose project.** `docker compose -p deeprag-e2e` with port overrides and its own volumes leaves host dev services untouched. Bugs 1, 5 and 7 were all caught this way — and the reason everything passed locally was precisely that the local machine wasn't clean.

## How to connect (v0.3.1)

1. Generate a token in the "MCP access" panel (bottom of the sidebar)
2. Copy the config the panel produces (Docker full stack or host install)
3. Restart the client

Project: https://github.com/wzxsdf/DeepRAG — see the [v0.3.1 release](https://github.com/wzxsdf/DeepRAG/releases/tag/v0.3.1).

> Honest note: all measurements above were taken on Windows + Docker Desktop; macOS / Linux hosts were not covered. Latency numbers come from a single LLM endpoint and will differ elsewhere.
