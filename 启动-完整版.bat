@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 完整版（aiogram + openai SDK），功能一致，代码更结构化。
rem 需要联网装依赖，装不动就用 启动.bat 的零依赖版。

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo 已生成 .env，请先填写 BOT_TOKEN 和模型 key。
    notepad ".env"
    pause
    exit /b 0
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 创建虚拟环境...
    python -m venv .venv
    if errorlevel 1 (
        echo 创建失败：本机找不到 python，请先装 Python 3.10+
        pause
        exit /b 1
    )
    echo [2/3] 安装依赖（国内镜像）...
    ".venv\Scripts\python.exe" -m pip install -q --upgrade pip -i https://pypi.tuna.tsinghua.edu.cn/simple
    ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
    if errorlevel 1 (
        echo 依赖安装失败。先试试 启动.bat（零依赖版），或换网络再装。
        pause
        exit /b 1
    )
)

echo [3/3] 启动完整版（Ctrl+C 停止）...
".venv\Scripts\python.exe" bot.py
pause
