"""오피넷(한국석유공사) 공개 API에서 주유소 데이터를 수집.

사용하는 엔드포인트 (모두 ``out=json``):
    - ``areaCode.do``   : 시/도의 시/군/구 목록
    - ``lowTop10.do``   : 지역별 최저가 주유소 (최대 20개)
    - ``detailById.do`` : 주유소 상세 정보 (전화번호, 부가시설, 모든 유종 가격)
    - ``aroundAll.do``  : KATEC 좌표 주변 반경 내 모든 주유소
      -> ``fetch_area_full``이 격자 지점을 조회해 구의 주유소를 전부 가져옴

API 키가 없거나 ``USE_MOCK=1``이면 모든 함수가 같은 구조의 샘플 데이터를 반환하므로
GUI를 그대로 실행하고 테스트할 수 있음. 실제 키 사용 중 네트워크 오류 -> ``CollectorError``
(GUI는 오류를 표시하고 SQLite에 저장된 데이터를 계속 보여줌).

오피넷은 KATEC 좌표계 (TM128, Bessel 타원체)로 좌표를 주며, 이 모듈이 순수 Python으로
WGS84로 변환하므로 .exe에 ``pyproj``를 포함할 필요가 없음.
"""

from __future__ import annotations

import hashlib
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Any, Callable, Mapping

import requests

import config

log = logging.getLogger(__name__)

SOURCE_API = "api"
SOURCE_MOCK = "mock"


class CollectorError(Exception):
    """오피넷 데이터 조회 오류 (네트워크, 시간 초과, 잘못된 키, 손상된 데이터)."""


# ---------------------------------------------------------------------------
# 데이터 모델
# ---------------------------------------------------------------------------


@dataclass
class District:
    """오피넷 지역 코드 기준 시/군/구 하나."""

    area_code: str
    name: str
    sido_code: str


@dataclass
class Station:
    """주유소 하나. 상세 필드 (tel, 부가시설, prices)는 ``fetch_detail`` 이후에만 채워짐."""

    uni_id: str
    name: str
    brand: str
    address: str
    new_address: str = ""
    price: float | None = None          # 조회 중인 유종의 가격 (원/L)
    fuel: str = config.DEFAULT_FUEL
    katec_x: float | None = None
    katec_y: float | None = None
    lat: float | None = None
    lon: float | None = None
    area_code: str = ""
    tel: str = ""
    lpg: bool | None = None
    car_wash: bool | None = None
    maint: bool | None = None
    cvs: bool | None = None
    kpetro: bool | None = None           # 품질인증주유소
    prices: dict[str, float] = field(default_factory=dict)  # 모든 유종
    trade_date: str = ""
    source: str = SOURCE_API

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# KATEC <-> WGS84 좌표 변환 (횡메르카토르 + Helmert 7변수)
# ---------------------------------------------------------------------------

_BESSEL_A = 6377397.155
_BESSEL_F = 1 / 299.1528128
_WGS84_A = 6378137.0
_WGS84_F = 1 / 298.257223563

_KATEC_LAT0 = math.radians(38.0)
_KATEC_LON0 = math.radians(128.0)
_KATEC_K0 = 0.9999
_KATEC_X0 = 400000.0
_KATEC_Y0 = 600000.0

# towgs84 Bessel(한국) -> WGS84, position-vector 방식 (PROJ와 동일)
_ARCSEC = math.pi / (180 * 3600)
_HELMERT = (-115.80, 474.99, 674.11, 1.16 * _ARCSEC, -2.31 * _ARCSEC, -1.63 * _ARCSEC, 6.43e-6)


def _meridian_arc(phi: float, a: float, e2: float) -> float:
    return a * (
        (1 - e2 / 4 - 3 * e2**2 / 64 - 5 * e2**3 / 256) * phi
        - (3 * e2 / 8 + 3 * e2**2 / 32 + 45 * e2**3 / 1024) * math.sin(2 * phi)
        + (15 * e2**2 / 256 + 45 * e2**3 / 1024) * math.sin(4 * phi)
        - (35 * e2**3 / 3072) * math.sin(6 * phi)
    )


def _geodetic_to_ecef(lat: float, lon: float, a: float, f: float) -> tuple[float, float, float]:
    e2 = 2 * f - f * f
    n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
    return (
        n * math.cos(lat) * math.cos(lon),
        n * math.cos(lat) * math.sin(lon),
        n * (1 - e2) * math.sin(lat),
    )


def _ecef_to_geodetic(x: float, y: float, z: float, a: float, f: float) -> tuple[float, float]:
    e2 = 2 * f - f * f
    lon = math.atan2(y, x)
    p = math.hypot(x, y)
    lat = math.atan2(z, p * (1 - e2))
    for _ in range(6):
        n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
        lat = math.atan2(z + e2 * n * math.sin(lat), p)
    return lat, lon


def _helmert(x: float, y: float, z: float, inverse: bool = False) -> tuple[float, float, float]:
    dx, dy, dz, rx, ry, rz, ds = _HELMERT
    if inverse:
        dx, dy, dz, rx, ry, rz, ds = -dx, -dy, -dz, -rx, -ry, -rz, -ds
    s = 1 + ds
    return (
        dx + s * (x - rz * y + ry * z),
        dy + s * (rz * x + y - rx * z),
        dz + s * (-ry * x + rx * y + z),
    )


