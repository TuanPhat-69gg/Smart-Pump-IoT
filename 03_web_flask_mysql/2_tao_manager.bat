@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Chua cai thu vien. Hay chay 1_cai_dat_thu_vien.bat truoc.
  pause
  exit /b 1
)
call ".venv\Scripts\activate.bat"
python create_manager.py
pause
