@echo off
REM Magic Mirror Studio - Windows setup
REM Creates a virtual environment, installs dependencies, initializes the DB.

cd /d "%~dp0..\.."

echo === Magic Mirror Studio setup ===
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -m venv studio\venv
) else (
    python -m venv studio\venv
)

call studio\venv\Scripts\activate.bat
pip install --upgrade pip
pip install -r studio\requirements.txt
pip install pytest

if not exist .env (
    copy .env.example .env
    echo Created .env from .env.example - edit if needed.
)

REM Initialize database + seed characters (idempotent, runs on app start too)
python -c "from studio.app import create_app; create_app()"

echo.
echo === Setup complete ===
echo Run deployment\windows\run.bat to start Studio.
pause
