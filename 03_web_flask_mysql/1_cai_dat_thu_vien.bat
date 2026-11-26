@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ================================================
echo  BUOC 1 - CAI THU VIEN PYTHON CHO TANG 4
echo ================================================
if not exist ".venv\Scripts\python.exe" (
  where py >nul 2>nul
  if not errorlevel 1 (
    py -3 -m venv .venv
  ) else (
    python -m venv .venv
  )
  if errorlevel 1 (
    echo Khong tao duoc moi truong Python. Hay cai Python 3.11+ va bat Add Python to PATH.
    pause
    exit /b 1
  )
)
call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip
if errorlevel 1 goto failed
python -m pip install -r requirements.txt
if errorlevel 1 goto failed
if not exist ".env" (
  copy ".env.example" ".env" >nul
  echo Da tao file .env tu .env.example.
  python -c "from pathlib import Path; import secrets; p=Path('.env'); s=p.read_text(encoding='utf-8'); s=s.replace('replace-this-with-a-long-random-secret', secrets.token_urlsafe(48)); p.write_text(s,encoding='utf-8')"
)
echo.
echo Hay xem lai MYSQL_PASSWORD trong file .env. Neu MySQL root chua co mat khau thi de trong.
echo Cua so Notepad se mo de ban sua .env.
notepad .env
echo.
echo Da cai thu vien. Buoc tiep theo: chay 2_tao_manager.bat
pause
exit /b 0
:failed
echo Cai dat that bai. Kiem tra loi phia tren, sau do chay lai file nay.
pause
exit /b 1
