"""collector.py 테스트 — 네트워크나 API 키가 필요 없음 (가짜 세션 사용)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import collector  # noqa: E402
from collector import CollectorError, OpinetCollector  # noqa: E402

LOW_TOP_FIXTURE = {
    "RESULT": {
        "OIL": [
            {"UNI_ID": "A0001", "PRICE": "1,599", "POLL_DIV_CD": "SKE", "OS_NM": "역삼셀프주유소",
             "VAN_ADR": "서울 강남구 역삼동 1-1", "NEW_ADR": "서울 강남구 테헤란로 1",
             "GIS_X_COOR": "314681.8", "GIS_Y_COOR": "544837.0"},
            {"UNI_ID": "A0002", "PRICE": 1620, "POLL_DIV_CD": "GSC", "OS_NM": "대치주유소",
             "VAN_ADR": "서울 강남구 대치동 2-2", "NEW_ADR": "", "GIS_X_COOR": "", "GIS_Y_COOR": ""},
            {"UNI_ID": "", "PRICE": 1500, "OS_NM": "UNI_ID가 없어 건너뜀"},
        ]
    }
}
DETAIL_FIXTURE = {
    "RESULT": {
        "OIL": [{
            "UNI_ID": "A0001", "POLL_DIV_CO": "SKE", "OS_NM": "역삼셀프주유소",
            "VAN_ADR": "서울 강남구 역삼동 1-1", "NEW_ADR": "서울 강남구 테헤란로 1",
            "TEL": "02-000-0000", "SIGUNCD": "0123", "LPG_YN": "N", "MAINT_YN": "Y",
            "CAR_WASH_YN": "Y", "CVS_YN": "N", "KPETRO_YN": "Y",
            "GIS_X_COOR": "314681.8", "GIS_Y_COOR": "544837.0",
            "OIL_PRICE": [
                {"PRODCD": "B027", "PRICE": "1599", "TRADE_DT": "20261220", "TRADE_TM": "101500"},
                {"PRODCD": "D047", "PRICE": "1499", "TRADE_DT": "20261221", "TRADE_TM": "080000"},
            ],
        }]
    }
}


class FakeResponse:
    def __init__(self, payload: Any = None, status: int = 200, text_only: bool = False) -> None:
        self.payload, self.status_code, self.text_only = payload, status, text_only

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)  # type: ignore[arg-type]

    def json(self) -> Any:
        if self.text_only:
            raise ValueError("not json")
        return self.payload


class FakeSession:
    """설정한 응답/예외를 차례로 반환하고 호출 인자를 기록."""

    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, params: dict[str, Any], timeout: float) -> FakeResponse:
        self.calls.append((url, params))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def real_client(*responses: Any, retries: int = 2) -> tuple[OpinetCollector, FakeSession]:
    session = FakeSession(*responses)
    client = OpinetCollector(api_key="TESTKEY", base_url="http://example.test/api",
                             retries=retries, use_mock=False, session=session)  # type: ignore[arg-type]
    return client, session


class CoordinateTests(unittest.TestCase):
    def test_round_trip_is_sub_metre(self) -> None:
        for lat, lon in [(37.5665, 126.9780), (35.1796, 129.0756), (33.4996, 126.5312)]:
            x, y = collector.wgs84_to_katec(lat, lon)
            lat2, lon2 = collector.katec_to_wgs84(x, y)
            self.assertAlmostEqual(lat, lat2, places=5)
            self.assertAlmostEqual(lon, lon2, places=5)

    def test_seoul_city_hall_matches_reference(self) -> None:
        # 서울시청의 KATEC 참고값 ≈ (309947, 552092)
        x, y = collector.wgs84_to_katec(37.5665, 126.9780)
        self.assertLess(abs(x - 309947), 300)
        self.assertLess(abs(y - 552092), 300)


class ApiTests(unittest.TestCase):
    def test_fetch_cheapest_parses_and_sends_params(self) -> None:
        client, session = real_client(FakeResponse(LOW_TOP_FIXTURE))
        stations = client.fetch_cheapest("0123", "B027", count=50)
        self.assertEqual([s.uni_id for s in stations], ["A0001", "A0002"])
        self.assertEqual(stations[0].price, 1599.0)
        self.assertIsNotNone(stations[0].lat)
        self.assertTrue(37 < stations[0].lat < 38 and 126.5 < stations[0].lon < 127.5)
        self.assertIsNone(stations[1].lat)  # 좌표 없음 -> None, 오류 아님
        url, params = session.calls[0]
        self.assertTrue(url.endswith("/lowTop10.do"))
        self.assertEqual(params["cnt"], 20)  # 20으로 제한됨
        self.assertEqual(params["code"], "TESTKEY")
        self.assertEqual(params["out"], "json")

    def test_fetch_detail_parses_prices_and_flags(self) -> None:
        client, _ = real_client(FakeResponse(DETAIL_FIXTURE))
        st = client.fetch_detail("A0001")
        assert st is not None
        self.assertEqual(st.tel, "02-000-0000")
        self.assertEqual(st.prices, {"B027": 1599.0, "D047": 1499.0})
        self.assertTrue(st.car_wash)
        self.assertFalse(st.lpg)
        self.assertEqual(st.trade_date, "20261221 080000")

    def test_fetch_detail_empty_returns_none(self) -> None:
        client, _ = real_client(FakeResponse({"RESULT": {"OIL": []}}))
        self.assertIsNone(client.fetch_detail("NOPE"))

    def test_fetch_districts(self) -> None:
        payload = {"RESULT": {"OIL": [{"AREA_CD": "0123", "AREA_NM": "강남구"}]}}
        client, _ = real_client(FakeResponse(payload))
        districts = client.fetch_districts("01")
        self.assertEqual((districts[0].area_code, districts[0].name), ("0123", "강남구"))

    @mock.patch("collector.time.sleep")
    def test_retries_then_succeeds(self, sleep: mock.Mock) -> None:
        client, session = real_client(requests.Timeout(), requests.ConnectionError(),
                                      FakeResponse(LOW_TOP_FIXTURE))
        self.assertEqual(len(client.fetch_cheapest("0123")), 2)
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(sleep.call_count, 2)

    @mock.patch("collector.time.sleep")
    def test_timeout_exhausted_raises(self, _sleep: mock.Mock) -> None:
        client, _ = real_client(requests.Timeout(), requests.Timeout(), requests.Timeout())
        with self.assertRaisesRegex(CollectorError, "시간 초과"):
            client.fetch_cheapest("0123")

    def test_client_error_is_not_retried(self) -> None:
        client, session = real_client(FakeResponse(status=401))
        with self.assertRaisesRegex(CollectorError, "401"):
            client.fetch_cheapest("0123")
        self.assertEqual(len(session.calls), 1)

    def test_non_json_means_bad_key(self) -> None:
        client, _ = real_client(FakeResponse(text_only=True))
        with self.assertRaisesRegex(CollectorError, "API 키"):
            client.fetch_cheapest("0123")

    def test_invalid_fuel(self) -> None:
        client, _ = real_client()
        with self.assertRaises(CollectorError):
            client.fetch_cheapest("0123", "XXXX")


class MockModeTests(unittest.TestCase):
    def test_placeholder_key_forces_mock(self) -> None:
        client = OpinetCollector(api_key="YOUR_OPINET_API_KEY", use_mock=False)
        self.assertTrue(client.use_mock)
        self.assertEqual(client.source, "mock")

    def test_mock_data_is_sorted_and_stable(self) -> None:
        client = OpinetCollector(use_mock=True)
        a = client.fetch_cheapest("0123", "B027")
        b = client.fetch_cheapest("0123", "B027")
        self.assertEqual([s.to_dict() for s in a], [s.to_dict() for s in b])
        prices = [s.price for s in a]
        self.assertEqual(prices, sorted(prices))
        self.assertTrue(all(s.source == "mock" and s.lat for s in a))

    def test_mock_detail_and_districts(self) -> None:
        client = OpinetCollector(use_mock=True)
        self.assertIn("강남구", [d.name for d in client.fetch_districts("01")])
        first = client.fetch_cheapest("0123")[0]
        detail = client.fetch_detail(first.uni_id)
        assert detail is not None
        self.assertEqual(detail.prices["B027"], first.price)
        self.assertTrue(detail.tel)
        self.assertEqual(client.fetch_districts("99"), [])


class NationwideMockTests(unittest.TestCase):
    def test_all_17_provinces_and_230_districts(self) -> None:
        client = OpinetCollector(use_mock=True)
        sidos = client.fetch_sidos()
        self.assertEqual(len(sidos), 17)
        total, codes = 0, set()
        for sido in sidos:
            districts = client.fetch_districts(sido.area_code)
            self.assertTrue(districts, sido.name)
            total += len(districts)
            codes.update(d.area_code for d in districts)
        self.assertEqual(total, 230)
        self.assertEqual(len(codes), 230)  # 코드 중복 없음

    def test_centres_inside_korea_and_inside_their_province(self) -> None:
        for sido, items in collector._MOCK_DISTRICTS.items():
            for code, name, lat, lon, _ in items:
                self.assertTrue(33.0 < lat < 38.7 and 124.5 < lon < 131.0, (code, name))
        # 교차 확인: 중심이 올바른 위치에 있는지
        by_name = {(s, i[1]): i for s, items in collector._MOCK_DISTRICTS.items() for i in items}
        self.assertLess(by_name[("11", "서귀포시")][2], by_name[("11", "제주시")][2])
        self.assertGreater(by_name[("08", "울릉군")][3], 130.5)
        self.assertGreater(by_name[("10", "해운대구")][3], by_name[("10", "사상구")][3])

    def test_every_district_has_stations_and_full_scan_works(self) -> None:
        client = OpinetCollector(use_mock=True)
        for sido, name in [("19", "세종시"), ("11", "서귀포시"), ("10", "중구"), ("03", "고성군"),
                           ("09", "고성군"), ("15", "영종구")]:
            code = next(d.area_code for d in client.fetch_districts(sido) if d.name == name)
            res = client.fetch_area_full(code, name)
            self.assertEqual(len(res.stations), 30, (sido, name))
            self.assertTrue(all(s.uni_id.startswith(f"MOCK{code}") for s in res.stations))

    def test_phone_prefix_matches_region(self) -> None:
        client = OpinetCollector(use_mock=True)
        busan = client.fetch_districts("10")[0].area_code
        detail = client.fetch_detail(client.fetch_cheapest(busan)[0].uni_id)
        assert detail is not None
        self.assertTrue(detail.tel.startswith("051-"))


class SweepTests(unittest.TestCase):
    def test_build_grid_covers_bbox_and_respects_cap(self) -> None:
        pts = [(300000.0, 540000.0), (310000.0, 550000.0)]
        grid = collector.build_grid(pts, spacing=7000, margin=1500, max_points=30)
        self.assertEqual(len(grid), 4)  # 13 km x 13 km / 7 km -> 2 x 2
        xs, ys = [g[0] for g in grid], [g[1] for g in grid]
        self.assertTrue(min(xs) > 298500 and max(xs) < 311500 and min(ys) > 538500)
        self.assertLessEqual(len(collector.build_grid(pts, 500, 0, 10)), 10)
        self.assertEqual(collector.build_grid([], 7000, 1500, 30), [])
        self.assertEqual(len(collector.build_grid([(1.0, 1.0)], 7000, 1500, 30)), 1)

    def test_address_in_area_matches_whole_word(self) -> None:
        self.assertTrue(collector.address_in_area("서울특별시 강남구 역삼동 1", "강남구"))
        self.assertFalse(collector.address_in_area("서울 서초구 서초동", "강남구"))
        self.assertFalse(collector.address_in_area("부산 해운대구", "운대구"))
        self.assertFalse(collector.address_in_area("", "강남구"))
        self.assertFalse(collector.address_in_area("서울 중랑구 면목동", "중구"))
        self.assertTrue(collector.address_in_area("세종특별자치시 보람동 1", "세종시"))
        self.assertTrue(collector.address_in_area("서울 강남구 역삼동", "서울 강남구"))

    def test_mock_full_scan_finds_more_than_low_top_and_filters_neighbours(self) -> None:
        client = OpinetCollector(use_mock=True)
        low = client.fetch_cheapest("0123")
        res = client.fetch_area_full("0123", "강남구")
        self.assertEqual(len(low), 20)
        self.assertEqual(len(res.stations), 30)   # 강남구 샘플 주유소 전부
        self.assertGreater(res.outside_area, 0)    # 서초구/송파구 주유소는 제외됨
        self.assertTrue(all(s.uni_id.startswith("MOCK0123") for s in res.stations))
        self.assertTrue(all(s.area_code == "0123" for s in res.stations))
        prices = [s.price for s in res.stations]
        self.assertEqual(prices, sorted(prices))

    def test_known_addresses_skip_detail_calls(self) -> None:
        client = OpinetCollector(use_mock=True)
        first = client.fetch_area_full("0123", "강남구")
        known = {d.uni_id: f"{d.address} {d.new_address}" for d in first.details}
        with mock.patch.object(client, "fetch_detail", wraps=client.fetch_detail) as spy:
            second = client.fetch_area_full("0123", "강남구", known_addresses=known)
        spy.assert_not_called()
        self.assertEqual(len(second.stations), 30)

    def test_detail_cap_marks_unverified(self) -> None:
        client = OpinetCollector(use_mock=True)
        res = client.fetch_area_full("0123", "강남구", max_detail_calls=5)
        self.assertEqual(res.detail_calls, 5)
        self.assertGreater(res.unverified, 0)
        self.assertGreaterEqual(len(res.stations), 20)  # 최소한 기준 주유소는 남음

    def test_fetch_around_sends_params(self) -> None:
        payload = {"RESULT": {"OIL": [{"UNI_ID": "Z1", "PRICE": "1600", "OS_NM": "Z", "POLL_DIV_CD": "SOL",
                                        "DISTANCE": "120.5", "GIS_X_COOR": "314681.8",
                                        "GIS_Y_COOR": "544837.0"}]}}
        client, session = real_client(FakeResponse(payload))
        stations = client.fetch_around(314681.8, 544837.0, radius=9999, fuel="D047")
        self.assertEqual(stations[0].uni_id, "Z1")
        self.assertEqual(stations[0].address, "")
        url, params = session.calls[0]
        self.assertTrue(url.endswith("/aroundAll.do"))
        self.assertEqual((params["radius"], params["prodcd"], params["sort"]), (5000, "D047", 1))

    def test_no_seed_coordinates_falls_back(self) -> None:
        payload = {"RESULT": {"OIL": [{"UNI_ID": "A", "PRICE": "1500", "OS_NM": "A", "VAN_ADR": "서울 강남구"}]}}
        client, session = real_client(FakeResponse(payload))
        res = client.fetch_area_full("0123", "강남구")
        self.assertTrue(res.used_fallback)
        self.assertEqual(len(res.stations), 1)
        self.assertEqual(len(session.calls), 1)


if __name__ == "__main__":
    unittest.main()
