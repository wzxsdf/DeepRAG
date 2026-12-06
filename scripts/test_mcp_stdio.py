# ponytail: MCP stdio 全链路自检(20261206) — 用官方SDK的stdio客户端拉起MCP server, 依次调用三工具并断言。
# 用途: 改MCP server/部署方式后的回归自检; 也供用户排查"客户端接不上/答得不对"(失败会附server stderr尾部)。
# 用法(启动命令写在 -- 之后, 不写则用宿主机开发模式的 python -m):
#   python scripts/test_mcp_stdio.py                                   # 宿主机开发模式(读当前目录.env)
#   python scripts/test_mcp_stdio.py -- deeprag-mcp                    # 已安装入口(uv tool install / pip install -e ".[mcp]")
#   python scripts/test_mcp_stdio.py -- docker compose -f /abs/path/docker-compose.full.yml \
#       run --rm -T --no-deps -e DEEPRAG_MCP_TOKEN api deeprag-mcp    # Docker全栈: 容器内运行
# 环境: DEEPRAG_MCP_TOKEN(必填, 接入令牌) / DEEPRAG_ENV_FILE(可选, 非仓库目录启动时指定) / 其余沿用当前进程环境
# 依赖: mcp SDK(pip install -e ".[mcp]"); 会真实调用 embedding + rerank + 一次LLM(kb_ask), 有少量API开销

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import timedelta

EXPECTED_TOOLS = {"kb_list", "kb_search", "kb_ask"}
STDERR_TAIL_LINES = 12
SESSION_TIMEOUT_S = 600


def _text(res) -> str:
    return "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text").strip()


def _loads(text: str) -> dict | None:
    try:
        v = json.loads(text)
    except json.JSONDecodeError:
        return None
    return v if isinstance(v, dict) else None


def _failed(text: str) -> str:
    """工具层的结构化错误文本(auth_error:/error:) → 返回原因; 正常返回空串."""
    for prefix in ("auth_error:", "error:"):
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return ""


