@echo off
setlocal
cd /d "%~dp0"
if not defined VOXYRN_SEQUENTIAL_AUDIO set VOXYRN_SEQUENTIAL_AUDIO=1
python -m src.main --realtime --agent-name Ashley --company-name "Indus Transports LLC" %*
pause
