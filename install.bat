@echo off
chcp 65001 >nul
rem Drag the folder of your game COPY onto this file (or run it and paste the path).
set "GAME=%~1"
if not "%GAME%"=="" goto havegame
echo Drag the folder of your Gothic II COPY onto install.bat, or paste its path here.
set /p "GAME=Game copy folder: "
:havegame
set "GAME=%GAME:"=%"
rem The release zip "with-python" carries the official embeddable Python in .\python
set PY="%~dp0python\python.exe"
if exist "%~dp0python\python.exe" goto run
set "PY=python"
python --version >nul 2>nul && goto run
set "PY=py -3"
py -3 --version >nul 2>nul && goto run
echo Python 3.8+ is not installed. Install it from python.org and tick "Add python.exe to PATH".
start "" https://www.python.org/downloads/
pause
exit /b 1
:run
%PY% "%~dp0cache_guard.py" setup "%GAME%"
pause
