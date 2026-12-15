@echo off
setlocal
title Futsal Scout Hub
cd /d "%~dp0" || exit /b 1
set "FS_PY=%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
if not exist "%FS_PY%" set "FS_PY=python"
"%FS_PY%" server.py --open-browser
set "FS_EXIT=%ERRORLEVEL%"
if not "%FS_EXIT%"=="0" pause
exit /b %FS_EXIT%
