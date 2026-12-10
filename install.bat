@echo off
chcp 65001 >nul
rem Unpack this folder into your game COPY and double-click install.bat: the cache is set up there.
rem Or drag the copy folder onto this file. Make the copy yourself; never use the main game.
set "GAME=%~1"
if not "%GAME%"=="" set "GAME=%GAME:"=%"
rem The release zips "with-python" carry the official embeddable Python in .\python
set PY="%~dp0python\python.exe"
if exist "%~dp0python\python.exe" goto run
set "PY=python"
python --version >nul 2>nul && goto run
set "PY=py -3"
py -3 --version >nul 2>nul && goto run
echo Python 3.8+ is not installed. Download the release zip "with-python", or install Python
echo from python.org and tick "Add python.exe to PATH".
start "" https://www.python.org/downloads/
pause
exit /b 1
:run
rem The setup goes on in Windows dialogs (pythonw); this window closes by itself.
if "%GAME%"=="" goto auto
%PY% "%~dp0cache_guard.py" setup "%GAME%"
if errorlevel 1 pause
exit /b
:auto
%PY% "%~dp0cache_guard.py" setup
if errorlevel 1 pause
