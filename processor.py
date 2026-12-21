"""SQLite 로컬 저장소 및 주유소 데이터 처리 (필터링 / 정렬).

테이블:
    districts  : 시/도별 시/군/구 (오피넷 지역 코드)
    stations   : 주유소의 고정 정보 (이름, 주소, 좌표, 부가시설 등)
    prices     : (주유소, 유종)별 가격
    fetch_log  : (지역, 유종)별 마지막 새로고침 시각

모든 테이블에 ``source`` 열 (``api`` / ``mock``)이 있어 샘플 데이터와 실제 데이터가 섞이지 않음.
데이터는 실행 간에 유지되며, 새로고침에 실패해도 아무것도 지워지지 않음.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Literal

import config
from collector import District, Station

log = logging.getLogger(__name__)

SortKey = Literal["price", "name", "distance"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS districts (
    area_code  TEXT NOT NULL,
    source     TEXT NOT NULL,
    sido_code  TEXT NOT NULL,
    name       TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (area_code, source)
);
CREATE TABLE IF NOT EXISTS stations (
    uni_id      TEXT NOT NULL,
    source      TEXT NOT NULL,
    name        TEXT NOT NULL,
    brand       TEXT,
    address     TEXT,
    new_address TEXT,
    tel         TEXT,
    katec_x     REAL,
    katec_y     REAL,
    lat         REAL,
    lon         REAL,
    area_code   TEXT,
    lpg         INTEGER,
    car_wash    INTEGER,
    maint       INTEGER,
    cvs         INTEGER,
    kpetro      INTEGER,
    detail_loaded INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (uni_id, source)
);
CREATE TABLE IF NOT EXISTS prices (
    uni_id     TEXT NOT NULL,
    source     TEXT NOT NULL,
    fuel       TEXT NOT NULL,
    price      REAL NOT NULL,
    area_code  TEXT,            -- 조회에 사용한 지역 (lowTop10); detail에서 온 경우 NULL
    trade_date TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (uni_id, source, fuel)
);
CREATE TABLE IF NOT EXISTS fetch_log (
    area_code  TEXT NOT NULL,
    source     TEXT NOT NULL,
    fuel       TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (area_code, source, fuel)
);
CREATE INDEX IF NOT EXISTS idx_stations_area ON stations(area_code, source);
CREATE INDEX IF NOT EXISTS idx_prices_area ON prices(area_code, source, fuel);
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _bool_to_int(value: bool | None) -> int | None:
    return None if value is None else int(value)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """두 WGS84 지점 사이의 직선 거리 (km)."""
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def centroid(rows: Iterable[dict[str, Any]]) -> tuple[float, float] | None:
    """좌표가 있는 주유소들의 평균 중심 (lat, lon)."""
    pts = [(r["lat"], r["lon"]) for r in rows if r.get("lat") is not None and r.get("lon") is not None]
    if not pts:
        return None
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


class StationRepository:
    """주유소용 SQLite 저장소. 여러 번 열어도 안전함 (작업마다 연결 하나)."""

    def __init__(self, db_path: Path | str = config.DB_PATH) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._memory_conn: sqlite3.Connection | None = None
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self.db_path == ":memory:":
            # 연결 하나만 사용. 그렇지 않으면 메모리 DB가 연결을 닫을 때마다 사라짐
            if self._memory_conn is None:
                self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._memory_conn.row_factory = sqlite3.Row
            conn = self._memory_conn
        else:
            conn = sqlite3.connect(self.db_path, timeout=10)
            conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            if conn is not self._memory_conn:
                conn.close()

    # ------------------------------------------------------------------ 쓰기

    def save_districts(self, districts: Iterable[District], source: str) -> int:
        """시/군/구 목록을 upsert. 기록한 행 수를 반환."""
        now = _now()
        rows = [(d.area_code, source, d.sido_code, d.name, now) for d in districts]
        with self._connect() as conn:
            conn.executemany(
                """INSERT INTO districts (area_code, source, sido_code, name, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(area_code, source) DO UPDATE SET
                       sido_code = excluded.sido_code, name = excluded.name,
                       updated_at = excluded.updated_at""",
                rows,
            )
        return len(rows)

    def _upsert_station(self, conn: sqlite3.Connection, s: Station, now: str, detail: bool) -> None:
        # COALESCE/NULLIF: lowTop10의 빈 값이 이미 있는 상세 정보를 덮어쓰지 않도록
        conn.execute(
            """INSERT INTO stations (uni_id, source, name, brand, address, new_address, tel,
                   katec_x, katec_y, lat, lon, area_code, lpg, car_wash, maint, cvs, kpetro,
                   detail_loaded, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(uni_id, source) DO UPDATE SET
                   name        = COALESCE(NULLIF(excluded.name, ''), stations.name),
                   brand       = COALESCE(NULLIF(excluded.brand, ''), stations.brand),
                   address     = COALESCE(NULLIF(excluded.address, ''), stations.address),
                   new_address = COALESCE(NULLIF(excluded.new_address, ''), stations.new_address),
                   tel         = COALESCE(NULLIF(excluded.tel, ''), stations.tel),
                   katec_x     = COALESCE(excluded.katec_x, stations.katec_x),
                   katec_y     = COALESCE(excluded.katec_y, stations.katec_y),
                   lat         = COALESCE(excluded.lat, stations.lat),
                   lon         = COALESCE(excluded.lon, stations.lon),
                   area_code   = COALESCE(NULLIF(stations.area_code, ''), excluded.area_code),
                   lpg         = COALESCE(excluded.lpg, stations.lpg),
                   car_wash    = COALESCE(excluded.car_wash, stations.car_wash),
                   maint       = COALESCE(excluded.maint, stations.maint),
                   cvs         = COALESCE(excluded.cvs, stations.cvs),
                   kpetro      = COALESCE(excluded.kpetro, stations.kpetro),
                   detail_loaded = MAX(stations.detail_loaded, excluded.detail_loaded),
                   updated_at  = excluded.updated_at""",
            (
                s.uni_id, s.source, s.name, s.brand, s.address, s.new_address, s.tel,
                s.katec_x, s.katec_y, s.lat, s.lon, s.area_code,
                _bool_to_int(s.lpg), _bool_to_int(s.car_wash), _bool_to_int(s.maint),
                _bool_to_int(s.cvs), _bool_to_int(s.kpetro), int(detail), now,
            ),
        )

    def replace_area_prices(self, area_code: str, fuel: str, source: str,
                            stations: Iterable[Station]) -> int:
        """(지역, 유종) 하나의 새로고침 결과를 트랜잭션 하나로 저장.

        해당 지역의 기존 가격은 새 목록으로 교체되고 (순위에서 빠진 주유소의 옛 가격은
        더 이상 표시되지 않음), 주유소의 고정 정보는 그대로 유지됨.
        """
        now = _now()
        items = list(stations)
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM prices WHERE area_code = ? AND fuel = ? AND source = ?",
                (area_code, fuel, source),
            )
            for s in items:
                if s.price is None:
                    continue
                self._upsert_station(conn, s, now, detail=False)
                conn.execute(
                    """INSERT INTO prices (uni_id, source, fuel, price, area_code, trade_date, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(uni_id, source, fuel) DO UPDATE SET
                           price = excluded.price, area_code = excluded.area_code,
                           trade_date = excluded.trade_date, updated_at = excluded.updated_at""",
                    (s.uni_id, source, fuel, s.price, area_code, s.trade_date, now),
                )
            conn.execute(
                """INSERT INTO fetch_log (area_code, source, fuel, fetched_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(area_code, source, fuel) DO UPDATE SET fetched_at = excluded.fetched_at""",
                (area_code, source, fuel, now),
            )
        return len(items)

    def save_detail(self, station: Station) -> None:
        """상세 정보 + 모든 유종 가격을 upsert (가격의 area_code는 바꾸지 않음)."""
        now = _now()
        with self._connect() as conn:
            self._upsert_station(conn, station, now, detail=True)
            for fuel, price in station.prices.items():
                conn.execute(
                    """INSERT INTO prices (uni_id, source, fuel, price, area_code, trade_date, updated_at)
                       VALUES (?, ?, ?, ?, NULL, ?, ?)
                       ON CONFLICT(uni_id, source, fuel) DO UPDATE SET
                           price = excluded.price, trade_date = excluded.trade_date,
                           updated_at = excluded.updated_at""",
                    (station.uni_id, station.source, fuel, price, station.trade_date, now),
                )

    # ------------------------------------------------------------------ 읽기

    def get_districts(self, sido_code: str, source: str) -> list[District]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT area_code, name, sido_code FROM districts WHERE sido_code = ? AND source = ? "
                "ORDER BY name",
                (sido_code, source),
            ).fetchall()
        return [District(r["area_code"], r["name"], r["sido_code"]) for r in rows]

    def known_addresses(self, source: str) -> dict[str, str]:
        """주소를 이미 아는 주유소의 {UNI_ID: "지번 도로명"} — aroundAll 조회 시 detail 재호출을 피하기 위함."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT uni_id, COALESCE(address, '') AS a, COALESCE(new_address, '') AS n "
                "FROM stations WHERE source = ? AND (COALESCE(address, '') <> '' "
                "OR COALESCE(new_address, '') <> '')",
                (source,),
            ).fetchall()
        return {r["uni_id"]: f"{r['a']} {r['n']}".strip() for r in rows}

    def last_fetched(self, area_code: str, fuel: str, source: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT fetched_at FROM fetch_log WHERE area_code = ? AND fuel = ? AND source = ?",
                (area_code, fuel, source),
            ).fetchone()
        return row["fetched_at"] if row else None

    def query_stations(
        self,
        area_code: str,
        fuel: str,
        source: str,
        dong: str = "",
        sort_by: SortKey = "price",
        descending: bool = False,
        origin: tuple[float, float] | None = None,
    ) -> list[dict[str, Any]]:
        """한 지역의 주유소 조회.

        Args:
            area_code: 새로고침에 사용한 시/군/구 (또는 시/도) 코드.
            fuel: 유종 코드 (B027, D047...).
            source: ``api`` 또는 ``mock``.
            dong: 주소나 주유소 이름에 포함된 동 이름 / 키워드로 필터 (대소문자 무시).
            sort_by: ``price`` | ``name`` | ``distance``.
            descending: 정렬 순서를 뒤집음.
            origin: 거리 계산 기준 (lat, lon); 기본값은 결과들의 중심.

        Returns:
            dict 목록. 각 dict에 ``distance_km`` 키가 추가됨 (``None``일 수 있음).
        """
        sql = """
            SELECT s.*, p.price, p.fuel, p.trade_date, p.updated_at AS price_updated_at
            FROM prices p JOIN stations s ON s.uni_id = p.uni_id AND s.source = p.source
            WHERE p.area_code = ? AND p.fuel = ? AND p.source = ?
        """
        params: list[Any] = [area_code, fuel, source]
        keyword = dong.strip()
        if keyword:
            sql += " AND (s.address LIKE ? OR s.new_address LIKE ? OR s.name LIKE ?)"
            params += [f"%{keyword}%"] * 3
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

        ref = origin or centroid(rows)
        for r in rows:
            if ref and r.get("lat") is not None and r.get("lon") is not None:
                r["distance_km"] = round(haversine_km(ref[0], ref[1], r["lat"], r["lon"]), 2)
            else:
                r["distance_km"] = None
        return sort_stations(rows, sort_by, descending)

    def get_station(self, uni_id: str, source: str) -> dict[str, Any] | None:
        """주유소 하나의 정보와 ``prices`` = {유종 코드: 가격}."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM stations WHERE uni_id = ? AND source = ?", (uni_id, source)
            ).fetchone()
            if row is None:
                return None
            prices = conn.execute(
                "SELECT fuel, price, trade_date FROM prices WHERE uni_id = ? AND source = ?",
                (uni_id, source),
            ).fetchall()
        result = dict(row)
        result["prices"] = {p["fuel"]: p["price"] for p in prices}
        result["trade_date"] = max((p["trade_date"] or "" for p in prices), default="")
        return result


def sort_stations(rows: list[dict[str, Any]], sort_by: SortKey = "price",
                  descending: bool = False) -> list[dict[str, Any]]:
    """목록 정렬. 값이 없는 항목(None)은 오름차순/내림차순 모두 맨 뒤에 둠."""
    if sort_by not in ("price", "name", "distance"):
        raise ValueError(f"잘못된 sort_by 값: {sort_by}")
    field = {"price": "price", "name": "name", "distance": "distance_km"}[sort_by]
    present = [r for r in rows if r.get(field) is not None]
    missing = [r for r in rows if r.get(field) is None]

    def key(r: dict[str, Any]) -> Any:
        return r[field].casefold() if isinstance(r[field], str) else r[field]

    present.sort(key=key, reverse=descending)
    return present + missing
