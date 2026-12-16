@echo off
setlocal
set "action=start"
if /i "%~1"=="check" set "action=check"
if /i "%~1"=="down" set "action=down"
if /i "%~1"=="serve" set "action=serve"
set "PY_BIN=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY_BIN%" set "PY_BIN=python"
"%PY_BIN%" "%~dp0demo_loopback.py" %action%
