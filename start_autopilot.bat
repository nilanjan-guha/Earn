@echo off
cd /d "%~dp0"
echo Starting Earn Autopilot (127.0.0.1:8000)...
start "" http://127.0.0.1:8000
python run.py
pause
