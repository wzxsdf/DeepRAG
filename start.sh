#!/usr/bin/env bash
# DeepRAG 一键启动: 入库worker + 后端(:8000) + 前端(:5173)
# 用法: 在 Git Bash 里  bash start.sh   (或 ./start.sh)
# 单终端合并三边日志, Ctrl+C 停止全部

# 项目根 = 本脚本所在目录(不硬编码路径, 任何克隆位置都能跑)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || { echo "找不到项目目录: $SCRIPT_DIR"; exit 1; }

# Ctrl+C / 终止时, taskkill 杀进程树(防 uvicorn/vite 子进程残留占用端口), fallback kill
cleanup() {
  echo
  echo "[start] 停止全部服务..."
  for p in $(jobs -p); do
    taskkill //F //T //PID "$p" 2>/dev/null || kill "$p" 2>/dev/null
  done
  exit 0
}
trap cleanup INT TERM

echo "[start] 启动后端(:8000) + 入库worker + 前端(:5173), Ctrl+C 停止全部"
echo

# 后台跑, 实时加前缀(fflush 防缓冲); 三个管道的 stdout 合并到当前终端
# WP-03(20261223): 入库为独立worker进程(认领indexing_jobs任务) — 必须与API同时启动, 否则上传停在PENDING
python -m apps.worker.runner 2>&1 | awk '{print "[worker]   " $0; fflush()}' &
python -m apps.api.main 2>&1 | awk '{print "[backend]  " $0; fflush()}' &
(cd web && npm run dev) 2>&1 | awk '{print "[frontend] " $0; fflush()}' &

wait
