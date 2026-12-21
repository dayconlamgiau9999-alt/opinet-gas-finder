"""Opinet 최저가 주유소 찾기 프로그램의 공통 설정.

API 키를 읽는 순서:
    1. 환경 변수 ``OPINET_API_KEY``
    2. ``.env`` 파일 (.exe 옆 / 현재 폴더 / 스크립트 폴더)
    3. 자리표시자 ``YOUR_OPINET_API_KEY`` -> 앱이 자동으로 샘플 데이터(mock) 모드로 전환

경로:
    - ``resource_path()``  : 함께 패키징된 읽기 전용 리소스 (.exe 실행 시 ``sys._MEIPASS``)
    - ``DATA_DIR``         : 쓰기 가능한 폴더 (SQLite DB, 지도 HTML 파일)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# 경로
# ---------------------------------------------------------------------------

APP_NAME = "OpinetGasFinder"
IS_FROZEN: bool = bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """앱 폴더: 패키징 시 .exe 옆, 스크립트 실행 시 config.py 옆."""
    if IS_FROZEN:
        exe_dir = Path(sys.executable).resolve().parent
        # macOS .app: .../X.app/Contents/MacOS/X -> X.app이 있는 폴더를 사용
        if exe_dir.name == "MacOS" and exe_dir.parent.name == "Contents" \
                and exe_dir.parent.parent.suffix == ".app":
            return exe_dir.parent.parent.parent
        return exe_dir
    return Path(__file__).resolve().parent


def resource_path(relative: str) -> Path:
    """읽기 전용 리소스 경로 (PyInstaller가 ``sys._MEIPASS``에 압축 해제)."""
    base = Path(getattr(sys, "_MEIPASS", app_dir()))
    return base / relative


def _is_writable(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _user_data_dir() -> Path:
    if sys.platform.startswith("win"):
        root = Path(os.environ.get("APPDATA", Path.home()))
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return root / APP_NAME


def _resolve_data_dir() -> Path:
    """앱 옆의 ``data/`` 폴더를 우선 사용하고, 쓸 수 없으면 (예: Program Files) 사용자 폴더를 사용."""
    override = os.environ.get("GAS_FINDER_DATA_DIR")
    if override:
        return Path(override).expanduser()
    local = app_dir() / "data"
    return local if _is_writable(local) else _user_data_dir()


DATA_DIR: Path = _resolve_data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH: Path = DATA_DIR / "gas_stations.db"
MAP_HTML_PATH: Path = DATA_DIR / "map.html"

# ---------------------------------------------------------------------------
# .env (python-dotenv 없이 쓰는 간단한 파서)
# ---------------------------------------------------------------------------


def _load_dotenv() -> None:
    """처음 찾은 .env 파일에서 ``KEY=VALUE``를 읽음. 이미 있는 환경 변수는 덮어쓰지 않음."""
    candidates = [
        app_dir() / ".env",
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / ".env",
        # 빌드 시 .exe에 포함된 키 (선택 사항, README 참고) — 우선순위 가장 낮음
        resource_path("bundled.env"),
    ]
    for path in candidates:
        if not path.is_file():
            continue
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
        break


_load_dotenv()

# ---------------------------------------------------------------------------
# Opinet API
# ---------------------------------------------------------------------------

API_KEY_PLACEHOLDER = "YOUR_OPINET_API_KEY"
OPINET_API_KEY: str = os.environ.get("OPINET_API_KEY", "").strip() or API_KEY_PLACEHOLDER
OPINET_BASE_URL: str = os.environ.get("OPINET_BASE_URL", "http://www.opinet.co.kr/api").rstrip("/")

# 키가 있어도 샘플 데이터를 강제로 사용: USE_MOCK=1
FORCE_MOCK: bool = os.environ.get("USE_MOCK", "").lower() in {"1", "true", "yes"}

REQUEST_TIMEOUT: float = 8.0   # 초
REQUEST_RETRIES: int = 2       # 첫 시도 이후 재시도 횟수
RETRY_BACKOFF: float = 0.8     # 초, 재시도마다 2배

# 오피넷 유종 코드
FUEL_TYPES: dict[str, str] = {
    "B027": "휘발유",
    "B034": "고급휘발유",
    "D047": "경유",
    "K015": "자동차부탄 (LPG)",
    "C004": "실내등유",
}
DEFAULT_FUEL: str = os.environ.get("OPINET_FUEL", "B027")
if DEFAULT_FUEL not in FUEL_TYPES:
    DEFAULT_FUEL = "B027"

# 상표 코드 (POLL_DIV_CD)
BRANDS: dict[str, str] = {
    "SKE": "SK에너지",
    "GSC": "GS칼텍스",
    "HDO": "HD현대오일뱅크",
    "SOL": "S-OIL",
    "RTE": "자영알뜰",
    "RTX": "고속도로알뜰",
    "NHO": "농협알뜰",
    "ETC": "자가상표",
    "E1G": "E1",
    "SKG": "SK가스",
}

# 오피넷 시/도 코드 (2자리). 시/군/구 코드 (4자리)는 areaCode.do로 조회
SIDO_CODES: dict[str, str] = {
    "01": "서울", "02": "경기", "03": "강원", "04": "충북", "05": "충남",
    "06": "전북", "07": "전남", "08": "경북", "09": "경남", "10": "부산",
    "11": "제주", "14": "대구", "15": "인천", "16": "광주", "17": "대전",
    "18": "울산", "19": "세종",
}
DEFAULT_SIDO: str = "01"
LOW_TOP_COUNT: int = 20  # lowTop10.do 최대 20개


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.environ.get(name, default))))
    except ValueError:
        return default


# aroundAll.do로 지역 전체 조회 (구 전체를 덮는 격자 지점)
AROUND_RADIUS: int = _env_int("OPINET_AROUND_RADIUS", 5000, 500, 5000)   # 미터, 오피넷 최대 5000
AROUND_SPACING: float = AROUND_RADIUS * 1.4   # <= r·√2 이어야 원들이 정사각 격자를 빈틈없이 덮음
AROUND_MARGIN: float = 1500.0                 # 미터, 기준 주유소들을 둘러싼 범위를 넓히는 여유
AROUND_MAX_POINTS: int = 30                   # 새로고침 1회당 aroundAll 호출 상한
MAX_DETAIL_CALLS: int = _env_int("OPINET_MAX_DETAIL_CALLS", 200, 0, 2000)  # 새로고침 1회당 detailById 호출 상한
DETAIL_WORKERS: int = 4                       # detailById 동시 호출 스레드 수


def has_real_api_key() -> bool:
    """실제 API 키가 있고 (자리표시자가 아님) mock을 강제하지 않으면 True."""
    return not FORCE_MOCK and OPINET_API_KEY != API_KEY_PLACEHOLDER
