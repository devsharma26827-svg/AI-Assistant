@echo off
cd /d "%~dp0"

if not exist ".\venv311\Scripts\python.exe" (
    echo.
    echo [ERROR] venv311 not found at: %cd%\venv311
    echo Fix: run these two commands in this folder, then try again:
    echo     python -m venv venv311
    echo     .\venv311\Scripts\pip install -r requirement.txt
    echo.
    pause
    exit /b 1
)

if not exist ".env.local" (
    echo.
    echo [WARNING] .env.local not found. Create it with your API keys first.
    echo.
    pause
)

echo Starting Cynthia female assistant in text debug mode...
set "PATH=%~dp0venv311\Scripts;%PATH%"
set "LK_NO_SKILLS_PROMPT=1"
where lk >nul 2>&1
if %errorlevel%==0 (
    if exist "requirements.txt" (
        lk agent console --text agent.py
        goto :after_run
    )
    if exist "pyproject.toml" (
        lk agent console --text agent.py
        goto :after_run
    )
)
".\venv311\Scripts\python.exe" agent.py console --text
:after_run

echo.
echo [Cynthia exited with code %errorlevel%]
pause
