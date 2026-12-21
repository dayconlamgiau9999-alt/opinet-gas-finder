@echo off
chcp 65001 >nul
REM PyInstaller로 단독 실행 OpinetGasFinder.exe 빌드 (Windows)
setlocal
cd /d "%~dp0"

if not exist .venv (
    py -3 -m venv .venv || python -m venv .venv || goto :error
)
call .venv\Scripts\activate.bat || goto :error
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt || goto :error

python -m unittest discover -s tests || goto :error

REM --collect-all: folium/branca는 템플릿, tkintermapview는 아이콘/리소스가 필요
pyinstaller --noconfirm --clean --onefile --windowed ^
  --name OpinetGasFinder ^
  --collect-all folium --collect-all branca --collect-all tkintermapview ^
  app.py || goto :error

copy /Y .env.example dist\.env.example >nul
echo.
echo 완료: dist\OpinetGasFinder.exe  (실제 API 키를 쓰려면 .exe 옆에 .env 파일을 두세요)
exit /b 0

:error
echo 빌드 실패. 위의 로그를 확인하세요.
exit /b 1
