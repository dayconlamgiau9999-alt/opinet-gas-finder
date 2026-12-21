#!/usr/bin/env bash
# PyInstaller로 단독 실행 파일 빌드 (macOS/Linux). Windows에서는 build.bat으로 .exe를 만듭니다
# (PyInstaller는 크로스 컴파일을 지원하지 않음: .exe는 Windows에서 빌드해야 함 — 또는 GitHub Actions 사용).
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
if [ ! -d .venv ]; then "$PY" -m venv .venv; fi
# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install --upgrade pip >/dev/null
python -m pip install -r requirements.txt

python -m unittest discover -s tests

# macOS: --onefile + --windowed 조합은 PyInstaller에서 지원 중단 예정 -> .app (onedir)으로 빌드
if [ "$(uname)" = "Darwin" ]; then MODE=(--windowed); OUT="dist/OpinetGasFinder.app"
else MODE=(--onefile); OUT="dist/OpinetGasFinder"; fi

# --collect-all: folium/branca는 템플릿 파일, tkintermapview는 아이콘/리소스가 필요
pyinstaller --noconfirm --clean "${MODE[@]}" \
  --name OpinetGasFinder \
  --collect-all folium --collect-all branca --collect-all tkintermapview \
  app.py

cp -f .env.example dist/.env.example
echo
echo "완료: $OUT  (실제 API 키를 쓰려면 실행 파일 옆에 .env 파일을 두세요)"
