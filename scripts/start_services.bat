@echo off
REM 启动DeepRAG后端(Windows)
REM WP-03(20261223): 入库为独立worker进程(认领indexing_jobs任务, 租约+重试) - 必须与API同时启动,
REM 否则上传停在PENDING不入库. 前端建议另开终端 cd web && npm run dev

echo Starting DeepRAG worker (ingestion)...
start "DeepRAG Worker" cmd /k python -m apps.worker.runner

echo Starting DeepRAG API...
python -m apps.api.main

echo API stopped.
