# ponytail: deeprag eval 子命令(20261207) — argparse胶水层; 逻辑在 src/evaluation/{trial,baseline,calibration}.py

import asyncio
from pathlib import Path


def _dir(args) -> Path | None:
    return Path(args.trials_dir) if getattr(args, "trials_dir", None) else None


def run_trial_cmd(args) -> int:
    from src.evaluation.trial import run_trial

    info = asyncio.run(run_trial(
        only=args.only, resumable=args.resumable, max_q=args.max_q, merge_from=args.merge_from,
        idx_from=args.idx_from, idx_to=args.idx_to, out_dir=_dir(args)))
    # partial=本块跑完但整体未完成(未产出报告) → 非零退出, 便于 `until deeprag eval run ...` 分块续跑
    return 0 if not info["partial"] else 1


def aggregate_cmd(args) -> int:
    from src.evaluation.baseline import aggregate

    aggregate(trial_ids=args.trial_ids or None, v2=args.v2, directory=_dir(args))
    return 0


def calibrate_cmd(args) -> int:
    from src.evaluation.calibration import calibrate_rerank

    asyncio.run(calibrate_rerank(args.pos_n))
    return 0
