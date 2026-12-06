# ponytail: deeprag bench 子命令(20261207) — argparse胶水层; 逻辑在 src/evaluation/longbench/。

import asyncio
from pathlib import Path


def _opts(args):
    from src.evaluation.longbench.runner import BenchOptions

    datasets = [d.strip() for d in args.datasets.split(",") if d.strip()] if args.datasets else None
    return BenchOptions(
        data_dir=Path(args.data), datasets=datasets, per_dataset=args.per_dataset, seed=args.seed,
        workspace=Path(args.workspace) if args.workspace else None, collection=args.collection,
        concurrency=args.concurrency, timeout=args.timeout, qdrant_host=args.qdrant_host,
        qdrant_port=args.qdrant_port, allow_remote_qdrant=args.allow_remote_qdrant, allow_web=args.allow_web,
        keep_collection=args.keep_collection, retry_rounds=args.retry_rounds,
        price_in=args.price_in, price_out=args.price_out)


def _check_rouge(datasets: list[str] | None) -> None:
    """用到ROUGE指标的数据集必须有 rouge 库(可选依赖) — 开跑前失败, 而不是跑完几百题才报错。"""
    import importlib.util

    from src.evaluation.longbench.data import DATASETS
    if importlib.util.find_spec("rouge") is not None:
        return
    need = [d for d in (datasets or DATASETS) if DATASETS[d][1].startswith("rouge")]
    if need:
        raise SystemExit(f"数据集 {need} 的官方指标是 ROUGE-L, 需要 rouge 依赖: pip install -e \".[bench]\"")


def run_cmd(args) -> int:
    from src.evaluation.longbench import runner

    if args.list:
        print(runner.list_datasets())
        return 0
    if not args.data:
        raise SystemExit("缺少 --data (LongBench data 目录, 含 <dataset>.jsonl); --list 查看支持的数据集")
    opts = _opts(args)
    if args.plan:
        from src.evaluation.longbench.data import load_samples

        print("\n".join(runner.plan_lines(load_samples(opts.data_dir, opts.datasets, opts.per_dataset, opts.seed),
                                          runner.dataset_sizes(opts.data_dir, opts.datasets))))
        return 0
    _check_rouge(opts.datasets)
    ctx = runner.prepare(opts)
    runner.prewarm()  # 重依赖在事件循环启动前导入(循环内首次import在Windows上慢数倍)
    try:
        result = asyncio.run(runner.run(ctx))
    except KeyboardInterrupt:
        print(f"\n已中断: 已完成的题已落盘, 重跑同一命令(同一 --workspace {ctx.workspace})即可续跑")
        return 130
    if result["meta"].get("partial"):
        print("本轮未跑完(被中断): 重跑同一命令(同一 --workspace)续跑")
        return 1
    if result["summary"]["n_errors"]:
        print(f"有 {result['summary']['n_errors']} 题出错/超时(已按0分计入): 重跑同一命令会重试这些题")
        return 1
    return 0


def score_cmd(args) -> int:
    from src.evaluation.longbench.runner import rescore

    _check_rouge(None)
    rescore(args.workspace)
    return 0
