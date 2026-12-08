@echo off
setlocal
set "mailPython=%MAIL_AGENT_PYTHON%"
if defined mailPython if exist "%mailPython%" goto run
set "mailPython=%~dp0.mail-agent\python\python.exe"
if exist "%mailPython%" goto run
set "mailPython="
for /f "delims=" %%P in ('powershell.exe -NoProfile -Command "$paths = @(Get-ChildItem -Path (Join-Path $env:ProgramFiles 'WindowsApps\OpenAI.CodexPrimaryRuntime*\dependencies\python\python.exe') -ErrorAction SilentlyContinue); if ($paths.Count) { $paths[-1].FullName }"') do (
    set "mailPython=%%P"
)
if defined mailPython goto run

py -3 -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1
if not errorlevel 1 goto launcher
python -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1
if not errorlevel 1 goto installed
echo Python 3.11 or newer was not found. Set MAIL_AGENT_PYTHON to the full path to python.exe. 1>&2
exit /b 1

:run
"%mailPython%" -X utf8 "%~dp0mail_agent.py" %*
exit /b %errorlevel%

:launcher
py -3 -X utf8 "%~dp0mail_agent.py" %*
exit /b %errorlevel%

:installed
python -X utf8 "%~dp0mail_agent.py" %*
exit /b %errorlevel%
