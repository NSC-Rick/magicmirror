@echo off
REM Launch Magic Mirror Studio
cd /d "%~dp0..\.."
call studio\venv\Scripts\activate.bat
python -m studio.app
