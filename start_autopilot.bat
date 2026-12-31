@echo off
cd /d "%~dp0"
echo Starting Earn Autopilot on http://127.0.0.1:8000 ...
start "" /b cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8000"
python run.py
pause
