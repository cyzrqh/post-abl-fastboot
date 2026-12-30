@echo off
chcp 65001 >nul
setlocal
set "GUI=%~dp0pseudo_relock_gui.py"
set "PY="
for /f "delims=" %%I in ('where python.exe 2^>nul') do if not defined PY set "PY=%%I"
if not defined PY if exist "%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe" set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not defined PY (
  echo.
  echo [PABL] Python 3.10+ was not found. Please install Python first.
  echo.
  pause
  exit /b 1
)
set "PYW=%PY:python.exe=pythonw.exe%"
if not exist "%PYW%" set "PYW=%PY%"
start "" "%PYW%" "%GUI%" %*
exit /b 0
