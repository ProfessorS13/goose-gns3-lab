@echo off
python -B "%~dp0..\tools\scenario_analyzer.py" %*
if errorlevel 1 pause
