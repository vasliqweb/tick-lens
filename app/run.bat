@echo off
cd /d %~dp0
if not exist .venv python -m venv .venv
call .venv\Scripts\activate
pip install -q -r requirements.txt
set TICKLENS_LOOP=1
:run
python app.py %*
if %errorlevel%==75 goto run
