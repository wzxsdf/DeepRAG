@echo off
REM DeepRAG 依赖安装脚本(Windows)
REM 前置: Python 3.11+ 与 Node.js 18+(前端用)

echo ========================================
echo DeepRAG 依赖安装
echo ========================================

echo.
echo [1/3] 升级pip...
python -m pip install --upgrade pip

echo.
echo [2/3] 安装后端依赖(可编辑模式)...
pip install -e .

echo.
echo [3/3] 安装前端依赖...
cd /d "%~dp0..\web" && call npm install && cd /d "%~dp0.."

echo.
echo ========================================
echo 安装完成!
echo ========================================
echo.
echo 下一步:
echo   1. 起依赖服务:       docker compose up -d
echo   2. 初始化MySQL表:    python scripts\init_mysql.py
echo   3. 配置环境变量:     copy .env.example .env  (填入 OSS/LLM/embedding/JWT_SECRET)
echo   4. 一键启动:         bash start.sh   (或分别执行 python -m apps.api.main 与 cd web ^&^& npm run dev)
echo.
