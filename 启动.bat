@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo.
    echo 已生成 .env，接下来会打开记事本，请填两样东西：
    echo    BOT_TOKEN=      （找 @BotFather 发 /newbot 拿）
    echo    模型 api key    （DEEPSEEK_API_KEY 或 OPENROUTER_API_KEY）
    echo.
    notepad ".env"
    pause
    exit /b 0
)

echo 启动中...（零依赖版，不需要安装任何包，Ctrl+C 停止）
echo.
python lite_bot.py
if errorlevel 1 (
    echo.
    echo 启动失败。检查三件事：
    echo   1) 装 Python 3.9+ 了吗（python --version）
    echo   2) .env 里 BOT_TOKEN 填对了吗
    echo   3) 模型 api key 填了、且 api_key_env 指向的变量名一致吗
)
pause
