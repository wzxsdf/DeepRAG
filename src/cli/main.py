# ponytail: deeprag CLI(20261207) — 收编 scripts/ 下可复用脚本为子命令(init-db/seed/eval/bench/mcp-check)。
# 零新增依赖(argparse); 子命令实现一律惰性import — langgraph等重依赖只在对应子命令触发时才加载,
# `deeprag --help` 保持秒开, CI单测依赖闭包不变。旧脚本入口保留为薄转发层(scripts/*.py), 文档里的历史命令继续有效。

import argparse
import sys
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError, version

from src.cli.admin import add_parser as add_admin_parser


def _version() -> str:
    try:
        return version("deeprag")
    except PackageNotFoundError:  # 未安装直接从源码目录运行
        return "0+unknown"


def _utf8_console() -> None:
    """Windows下stdout/重定向默认按本地代码页(GBK)编码, 中文与✓/✗会乱码 — 统一UTF-8+行缓冲。
    等价于原 scripts/*.py 逐脚本 io.TextIOWrapper 包装, 收口到入口一处(非Windows的reconfigure是无损no-op)。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)


def _run(module: str, name: str = "run") -> Callable[[argparse.Namespace], int]:
    """子命令 → 惰性加载 <module>.<name>(args); 返回退出码."""
    def dispatch(args: argparse.Namespace) -> int:
        import importlib

        return getattr(importlib.import_module(module), name)(args)
    return dispatch


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="deeprag",
        description="DeepRAG 命令行 — 建库 / 演示语料 / golden评测 / 公开长文档基准 / MCP自检",
    )
    p.add_argument("--version", action="version", version=f"deeprag {_version()}")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    d = sub.add_parser("init-db", help="初始化MySQL表结构(幂等: 建表 + 存量表补列/补索引)")
    d.set_defaults(func=_run("src.cli.db"))

    dr = sub.add_parser("doctor", help="部署环境体检(配置/MySQL/Qdrant/对象存储/模型端点; 不打印密钥)")
    dr.add_argument("--no-call", action="store_true", help="只查配置, 不调用 LLM/embedding/rerank")
    dr.set_defaults(func=_run("src.cli.doctor", "run_cmd"))

    s = sub.add_parser("seed", help="灌入演示语料到default知识库(库非空则跳过)")
    s.set_defaults(func=_run("src.cli.seed"))

    w = sub.add_parser("worker", help="启动独立入库worker(WP-03: 认领indexing_jobs任务, 租约+重试+原子发布)")
    w.set_defaults(func=_run("src.cli.worker"))

    add_admin_parser(sub)

    ev = sub.add_parser("eval", help="golden消融评测(检索漏斗 + CRAG + 不可答负样本)")
    ev_sub = ev.add_subparsers(dest="eval_command", metavar="<subcommand>", required=True)
    r = ev_sub.add_parser("run", help="跑一轮trial, 报告写入 docs/trials/<trial_id>_w2_ablation.{csv,md}")
    r.add_argument("--only", default="all", choices=["all", "retrieval", "crag"],
                   help="all(默认) / retrieval(仅漏斗) / crag(仅CRAG+不可答)")
    r.add_argument("--resumable", action="store_true",
                   help="CRAG逐问checkpoint, 配合--max-q分块续跑(后台长跑会被~20min静默杀死)")
    r.add_argument("--max-q", type=int, default=None, help="单次块大小(配合--resumable)")
    r.add_argument("--merge-from", default=None, help="预载此前trial的CSV漏斗行, 免重跑检索")
    r.add_argument("--idx-from", type=int, default=None, help="只跑[idx-from, idx-to)区间")
    r.add_argument("--idx-to", type=int, default=None)
    r.add_argument("--trials-dir", default=None, help="报告输出目录(默认: 仓库内 docs/trials)")
    r.set_defaults(func=_run("src.cli.eval", "run_trial_cmd"))

    a = ev_sub.add_parser("aggregate", help="聚合trial CSV为基线 mean±std → docs/trials/baseline.md")
    a.add_argument("trial_ids", nargs="*", help="只聚合指定trial(缺省=全部当前golden口径trial)")
    a.add_argument("--v2", action="store_true", help="聚合golden v2历史口径")
    a.add_argument("--trials-dir", default=None)
    a.set_defaults(func=_run("src.cli.eval", "aggregate_cmd"))

    c = ev_sub.add_parser("calibrate-rerank", help="rerank阈值标定(换rerank模型后必跑)")
    c.add_argument("--pos-n", type=int, default=30, help="正问题采样数")
    c.set_defaults(func=_run("src.cli.eval", "calibrate_cmd"))

    b = sub.add_parser("bench", help="公开长文档基准")
    b_sub = b.add_subparsers(dest="bench_command", metavar="<subcommand>", required=True)
    _add_longbench_parser(b_sub)

    m = sub.add_parser("mcp-check", help="MCP stdio全链路自检(三工具 + 失败原因/修法提示)")
    m.add_argument("command", nargs="*", help="MCP server启动命令(写在 -- 之后; 缺省=宿主机开发模式)")
    m.add_argument("--query", default="DeepRAG的检索层用了什么技术", help="kb_search/kb_ask用的查询")
    m.add_argument("--no-ask", action="store_true", help="跳过kb_ask(不调LLM)")
    m.add_argument("--verbose", action="store_true", help="总是打印server stderr尾部")
    m.set_defaults(func=_run("src.cli.mcp_check", "run_cmd"))
    return p


def _add_longbench_parser(sub) -> None:
    lb = sub.add_parser("longbench", help="跑LongBench(每题独立文档 → 入库 → CRAG问答 → 官方指标打分)")
    lb.add_argument("--data", default=None, help="LongBench data目录(含 <dataset>.jsonl; --list 时可省)")
    lb.add_argument("--datasets", default=None,
                    help="逗号分隔的数据集(默认: 全部支持的文档问答/摘要集, 见 deeprag bench longbench --list)")
    lb.add_argument("--per-dataset", type=int, default=None, help="每个数据集抽样题数(缺省=全量)")
    lb.add_argument("--seed", type=int, default=42, help="抽样随机种子(可复现)")
    lb.add_argument("--workspace", default=None, help="工作目录: 结果/父块/报告(默认 data/bench/longbench/<时间戳>)")
    lb.add_argument("--collection", default=None,
                    help="覆盖Qdrant集合名(须 eval_lb_ 前缀; 默认按工作目录名派生, 同一工作目录重跑即续跑)")
    lb.add_argument("--concurrency", type=int, default=3, help="并发题数")
    lb.add_argument("--timeout", type=int, default=300, help="单题硬超时(秒)")
    lb.add_argument("--qdrant-host", default=None, help="覆盖QDRANT_HOST(基准默认只允许本机, 见--allow-remote-qdrant)")
    lb.add_argument("--qdrant-port", type=int, default=None, help="覆盖QDRANT_PORT")
    lb.add_argument("--allow-remote-qdrant", action="store_true",
                    help="允许连非本机Qdrant(默认拒绝: 避免把基准语料灌进远程开发库)")
    lb.add_argument("--allow-web", action="store_true", help="保留联网搜索工具(默认禁用: 答案须来自文档)")
    lb.add_argument("--keep-collection", action="store_true", help="跑完不删评测集合")
    lb.add_argument("--retry-rounds", type=int, default=2,
                    help="主轮跑完后, 出错/超时的题自动再试几轮(0=不自动重试, 重跑同一命令再试)")
    lb.add_argument("--price-in", type=float, default=None, help="LLM输入单价(元/百万token), 给了则在报告里估费用")
    lb.add_argument("--price-out", type=float, default=None, help="LLM输出单价(元/百万token)")
    lb.add_argument("--plan", action="store_true", help="只打印抽样计划, 不调用任何API")
    lb.add_argument("--list", action="store_true", help="列出支持的数据集与全量题数后退出")
    lb.set_defaults(func=_run("src.cli.bench", "run_cmd"))

    sc = sub.add_parser("score", help="对已跑完的工作目录重新打分/出报告(不调模型)")
    sc.add_argument("--workspace", required=True)
    sc.set_defaults(func=_run("src.cli.bench", "score_cmd"))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 2
    _utf8_console()
    try:
        rc = args.func(args)
    except KeyboardInterrupt:
        print("\n已中断")
        return 130
    return 0 if rc is None else int(rc)


if __name__ == "__main__":
    sys.exit(main())
