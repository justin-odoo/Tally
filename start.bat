@echo off
setlocal
cd /d %~dp0

if not exist .venv (
  py -3 -m venv .venv
)

call .\.venv\Scripts\python.exe -m pip install --upgrade pip
call .\.venv\Scripts\pip.exe install -r requirements.txt

set PORT=8077
call .\.venv\Scripts\python.exe run.py

endlocal
