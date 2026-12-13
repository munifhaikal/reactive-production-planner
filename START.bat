@echo off
setlocal
title Kenari Electronics planner
cd /d "%~dp0"
echo ============================================
echo   Kenari Electronics planner
echo ============================================
echo.

if not exist "launcher\start.py" (
    echo ERROR: Some files are missing. If you opened this from inside a ZIP file,
    echo choose "Extract All" first, then run START.bat from the extracted folder.
    goto :fail
)

set "UV_EXE="
for %%I in (uv.exe) do set "UV_EXE=%%~$PATH:I"
if not defined UV_EXE if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV_EXE if exist "%~dp0.tools\uv.exe" set "UV_EXE=%~dp0.tools\uv.exe"
if defined UV_EXE goto :run

echo First start: downloading uv, a small free tool that installs Python for this project.
echo uv is kept in the .tools folder here. Python and its packages are free downloads too.
set "UV_INSTALL_DIR=%~dp0.tools"
set "UV_NO_MODIFY_PATH=1"
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
set "UV_EXE=%~dp0.tools\uv.exe"
if not exist "%UV_EXE%" (
    echo ERROR: uv could not be downloaded. Check the internet connection, then run START.bat again.
    goto :fail
)
echo.

:run
"%UV_EXE%" run --no-project --python 3.12 "launcher\start.py" %*
if errorlevel 1 goto :fail
exit /b 0

:fail
echo.
if not defined NO_PAUSE pause
exit /b 1
