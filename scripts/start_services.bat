@echo off
REM 启动DeepRAG后端(Windows)
REM 入库流水线为API进程内异步(BackgroundTasks), 无需单独Worker; 前端建议用项目根 start.sh 或另开终端 cd web ^&^& npm run dev

echo Starting DeepRAG API...

python -m apps.api.main

echo API stopped.
