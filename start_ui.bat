@echo off
rem ASCII only: cmd misreads Chinese in batch files. Messages are in win\*.txt
chcp 65001 >nul
setlocal
cd /d "%~dp0"
rem The 2B model is optional. Without it the app runs with the classifier only
if not exist models\photo-sql-v5-q8_0.gguf goto python
set "MSG=nollama"
if not exist llama.cpp\llama-server.exe goto fail
set "MSG=novc"
if not exist "%SystemRoot%\System32\msvcp140.dll" goto fail

:python

rem .venv cannot be copied between computers, so rebuild it when it does not work
.venv\Scripts\python -c "import PIL, pillow_heif, shapefile, shapely" >nul 2>nul && goto run

set "PY="
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "PY=python"
set "MSG=nopython"
if not defined PY goto fail
type win\setup.txt
set "MSG=envfail"
%PY% -m venv --clear .venv || goto fail
.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt || goto fail

:run
if not exist models\photo-sql-v5-q8_0.gguf goto app
start "photo-sql model" /min llama.cpp\llama-server.exe -m models\photo-sql-v5-q8_0.gguf --alias photo-sql-v5-q8 --host 127.0.0.1 --port 8000 -ngl 99 -c 2048 -np 1 --jinja
type win\running.txt
:app
.venv\Scripts\python app.py --open
pause
exit /b

:fail
type win\%MSG%.txt
pause
exit /b 1
