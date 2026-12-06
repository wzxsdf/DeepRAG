# 兼容入口(20261207): 逻辑已迁入 deeprag CLI(`deeprag eval calibrate-rerank`), 本脚本原样转发 — 历史文档/命令继续有效。
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 未安装(非editable)时也能找到 src 包

from src.cli.main import main

if __name__ == "__main__":
    sys.exit(main(["eval", "calibrate-rerank", *sys.argv[1:]]))