def katec_to_wgs84(x: float, y: float) -> tuple[float, float]:
    """오피넷의 KATEC 좌표 (미터)를 WGS84 (lat, lon, 도 단위)로 변환."""
    a, f = _BESSEL_A, _BESSEL_F
    e2 = 2 * f - f * f
    ep2 = e2 / (1 - e2)
    m = _meridian_arc(_KATEC_LAT0, a, e2) + (y - _KATEC_Y0) / _KATEC_K0
    mu = m / (a * (1 - e2 / 4 - 3 * e2**2 / 64 - 5 * e2**3 / 256))
    e1 = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2))
    phi1 = (
        mu
        + (3 * e1 / 2 - 27 * e1**3 / 32) * math.sin(2 * mu)
        + (21 * e1**2 / 16 - 55 * e1**4 / 32) * math.sin(4 * mu)
        + (151 * e1**3 / 96) * math.sin(6 * mu)
        + (1097 * e1**4 / 512) * math.sin(8 * mu)
    )
    sin1, cos1, tan1 = math.sin(phi1), math.cos(phi1), math.tan(phi1)
    c1 = ep2 * cos1**2
    t1 = tan1**2
    n1 = a / math.sqrt(1 - e2 * sin1**2)
    r1 = a * (1 - e2) / (1 - e2 * sin1**2) ** 1.5
    d = (x - _KATEC_X0) / (n1 * _KATEC_K0)
    lat = phi1 - (n1 * tan1 / r1) * (
        d**2 / 2
        - (5 + 3 * t1 + 10 * c1 - 4 * c1**2 - 9 * ep2) * d**4 / 24
        + (61 + 90 * t1 + 298 * c1 + 45 * t1**2 - 252 * ep2 - 3 * c1**2) * d**6 / 720
    )
    lon = _KATEC_LON0 + (
        d
        - (1 + 2 * t1 + c1) * d**3 / 6
        + (5 - 2 * c1 + 28 * t1 - 3 * c1**2 + 8 * ep2 + 24 * t1**2) * d**5 / 120
    ) / cos1
    # Bessel -> WGS84
    ex, ey, ez = _helmert(*_geodetic_to_ecef(lat, lon, _BESSEL_A, _BESSEL_F))
    lat_w, lon_w = _ecef_to_geodetic(ex, ey, ez, _WGS84_A, _WGS84_F)
    return math.degrees(lat_w), math.degrees(lon_w)


def wgs84_to_katec(lat_deg: float, lon_deg: float) -> tuple[float, float]:
    """반대 방향 변환 (샘플 데이터 생성 및 왕복 변환 테스트용)."""
    ex, ey, ez = _helmert(
        *_geodetic_to_ecef(math.radians(lat_deg), math.radians(lon_deg), _WGS84_A, _WGS84_F),
        inverse=True,
    )
    lat, lon = _ecef_to_geodetic(ex, ey, ez, _BESSEL_A, _BESSEL_F)
    a, f = _BESSEL_A, _BESSEL_F
    e2 = 2 * f - f * f
    ep2 = e2 / (1 - e2)
    n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
    t = math.tan(lat) ** 2
    c = ep2 * math.cos(lat) ** 2
    big_a = (lon - _KATEC_LON0) * math.cos(lat)
    m = _meridian_arc(lat, a, e2)
    m0 = _meridian_arc(_KATEC_LAT0, a, e2)
    x = _KATEC_X0 + _KATEC_K0 * n * (
        big_a + (1 - t + c) * big_a**3 / 6 + (5 - 18 * t + t**2 + 72 * c - 58 * ep2) * big_a**5 / 120
    )
    y = _KATEC_Y0 + _KATEC_K0 * (
        m - m0 + n * math.tan(lat) * (
            big_a**2 / 2
            + (5 - t + 9 * c + 4 * c**2) * big_a**4 / 24
            + (61 - 58 * t + t**2 + 600 * c - 330 * ep2) * big_a**6 / 720
        )
    )
    return x, y


# ---------------------------------------------------------------------------
# 오피넷 데이터 파싱
# ---------------------------------------------------------------------------


