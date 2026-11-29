@echo off
setlocal
set "APP_ROOT=%~dp0.."
set "DEMO=%APP_ROOT%\demo"
if exist "%DEMO%\period-01.zip" (
    python -B "%APP_ROOT%\tools\series_review.py" --demo "%DEMO%" %*
) else (
    python -B "%APP_ROOT%\tools\series_review.py" %*
)
if errorlevel 1 pause
