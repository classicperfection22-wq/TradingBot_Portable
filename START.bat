@echo off
title TradingBot - Swing Trader v6
color 0A
cd /d "%~dp0"
echo.
echo  ============================================
echo       TRADING BOT - Swing Trader v6
echo  ============================================
echo.
python --version >nul 2>&1
if errorlevel 1 (
    echo  [!] Python not found.
    echo  Download from: https://www.python.org/downloads/
    echo  CHECK "Add Python to PATH" during install!
    pause
    exit /b 1
)
echo  [OK] Python found
echo  [..] Installing dependencies...
pip install web3 flask flask-cors python-dotenv eth-account requests >nul 2>&1
echo  [OK] Dependencies ready
if not exist ".env" (
    echo  [ERROR] No .env file found!
    pause
    exit /b 1
)
echo  [OK] Config loaded
echo.
echo  Starting bot... Dashboard opens in browser.
echo  Close this window to stop the bot.
echo.
start /b cmd /c "timeout /t 3 /nobreak >nul && start http://localhost:5000"
python control_center.py
echo.
echo  Bot stopped.
pause
