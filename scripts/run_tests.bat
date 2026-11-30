@echo off
cd /d "%~dp0.."
call studio\venv\Scripts\activate.bat
python -m pytest
