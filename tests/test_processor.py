"""processor.py 테스트 (임시 SQLite DB와 샘플 데이터 사용)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collector import OpinetCollector, Station  # noqa: E402
from processor import StationRepository, haversine_km, sort_stations  # noqa: E402

AREA, FUEL, SRC = "0123", "B027", "mock"


class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "sub" / "test.db"
        self.repo = StationRepository(self.db)
        self.client = OpinetCollector(use_mock=True)
        self.stations = self.client.fetch_cheapest(AREA, FUEL)
        self.repo.replace_area_prices(AREA, FUEL, SRC, self.stations)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_persists_across_instances(self) -> None:
        reopened = StationRepository(self.db)  # 앱을 다시 연 것과 같음
        rows = reopened.query_stations(AREA, FUEL, SRC)
        self.assertEqual(len(rows), len(self.stations))
        self.assertIsNotNone(reopened.last_fetched(AREA, FUEL, SRC))

    def test_sort_by_price_both_directions(self) -> None:
        asc = [r["price"] for r in self.repo.query_stations(AREA, FUEL, SRC, sort_by="price")]
        desc = [r["price"] for r in self.repo.query_stations(AREA, FUEL, SRC, sort_by="price", descending=True)]
        self.assertEqual(asc, sorted(asc))
        self.assertEqual(desc, sorted(asc, reverse=True))

    def test_sort_by_name_and_distance(self) -> None:
        names = [r["name"] for r in self.repo.query_stations(AREA, FUEL, SRC, sort_by="name")]
        self.assertEqual(names, sorted(names, key=str.casefold))
        origin = (self.stations[3].lat, self.stations[3].lon)
        rows = self.repo.query_stations(AREA, FUEL, SRC, sort_by="distance", origin=origin)
        self.assertEqual(rows[0]["uni_id"], self.stations[3].uni_id)
        self.assertEqual(rows[0]["distance_km"], 0.0)
        dists = [r["distance_km"] for r in rows]
        self.assertEqual(dists, sorted(dists))

    def test_filter_by_dong(self) -> None:
        rows = self.repo.query_stations(AREA, FUEL, SRC, dong="역삼동")
        self.assertTrue(rows)
        self.assertTrue(all("역삼동" in r["address"] for r in rows))
        self.assertEqual(self.repo.query_stations(AREA, FUEL, SRC, dong="없는-동"), [])

    def test_sources_and_fuels_are_isolated(self) -> None:
        self.assertEqual(self.repo.query_stations(AREA, FUEL, "api"), [])
        self.assertEqual(self.repo.query_stations(AREA, "D047", SRC), [])

    def test_refresh_replaces_prices_but_keeps_station_info(self) -> None:
        keep = replace(self.stations[0], price=1234.0)
        self.repo.replace_area_prices(AREA, FUEL, SRC, [keep])
        rows = self.repo.query_stations(AREA, FUEL, SRC)
        self.assertEqual([(r["uni_id"], r["price"]) for r in rows], [(keep.uni_id, 1234.0)])
        dropped = self.repo.get_station(self.stations[1].uni_id, SRC)
        self.assertIsNotNone(dropped)  # 고정 정보는 남아 있음

    def test_detail_upsert_does_not_get_wiped_by_list_refresh(self) -> None:
        uid = self.stations[0].uni_id
        detail = self.client.fetch_detail(uid)
        assert detail is not None
        self.repo.save_detail(detail)
        self.repo.replace_area_prices(AREA, FUEL, SRC, self.stations)  # lowTop10에는 TEL이 없음
        st = self.repo.get_station(uid, SRC)
        assert st is not None
        self.assertEqual(st["tel"], detail.tel)
        self.assertEqual(st["detail_loaded"], 1)
        self.assertIn("D047", st["prices"])
        # detail에서 온 경유 가격이 지역의 휘발유 목록에 섞이지 않음
        self.assertEqual(len(self.repo.query_stations(AREA, FUEL, SRC)), len(self.stations))

    def test_districts_roundtrip(self) -> None:
        self.repo.save_districts(self.client.fetch_districts("01"), SRC)
        self.repo.save_districts(self.client.fetch_districts("01"), SRC)  # upsert, 중복 없음
        names = [d.name for d in self.repo.get_districts("01", SRC)]
        self.assertEqual(len(names), len(set(names)))
        self.assertIn("강남구", names)

    def test_station_without_coords(self) -> None:
        st = Station(uni_id="X1", name="No coords", brand="ETC", address="서울 강남구", price=1500.0,
                     area_code=AREA, source=SRC)
        self.repo.replace_area_prices(AREA, FUEL, SRC, [st, *self.stations])
        rows = self.repo.query_stations(AREA, FUEL, SRC, sort_by="distance")
        self.assertEqual(rows[-1]["uni_id"], "X1")
        self.assertIsNone(rows[-1]["distance_km"])

    def test_known_addresses(self) -> None:
        known = self.repo.known_addresses(SRC)
        self.assertEqual(set(known), {s.uni_id for s in self.stations})
        self.assertIn("강남구", known[self.stations[0].uni_id])
        self.assertEqual(self.repo.known_addresses("api"), {})

    def test_full_scan_result_persists(self) -> None:
        res = self.client.fetch_area_full(AREA, "강남구", known_addresses=self.repo.known_addresses(SRC))
        for d in res.details:
            self.repo.save_detail(d)
        self.repo.replace_area_prices(AREA, FUEL, SRC, res.stations)
        rows = self.repo.query_stations(AREA, FUEL, SRC)
        self.assertEqual(len(rows), 30)
        self.assertTrue(all(r["address"] for r in rows))  # 동 필터에 쓸 주소가 모두 있음

    def test_memory_db(self) -> None:
        repo = StationRepository(":memory:")
        repo.replace_area_prices(AREA, FUEL, SRC, self.stations)
        self.assertEqual(len(repo.query_stations(AREA, FUEL, SRC)), len(self.stations))


class HelperTests(unittest.TestCase):
    def test_haversine(self) -> None:
        # 서울시청 -> 부산시청 ≈ 325 km
        self.assertAlmostEqual(haversine_km(37.5665, 126.9780, 35.1796, 129.0756), 325, delta=5)

    def test_sort_rejects_unknown_key(self) -> None:
        with self.assertRaises(ValueError):
            sort_stations([], "rating")  # type: ignore[arg-type]

    def test_none_values_last_in_both_directions(self) -> None:
        rows = [{"price": None}, {"price": 2.0}, {"price": 1.0}]
        self.assertEqual([r["price"] for r in sort_stations(rows, "price")], [1.0, 2.0, None])
        self.assertEqual([r["price"] for r in sort_stations(rows, "price", True)], [2.0, 1.0, None])


if __name__ == "__main__":
    unittest.main()