async def run(command: list[str], query: str, ask: bool, verbose: bool) -> bool:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    results: list[tuple[str, bool, str]] = []

    def report(name: str, ok: bool, detail: str) -> None:
        results.append((name, ok, detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {detail}")

    if not os.environ.get("DEEPRAG_MCP_TOKEN"):
        print("  [FAIL] 环境: DEEPRAG_MCP_TOKEN 未设置(接入令牌在Web端「MCP 接入」面板生成)")
        return False

    params = StdioServerParameters(command=command[0], args=command[1:], env=dict(os.environ))
    errlog = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")

    async def drive() -> None:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                t0 = time.time()
                await asyncio.wait_for(session.initialize(), timeout=90)
                tools = {t.name for t in (await session.list_tools()).tools}
                report("initialize", EXPECTED_TOOLS <= tools,
                       f"{time.time() - t0:.1f}s, tools={sorted(tools)}" if EXPECTED_TOOLS <= tools
                       else f"缺少工具 {sorted(EXPECTED_TOOLS - tools)}, 实际 {sorted(tools)}")

                t0 = time.time()
                raw = _text(await session.call_tool("kb_list", {}))
                res = _loads(raw)
                if res is None or "kbs" not in res:
                    report("kb_list", False, f"{time.time() - t0:.1f}s, {_failed(raw) or '返回不是预期结构: ' + raw[:200]}")
                else:
                    docs = sum(int(k.get("doc_count") or 0) for k in res["kbs"])
                    report("kb_list", True,
                           f"{time.time() - t0:.1f}s, {len(res['kbs'])} 个知识库 / {docs} 篇文档")

                t0 = time.time()
                raw = _text(await session.call_tool(
                    "kb_search", {"query": query, "top_k": 3}, read_timeout_seconds=timedelta(seconds=120)))
                res = _loads(raw)
                fail = _failed(raw)
                if fail or res is None or "results" not in res:
                    report("kb_search", False, f"{time.time() - t0:.1f}s, {fail or raw[:200]}")
                elif not res["results"]:
                    report("kb_search", True,
                           f"{time.time() - t0:.1f}s, 0 命中(语料为空或query不命中, 用 --query 换一个)")
                else:
                    first = res["results"][0]
                    with_parent = sum(1 for r in res["results"] if r.get("parent_chars"))
                    detail = (f"{time.time() - t0:.1f}s, top1={first.get('score')} "
                              f"kb={first.get('kb') or first.get('kb_id')!r} "
                              f"父块可用 {with_parent}/{len(res['results'])}")
                    if not with_parent:
                        detail += (" — 命中但父块上下文全空: 对象存储不可达。典型原因: 在宿主机跑MCP连Docker全栈"
                                   "(对象在容器卷里, 读取失败只告警不报错) → 改用容器内运行: "
                                   "docker compose -f <compose> run --rm -T --no-deps -e DEEPRAG_MCP_TOKEN api deeprag-mcp")
                    report("kb_search", with_parent > 0, detail)

                if ask:
                    t0 = time.time()
                    raw = _text(await session.call_tool(
                        "kb_ask", {"question": query}, read_timeout_seconds=timedelta(seconds=240)))
                    res = _loads(raw)
                    fail = _failed(raw)
                    if fail:
                        report("kb_ask", False, f"{time.time() - t0:.1f}s, {fail}")
                    elif res is None or not res.get("answer"):
                        report("kb_ask", False, f"{time.time() - t0:.1f}s, 答案为空: {raw[:200]}")
                    else:
                        report("kb_ask", True,
                               f"{time.time() - t0:.1f}s, source={res.get('source')} grounded={res.get('grounded')} "
                               f"citations={len(res.get('citations') or [])}")

    try:
        await asyncio.wait_for(drive(), timeout=SESSION_TIMEOUT_S)
    except Exception as e:  # server启动失败/中途退出/协议通道被污染 → 带stderr尾部报告, 不抛裸栈
        report("session", False, f"{type(e).__name__}: {str(e)[:200]}")

    hint = ""
    if verbose or any(not ok for _, ok, _ in results):
        errlog.seek(0)
        text = errlog.read()
        lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
        print(f"  --- server stderr 尾部({min(len(lines), STDERR_TAIL_LINES)} 行) ---")
        for ln in lines[-STDERR_TAIL_LINES:]:
            print("  " + ln[:220])
        hint = _hint(text)
    errlog.close()
    if hint:
        print("  提示: " + hint)
    return all(ok for _, ok, _ in results)


def _hint(stderr_text: str) -> str:
    """server日志里的已知故障特征 → 可执行的修法(e2e实踩过的三种)."""
    if "deeprag-mcp" in stderr_text and "not found" in stderr_text:
        return ("镜像里没有 deeprag-mcp 入口 — 多半是旧镜像(v0.3.0及之前的镜像不带MCP). "
                "重建: docker compose -f <compose> up -d --build")
    if "FastMCP was renamed" in stderr_text or "No module named 'mcp" in stderr_text:
        return ("运行环境里的 mcp 依赖不对(装到了 2.x 或没装 extra). 容器镜像请 --build 重建; "
                "宿主机: uv tool install \"deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@v0.3.1\" "
                "或 pip install -e \".[mcp]\"")
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="DeepRAG MCP stdio 全链路自检")
    parser.add_argument("command", nargs="*", help="MCP server 启动命令(写在 -- 之后)")
    parser.add_argument("--query", default="DeepRAG的检索层用了什么技术",
                        help="kb_search/kb_ask 用的查询(默认命中演示语料)")
    parser.add_argument("--no-ask", action="store_true", help="跳过 kb_ask(不调LLM)")
    parser.add_argument("--verbose", action="store_true", help="总是打印 server stderr 尾部")
    args = parser.parse_args()
    command = args.command or [sys.executable, "-m", "src.mcp_server.server"]
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(f"MCP stdio 自检: {' '.join(command)}")
    ok = asyncio.run(run(command, args.query, not args.no_ask, args.verbose))
    print("结果: " + ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