def _to_float(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _yn(value: Any) -> bool | None:
    if value in (None, ""):
        return None
    return str(value).strip().upper() == "Y"


def _extract_oil(payload: Any) -> list[dict[str, Any]]:
    """오피넷 JSON에서 ``RESULT.OIL`` 배열을 꺼냄. 구조가 맞지 않으면 오류."""
    if not isinstance(payload, dict) or "RESULT" not in payload:
        raise CollectorError("오피넷 응답 형식이 올바르지 않습니다 (RESULT 없음). API 키를 확인하세요.")
    oil = payload["RESULT"].get("OIL", []) if isinstance(payload["RESULT"], dict) else []
    if isinstance(oil, dict):
        oil = [oil]
    if not isinstance(oil, list):
        raise CollectorError("오피넷 응답 형식이 올바르지 않습니다 (OIL이 목록이 아님).")
    return oil


def _attach_wgs84(station: Station) -> Station:
    if station.katec_x and station.katec_y:
        try:
            station.lat, station.lon = katec_to_wgs84(station.katec_x, station.katec_y)
        except (ValueError, ZeroDivisionError):
            log.warning("%s 좌표 변환 실패", station.uni_id)
    return station


def parse_low_top(rows: list[dict[str, Any]], fuel: str, area_code: str, source: str) -> list[Station]:
    """``lowTop10.do``의 행들을 ``Station``으로 변환."""
    stations: list[Station] = []
    for row in rows:
        uni_id = str(row.get("UNI_ID", "")).strip()
        if not uni_id:
            continue
        stations.append(
            _attach_wgs84(
                Station(
                    uni_id=uni_id,
                    name=str(row.get("OS_NM", "")).strip(),
                    brand=str(row.get("POLL_DIV_CD", "")).strip(),
                    address=str(row.get("VAN_ADR", "")).strip(),
                    new_address=str(row.get("NEW_ADR", "")).strip(),
                    price=_to_float(row.get("PRICE")),
                    fuel=fuel,
                    katec_x=_to_float(row.get("GIS_X_COOR")),
                    katec_y=_to_float(row.get("GIS_Y_COOR")),
                    area_code=area_code,
                    source=source,
                )
            )
        )
    return stations


def parse_around(rows: list[dict[str, Any]], fuel: str, source: str) -> list[Station]:
    """``aroundAll.do``의 행들을 ``Station``으로 변환.

    aroundAll에는 UNI_ID, 이름, 상표, 가격, 거리, 좌표만 있고 주소가 없음
    (오피넷이 주소를 주면 읽음). ``area_code``는 비워 둠: 어느 구에 속하는지 아직 모름.
    """
    return parse_low_top(rows, fuel, "", source)


def parse_detail(row: dict[str, Any], source: str) -> Station:
    """``detailById.do``의 행 하나를 ``Station``으로 변환 (모든 유종 가격 포함)."""
    prices: dict[str, float] = {}
    trade_date = ""
    for item in row.get("OIL_PRICE", []) or []:
        price = _to_float(item.get("PRICE"))
        if item.get("PRODCD") and price is not None:
            prices[str(item["PRODCD"])] = price
            trade_date = max(trade_date, f"{item.get('TRADE_DT', '')} {item.get('TRADE_TM', '')}".strip())
    return _attach_wgs84(
        Station(
            uni_id=str(row.get("UNI_ID", "")).strip(),
            name=str(row.get("OS_NM", "")).strip(),
            brand=str(row.get("POLL_DIV_CO", row.get("POLL_DIV_CD", ""))).strip(),
            address=str(row.get("VAN_ADR", "")).strip(),
            new_address=str(row.get("NEW_ADR", "")).strip(),
            katec_x=_to_float(row.get("GIS_X_COOR")),
            katec_y=_to_float(row.get("GIS_Y_COOR")),
            area_code=str(row.get("SIGUNCD", "")).strip(),
            tel=str(row.get("TEL", "")).strip(),
            lpg=_yn(row.get("LPG_YN")),
            car_wash=_yn(row.get("CAR_WASH_YN")),
            maint=_yn(row.get("MAINT_YN")),
            cvs=_yn(row.get("CVS_YN")),
            kpetro=_yn(row.get("KPETRO_YN")),
            prices=prices,
            trade_date=trade_date,
            source=source,
        )
    )


# ---------------------------------------------------------------------------
# 샘플 데이터 (mock) — 실제 API와 같은 JSON 구조
# ---------------------------------------------------------------------------

# 17개 시/도 · 230개 시/군/구의 중심 좌표 (≈ 시/군/구청, 수 km 오차 — 샘플 데이터 전용)
# (2023년 군위군의 대구 편입, 2026년 7월 인천 행정구역 개편 반영).
# 샘플 지역 코드 = 시/도 코드 + 순번. 오피넷의 실제 코드가 아님 (API 모드는 areaCode.do로 실제 코드 사용).
_MOCK_AREAS_RAW: dict[str, str] = {
    "01": "종로구 37.5735 126.9790|중구 37.5641 126.9979|용산구 37.5326 126.9905|성동구 37.5634 127.0368|"
          "광진구 37.5385 127.0823|동대문구 37.5744 127.0396|중랑구 37.6066 127.0927|성북구 37.5894 127.0167|"
          "강북구 37.6396 127.0257|도봉구 37.6688 127.0471|노원구 37.6542 127.0568|은평구 37.6027 126.9291|"
          "마포구 37.5663 126.9019|서대문구 37.5791 126.9368|양천구 37.5170 126.8664|강서구 37.5509 126.8495|"
          "구로구 37.4954 126.8874|금천구 37.4569 126.8955|영등포구 37.5264 126.8962|동작구 37.5124 126.9393|"
          "관악구 37.4784 126.9516|서초구 37.4837 127.0324|강남구 37.5172 127.0473|송파구 37.5145 127.1059|"
          "강동구 37.5301 127.1238",
    "02": "수원시 37.2636 127.0286|성남시 37.4200 127.1265|고양시 37.6584 126.8320|용인시 37.2411 127.1776|"
          "부천시 37.5034 126.7660|안산시 37.3219 126.8309|안양시 37.3943 126.9568|남양주시 37.6360 127.2165|"
          "화성시 37.1995 126.8312|평택시 36.9921 127.1129|의정부시 37.7381 127.0337|시흥시 37.3800 126.8029|"
          "파주시 37.7600 126.7800|광명시 37.4786 126.8646|김포시 37.6153 126.7156|군포시 37.3616 126.9352|"
          "광주시 37.4292 127.2550|이천시 37.2720 127.4350|양주시 37.7853 127.0458|오산시 37.1498 127.0772|"
          "구리시 37.5943 127.1296|안성시 37.0080 127.2797|포천시 37.8949 127.2003|의왕시 37.3447 126.9683|"
          "하남시 37.5393 127.2149|여주시 37.2984 127.6370|동두천시 37.9036 127.0606|과천시 37.4292 126.9876|"
          "가평군 37.8315 127.5105|양평군 37.4917 127.4876|연천군 38.0966 127.0748",
    "03": "춘천시 37.8813 127.7298|원주시 37.3422 127.9202|강릉시 37.7519 128.8761|동해시 37.5247 129.1143|"
          "태백시 37.1641 128.9856|속초시 38.2070 128.5918|삼척시 37.4500 129.1652|홍천군 37.6970 127.8888|"
          "횡성군 37.4917 127.9850|영월군 37.1837 128.4617|평창군 37.3708 128.3903|정선군 37.3807 128.6608|"
          "철원군 38.1467 127.3133|화천군 38.1062 127.7082|양구군 38.1100 127.9897|인제군 38.0697 128.1707|"
          "고성군 38.3806 128.4678|양양군 38.0754 128.6189",
    "04": "청주시 36.6424 127.4890|충주시 36.9910 127.9259|제천시 37.1326 128.1910|보은군 36.4894 127.7295|"
          "옥천군 36.3064 127.5713|영동군 36.1750 127.7834|증평군 36.7853 127.5815|진천군 36.8554 127.4356|"
          "괴산군 36.8154 127.7867|음성군 36.9403 127.6905|단양군 36.9846 128.3655",
    "05": "천안시 36.8151 127.1139|공주시 36.4465 127.1190|보령시 36.3335 126.6127|아산시 36.7898 127.0019|"
          "서산시 36.7845 126.4503|논산시 36.1870 127.0987|계룡시 36.2745 127.2487|당진시 36.8898 126.6459|"
          "금산군 36.1087 127.4881|부여군 36.2757 126.9098|서천군 36.0803 126.6919|청양군 36.4592 126.8023|"
          "홍성군 36.6012 126.6608|예산군 36.6827 126.8448|태안군 36.7456 126.2980",
    "06": "전주시 35.8242 127.1480|군산시 35.9676 126.7369|익산시 35.9483 126.9577|정읍시 35.5699 126.8559|"
          "남원시 35.4164 127.3904|김제시 35.8036 126.8809|완주군 35.9046 127.1622|진안군 35.7917 127.4249|"
          "무주군 36.0068 127.6608|장수군 35.6474 127.5212|임실군 35.6178 127.2890|순창군 35.3744 127.1375|"
          "고창군 35.4358 126.7020|부안군 35.7317 126.7330",
    "07": "목포시 34.8118 126.3922|여수시 34.7604 127.6622|순천시 34.9507 127.4872|나주시 35.0158 126.7108|"
          "광양시 34.9407 127.6959|담양군 35.3211 126.9882|곡성군 35.2820 127.2920|구례군 35.2025 127.4627|"
          "고흥군 34.6112 127.2852|보성군 34.7714 127.0800|화순군 35.0645 126.9865|장흥군 34.6817 126.9070|"
          "강진군 34.6420 126.7672|해남군 34.5734 126.5993|영암군 34.8002 126.6968|무안군 34.9904 126.4817|"
          "함평군 35.0659 126.5166|영광군 35.2772 126.5121|장성군 35.3019 126.7849|완도군 34.3110 126.7550|"
          "진도군 34.4868 126.2635|신안군 34.8335 126.3517",
    "08": "포항시 36.0190 129.3435|경주시 35.8562 129.2247|김천시 36.1398 128.1136|안동시 36.5684 128.7294|"
          "구미시 36.1195 128.3446|영주시 36.8057 128.6241|영천시 35.9733 128.9386|상주시 36.4109 128.1590|"
          "문경시 36.5865 128.1867|경산시 35.8251 128.7414|의성군 36.3527 128.6970|청송군 36.4359 129.0571|"
          "영양군 36.6667 129.1124|영덕군 36.4150 129.3654|청도군 35.6474 128.7340|고령군 35.7261 128.2629|"
          "성주군 35.9192 128.2829|칠곡군 35.9956 128.4017|예천군 36.6577 128.4529|봉화군 36.8931 128.7325|"
          "울진군 36.9930 129.4004|울릉군 37.4844 130.9058",
    "09": "창원시 35.2280 128.6811|진주시 35.1800 128.1076|통영시 34.8544 128.4332|사천시 35.0037 128.0642|"
          "김해시 35.2285 128.8894|밀양시 35.5038 128.7467|거제시 34.8806 128.6211|양산시 35.3350 129.0373|"
          "의령군 35.3222 128.2617|함안군 35.2725 128.4065|창녕군 35.5446 128.4923|고성군 34.9730 128.3223|"
          "남해군 34.8377 127.8924|하동군 35.0674 127.7513|산청군 35.4156 127.8735|함양군 35.5205 127.7252|"
          "거창군 35.6867 127.9095|합천군 35.5666 128.1658",
    "10": "중구 35.1063 129.0323|서구 35.0979 129.0243|동구 35.1293 129.0454|영도구 35.0911 129.0679|"
          "부산진구 35.1629 129.0532|동래구 35.1960 129.0937|남구 35.1365 129.0843|북구 35.1972 128.9903|"
          "해운대구 35.1631 129.1635|사하구 35.1046 128.9749|금정구 35.2428 129.0922|강서구 35.2122 128.9806|"
          "연제구 35.1762 129.0799|수영구 35.1455 129.1131|사상구 35.1526 128.9910|기장군 35.2446 129.2222",
    "11": "제주시 33.4996 126.5312|서귀포시 33.2541 126.5600",
    "14": "중구 35.8693 128.6062|동구 35.8866 128.6355|서구 35.8718 128.5592|남구 35.8460 128.5974|"
          "북구 35.8858 128.5828|수성구 35.8582 128.6306|달서구 35.8299 128.5328|달성군 35.7746 128.4314|"
          "군위군 36.2428 128.5728",
    "15": "제물포구 37.4737 126.6432|영종구 37.4920 126.4932|미추홀구 37.4635 126.6505|연수구 37.4100 126.6783|"
          "남동구 37.4470 126.7314|부평구 37.5070 126.7219|계양구 37.5372 126.7378|서해구 37.5455 126.6760|"
          "검단구 37.5980 126.6740|강화군 37.7467 126.4880|옹진군 37.2500 126.4700",
    "16": "동구 35.1460 126.9231|서구 35.1520 126.8903|남구 35.1328 126.9026|북구 35.1741 126.9120|"
          "광산구 35.1395 126.7937",
    "17": "동구 36.3120 127.4549|중구 36.3255 127.4213|서구 36.3555 127.3838|유성구 36.3623 127.3562|"
          "대덕구 36.3466 127.4156",
    "18": "중구 35.5693 129.3328|남구 35.5438 129.3301|동구 35.5049 129.4166|북구 35.5827 129.3613|"
          "울주군 35.5622 129.1258",
    "19": "세종시 36.4800 127.2890",
}
# 일부 지역의 실제 동 이름 (동 필터 시연용). 나머지 지역은 일반적인 동 이름 사용
_MOCK_DONGS: dict[str, list[str]] = {
    "0101": ["청운동", "혜화동", "사직동", "평창동"],
    "0113": ["합정동", "망원동", "상암동", "공덕동"],
    "0122": ["서초동", "반포동", "방배동", "양재동"],
    "0123": ["역삼동", "삼성동", "대치동", "논현동", "개포동"],
    "0124": ["잠실동", "가락동", "문정동", "방이동"],
    "0201": ["인계동", "영통동", "매탄동", "권선동"],
    "0202": ["정자동", "서현동", "야탑동", "수내동"],
}
_MOCK_GENERIC_DONGS = ["중앙동", "신흥동", "역전동", "남산동"]
_PHONE_PREFIX = {
    "01": "02", "02": "031", "03": "033", "04": "043", "05": "041", "06": "063", "07": "061",
    "08": "054", "09": "055", "10": "051", "11": "064", "14": "053", "15": "032", "16": "062",
    "17": "042", "18": "052", "19": "044",
}


def _build_mock_districts() -> dict[str, list[tuple[str, str, float, float, list[str]]]]:
    result: dict[str, list[tuple[str, str, float, float, list[str]]]] = {}
    for sido, raw in _MOCK_AREAS_RAW.items():
        items = []
        for i, entry in enumerate(raw.split("|"), 1):
            name, lat, lon = entry.split()
            code = f"{sido}{i:02d}"
            items.append((code, name, float(lat), float(lon), _MOCK_DONGS.get(code, _MOCK_GENERIC_DONGS)))
        result[sido] = items
    return result


# (샘플 지역 코드, 시/군/구 이름, 중심 위도, 중심 경도, 동 목록)
_MOCK_DISTRICTS = _build_mock_districts()
_MOCK_INDEX = {code: (sido, item) for sido, items in _MOCK_DISTRICTS.items() for item in items
               for code in [item[0]]}
_MOCK_BASE_PRICE = {"B027": 1650, "B034": 1920, "D047": 1540, "K015": 1010, "C004": 1300}
_MOCK_SUFFIX = ["셀프주유소", "주유소", "에너지", "오일뱅크주유소", "알뜰주유소", "제일주유소"]
_MOCK_BRANDS = ["SKE", "GSC", "HDO", "SOL", "RTE", "NHO"]
_MOCK_PER_DISTRICT = 30


def _seed(*parts: str) -> int:
    return int(hashlib.md5("|".join(parts).encode()).hexdigest()[:8], 16)


@lru_cache(maxsize=None)
def _mock_rows_cached(area_code: str) -> tuple[dict[str, Any], ...]:
    found = _MOCK_INDEX.get(area_code)
    if found is None:
        return ()
    sido, (code, gu, lat0, lon0, dongs) = found
    sido_nm = config.SIDO_CODES.get(sido, "")
    phone = _PHONE_PREFIX.get(sido, "02")
    rows = []
    used_names: set[str] = set()
    for i in range(_MOCK_PER_DISTRICT):
        s = _seed(code, str(i))
        dong = dongs[i % len(dongs)]
        name = f"{dong[:-1]}{_MOCK_SUFFIX[s % len(_MOCK_SUFFIX)]}"
        if name in used_names:
            name = f"{name} {i}호점"
        used_names.add(name)
        lat = lat0 + ((s % 2000) - 1000) / 50000
        lon = lon0 + (((s // 2000) % 2000) - 1000) / 50000
        kx, ky = wgs84_to_katec(lat, lon)
        rows.append(
            {
                "UNI_ID": f"MOCK{code}{i:02d}",
                "OS_NM": name,
                "POLL_DIV_CD": _MOCK_BRANDS[s % len(_MOCK_BRANDS)],
                "VAN_ADR": f"{sido_nm} {gu} {dong} {100 + s % 900}-{1 + s % 30}",
                "NEW_ADR": f"{sido_nm} {gu} {dong[:-1]}로 {10 + s % 200}",
                "GIS_X_COOR": round(kx, 2),
                "GIS_Y_COOR": round(ky, 2),
                "TEL": f"{phone}-{500 + s % 400}-{1000 + s % 9000}",
                "LPG_YN": "Y" if s % 5 == 0 else "N",
                "CAR_WASH_YN": "Y" if s % 2 == 0 else "N",
                "MAINT_YN": "Y" if s % 3 == 0 else "N",
                "CVS_YN": "Y" if s % 4 == 0 else "N",
                "KPETRO_YN": "Y" if s % 3 != 1 else "N",
                "SIGUNCD": code,
            }
        )
    return tuple(rows)


def _mock_station_rows(area_code: str) -> list[dict[str, Any]]:
    """샘플 지역의 데이터를 생성 (같은 입력 -> 같은 출력). 복사본이므로 자유롭게 수정 가능."""
    return [dict(r) for r in _mock_rows_cached(area_code)]


def _mock_price(uni_id: str, fuel: str) -> int:
    return _MOCK_BASE_PRICE.get(fuel, 1600) + (_seed(uni_id, fuel) % 160) - 60


def mock_sidos() -> list[District]:
    return [District(code, name, "") for code, name in config.SIDO_CODES.items()]


def mock_districts(sido_code: str) -> list[District]:
    return [District(code, gu, sido_code) for code, gu, *_ in _MOCK_DISTRICTS.get(sido_code, [])]


def mock_cheapest(area_code: str, fuel: str) -> list[Station]:
    rows = [dict(r, PRICE=_mock_price(r["UNI_ID"], fuel)) for r in _mock_station_rows(area_code)]
    rows.sort(key=lambda r: r["PRICE"])
    return parse_low_top(rows, fuel, area_code, SOURCE_MOCK)


def mock_around(x: float, y: float, radius: float, fuel: str) -> list[Station]:
    """aroundAll 흉내: 반경 내 모든 샘플 주유소 (모든 구), 주소 없음, 가격순."""
    rows = []
    for districts in _MOCK_DISTRICTS.values():
        for code, _gu, lat0, lon0, _d in districts:
            cx, cy = wgs84_to_katec(lat0, lon0)
            if math.hypot(cx - x, cy - y) > radius + 4000:  # 샘플 주유소는 중심에서 약 3 km 이내
                continue
            for r in _mock_rows_cached(code):
                dist = math.hypot(r["GIS_X_COOR"] - x, r["GIS_Y_COOR"] - y)
                if dist <= radius:
                    rows.append({
                        "UNI_ID": r["UNI_ID"], "OS_NM": r["OS_NM"], "POLL_DIV_CD": r["POLL_DIV_CD"],
                        "PRICE": _mock_price(r["UNI_ID"], fuel), "DISTANCE": round(dist, 1),
                        "GIS_X_COOR": r["GIS_X_COOR"], "GIS_Y_COOR": r["GIS_Y_COOR"],
                    })
    rows.sort(key=lambda r: r["PRICE"])
    return parse_around(rows, fuel, SOURCE_MOCK)


def mock_detail(uni_id: str) -> Station | None:
    area_code = uni_id[4:-2] if uni_id.startswith("MOCK") else ""
    today = datetime.now().strftime("%Y%m%d")
    for row in _mock_station_rows(area_code):
        if row["UNI_ID"] == uni_id:
            row = dict(row, POLL_DIV_CO=row["POLL_DIV_CD"], OIL_PRICE=[
                {"PRODCD": f, "PRICE": _mock_price(uni_id, f), "TRADE_DT": today, "TRADE_TM": "090000"}
                for f in ("B027", "B034", "D047")
            ])
            return parse_detail(row, SOURCE_MOCK)
    return None


# ---------------------------------------------------------------------------
# 지역 전체 조회
# ---------------------------------------------------------------------------


@dataclass
class SweepResult:
    """``fetch_area_full`` 결과.

    stations : 해당 구에 속하는 주유소 (조회 유종 가격 포함)
    details  : detailById로 방금 받은 상세 정보 (다음에 다시 호출하지 않도록 저장 권장)
    """

    stations: list[Station]
    details: list[Station]
    grid_points: int
    around_calls: int
    detail_calls: int
    found_in_radius: int        # 조회한 원들 안의 주유소 수 (중복 제거)
    outside_area: int           # 주소가 해당 구가 아니어서 제외된 수
    unverified: int             # detail 상한 초과 / detail 오류로 건너뛴 수
    used_fallback: bool = False  # 격자 조회를 못 해서 lowTop10 결과를 사용했으면 True


def build_grid(points: list[tuple[float, float]], spacing: float, margin: float,
               max_points: int) -> list[tuple[float, float]]:
    """``points``를 둘러싼 범위 (``margin`` 미터만큼 확장)를 덮는 격자 지점 (KATEC).

    격자가 ``max_points``를 넘으면 간격을 넓혀서 맞춤.
    """
    if not points:
        return []
    min_x = min(p[0] for p in points) - margin
    max_x = max(p[0] for p in points) + margin
    min_y = min(p[1] for p in points) - margin
    max_y = max(p[1] for p in points) + margin
    while True:
        nx = max(1, math.ceil((max_x - min_x) / spacing))
        ny = max(1, math.ceil((max_y - min_y) / spacing))
        if nx * ny <= max_points:
            break
        spacing *= 1.15
    # 각 격자 칸의 중심
    step_x, step_y = (max_x - min_x) / nx, (max_y - min_y) / ny
    return [(min_x + step_x * (i + 0.5), min_y + step_y * (j + 0.5)) for i in range(nx) for j in range(ny)]


def address_in_area(address: str, area_name: str) -> bool:
    """주소가 시/군/구 ``area_name``에 속하는지 여부.

    '중구'가 '중랑구'에 잘못 맞지 않도록 단어 단위로 비교. 전체 명칭도 허용:
    예) '세종시'는 '세종특별자치시'와 일치 (어근 2글자 이상 + 같은 접미사 시/군/구).
    """
    if not address or not area_name.strip():
        return False
    name = area_name.split()[-1]
    base, suffix = name[:-1], name[-1]
    for token in address.replace(",", " ").split():
        if token == name:
            return True
        if len(base) >= 2 and token.startswith(base) and token.endswith(suffix):
            return True
    return False


# ---------------------------------------------------------------------------
# Client API
# ---------------------------------------------------------------------------


class OpinetCollector:
    """시간 제한, 재시도, mock 대체 기능이 있는 오피넷 API 클라이언트."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = config.REQUEST_TIMEOUT,
        retries: int = config.REQUEST_RETRIES,
        use_mock: bool | None = None,
        session: requests.Session | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else config.OPINET_API_KEY
        self.base_url = (base_url or config.OPINET_BASE_URL).rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.use_mock = (not config.has_real_api_key()) if use_mock is None else use_mock
        if not self.use_mock and self.api_key == config.API_KEY_PLACEHOLDER:
            self.use_mock = True
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", "OpinetGasFinder/1.0")

    @property
    def source(self) -> str:
        """``mock`` 또는 ``api`` — processor가 샘플 데이터와 실제 데이터를 구분하는 데 사용."""
        return SOURCE_MOCK if self.use_mock else SOURCE_API

    def _get(self, endpoint: str, **params: Any) -> list[dict[str, Any]]:
        url = f"{self.base_url}/{endpoint}"
        query = {"code": self.api_key, "out": "json", **params}
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                resp = self.session.get(url, params=query, timeout=self.timeout)
                resp.raise_for_status()
                try:
                    payload = resp.json()
                except ValueError as exc:
                    raise CollectorError(
                        "오피넷이 JSON이 아닌 데이터를 반환했습니다. API 키가 잘못되었거나 만료되었을 수 있습니다."
                    ) from exc
                return _extract_oil(payload)
            except CollectorError:
                raise
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else "?"
                last_error = exc
                if isinstance(status, int) and 400 <= status < 500:
                    raise CollectorError(f"오피넷이 요청을 거부했습니다 (HTTP {status}).") from exc
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = exc
            except requests.RequestException as exc:
                last_error = exc
            if attempt < self.retries:
                wait = config.RETRY_BACKOFF * (2**attempt)
                log.warning("%s 오류 (%s), %.1f초 후 재시도", endpoint, type(last_error).__name__, wait)
                time.sleep(wait)
        if isinstance(last_error, requests.Timeout):
            raise CollectorError(f"오피넷 응답 시간 초과 ({self.retries + 1}회 시도).")
        raise CollectorError(f"오피넷에 연결할 수 없습니다: {last_error}")

    def fetch_sidos(self) -> list[District]:
        """17개 시/도 목록 (``area`` 없이 areaCode.do 호출). ``sido_code``는 비워 둠."""
        if self.use_mock:
            return mock_sidos()
        rows = self._get("areaCode.do")
        return [District(str(r["AREA_CD"]), str(r.get("AREA_NM", "")).strip(), "")
                for r in rows if r.get("AREA_CD")]

    def fetch_districts(self, sido_code: str) -> list[District]:
        """시/도의 시/군/구 목록 (2자리 코드, 예: ``01`` = 서울)."""
        if self.use_mock:
            return mock_districts(sido_code)
        rows = self._get("areaCode.do", area=sido_code)
        return [
            District(str(r["AREA_CD"]), str(r.get("AREA_NM", "")).strip(), sido_code)
            for r in rows
            if r.get("AREA_CD")
        ]

    def fetch_cheapest(self, area_code: str, fuel: str = config.DEFAULT_FUEL,
                       count: int = config.LOW_TOP_COUNT) -> list[Station]:
        """지역 (시/도 또는 시/군/구 코드)의 최저가 주유소, 가격 오름차순."""
        if fuel not in config.FUEL_TYPES:
            raise CollectorError(f"잘못된 유종 코드: {fuel}")
        if self.use_mock:
            return mock_cheapest(area_code, fuel)[:count]
        rows = self._get("lowTop10.do", prodcd=fuel, area=area_code, cnt=max(1, min(count, 20)))
        return parse_low_top(rows, fuel, area_code, SOURCE_API)

    def fetch_detail(self, uni_id: str) -> Station | None:
        """``UNI_ID``로 주유소 상세 조회. 없으면 ``None``."""
        if self.use_mock:
            return mock_detail(uni_id)
        rows = self._get("detailById.do", id=uni_id)
        return parse_detail(rows[0], SOURCE_API) if rows else None

    def fetch_around(self, x: float, y: float, radius: int = config.AROUND_RADIUS,
                     fuel: str = config.DEFAULT_FUEL) -> list[Station]:
        """KATEC 좌표 (x, y) 주변 ``radius`` 미터 안의 모든 주유소."""
        if fuel not in config.FUEL_TYPES:
            raise CollectorError(f"잘못된 유종 코드: {fuel}")
        radius = max(1, min(int(radius), 5000))
        if self.use_mock:
            return mock_around(x, y, radius, fuel)
        rows = self._get("aroundAll.do", x=f"{x:.1f}", y=f"{y:.1f}", radius=radius,
                         prodcd=fuel, sort=1)
        return parse_around(rows, fuel, SOURCE_API)

    def fetch_area_full(
        self,
        area_code: str,
        area_name: str,
        fuel: str = config.DEFAULT_FUEL,
        known_addresses: Mapping[str, str] | None = None,
        progress: Callable[[str], None] | None = None,
        radius: int = config.AROUND_RADIUS,
        max_detail_calls: int = config.MAX_DETAIL_CALLS,
    ) -> SweepResult:
        """``aroundAll.do`` 격자 조회로 구의 주유소를 전부 가져옴.

        1. ``lowTop10`` -> 주소 + 좌표가 있는 기준 주유소 => 구의 범위를 추정.
        2. 그 범위를 덮는 격자 지점마다 ``aroundAll`` 호출, UNI_ID로 중복 제거.
        3. 주소를 모르는 주유소 -> ``detailById`` (병렬, 상한 있음) 후
           주소가 ``area_name``에 속하는 주유소만 남김.

        Args:
            known_addresses: SQLite에 이미 있는 {UNI_ID: 주소} — detail을 다시 호출하지 않음.
            progress: 진행 상황 문자열을 받는 함수 (GUI 상태 표시줄에 표시).
        """
        report = progress or (lambda _msg: None)
        known = dict(known_addresses or {})

        report("1/3단계: 기준 주유소 조회 (lowTop10)…")
        seeds = self.fetch_cheapest(area_code, fuel)
        for s in seeds:
            if s.address or s.new_address:
                known.setdefault(s.uni_id, f"{s.address} {s.new_address}")
        seed_points = [(s.katec_x, s.katec_y) for s in seeds if s.katec_x and s.katec_y]
        grid = build_grid(seed_points, config.AROUND_SPACING * radius / config.AROUND_RADIUS,
                          config.AROUND_MARGIN, config.AROUND_MAX_POINTS)
        if not grid:
            log.warning("%s: 좌표가 있는 기준 주유소가 없어 lowTop10 결과를 사용", area_code)
            return SweepResult(seeds, [], 0, 0, 0, len(seeds), 0, 0, used_fallback=True)

        found: dict[str, Station] = {}
        for i, (gx, gy) in enumerate(grid, 1):
            report(f"2/3단계: aroundAll 조회 {i}/{len(grid)} · 발견 {len(found)}곳…")
            for st in self.fetch_around(gx, gy, radius, fuel):
                prev = found.get(st.uni_id)
                if prev is None or (st.price is not None and (prev.price is None or st.price < prev.price)):
                    found[st.uni_id] = st
        for s in seeds:  # 기준 주유소는 항상 포함
            found.setdefault(s.uni_id, s)

        need = [uid for uid in found if uid not in known]
        todo, unverified = need[:max_detail_calls], len(need[max_detail_calls:])
        details: list[Station] = []
        if todo:
            done = 0
            with ThreadPoolExecutor(max_workers=config.DETAIL_WORKERS) as pool:
                futures = {pool.submit(self.fetch_detail, uid): uid for uid in todo}
                for fut in as_completed(futures):
                    done += 1
                    if done % 5 == 0 or done == len(todo):
                        report(f"3/3단계: 주소 확인 {done}/{len(todo)}…")
                    try:
                        detail = fut.result()
                    except CollectorError as exc:
                        log.warning("detailById %s 오류: %s", futures[fut], exc)
                        detail = None
                    if detail is None:
                        unverified += 1
                        continue
                    details.append(detail)
                    known[detail.uni_id] = f"{detail.address} {detail.new_address}"

        stations: list[Station] = []
        outside = 0
        for uid, st in found.items():
            addr = known.get(uid)
            if addr is None:
                continue
            if not address_in_area(addr, area_name):
                outside += 1
                continue
            st.area_code = area_code
            stations.append(st)
        stations.sort(key=lambda s: (s.price is None, s.price or 0))
        log.info("%s 조회: 지점 %d개, 반경 내 %d곳, 구 내 %d곳, 구 외 %d곳, 미확인 %d곳",
                 area_name, len(grid), len(found), len(stations), outside, unverified)
        return SweepResult(stations, details, len(grid), len(grid), len(todo), len(found),
                           outside, unverified)
