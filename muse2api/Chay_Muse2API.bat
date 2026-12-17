@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

rem Neu tool da chay roi (cong 18610 dang mo) thi chi mo trang, khong chay them ban thu hai
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 18610 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
  echo [*] Tool DANG CHAY san roi. Mo trang tao video...
  start "" http://127.0.0.1:18610/studio
  timeout /t 3 >nul
  exit /b
)

if not exist venv\Scripts\python.exe (
  echo [*] Tao moi truong Python lan dau...
  python -m venv venv || goto :err
  venv\Scripts\python -m pip install -r requirements.txt || goto :err
)
echo [*] Quan tri tai khoan : http://127.0.0.1:18610/admin
echo [*] YouTube Studio    : http://127.0.0.1:18610/studio
echo [*] Tao video hang loat: http://127.0.0.1:18610/batch
echo [*] Key quan tri nam trong file .env (MUSE2API_KEY).
echo [*] DE NGUYEN cua so nay khi dung tool. Dong cua so nay = tat tool.
start "" http://127.0.0.1:18610/studio
venv\Scripts\python -m uvicorn app:app --host 127.0.0.1 --port 18610
pause
exit /b
:err
echo [!] Loi cai dat. Kiem tra Python 3.10+ da cai chua.
pause
