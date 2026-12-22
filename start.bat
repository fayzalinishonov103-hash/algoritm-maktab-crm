@echo off
cd /d "%~dp0"
echo Algoritm Maktabi CRM ishga tushirilmoqda...
rem Loyiha ichidagi .venv bo'lsa o'shani, bo'lmasa tizimdagi Python'ni ishlatadi
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" app.py
) else (
    python app.py
)
pause
