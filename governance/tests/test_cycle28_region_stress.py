"""28사이클: 동명 기초지자체 격리(region_matches) 회귀 + 지역 스트레스 20문항 + 위키 볼트 법령 격리."""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import serve, wiki_vault  # noqa: E402

STRESS = ROOT / "governance" / "eval" / "autorag_region_stress_20.json"
_HAS_LOCAL = (ROOT / serve.DEFAULT_CANONICAL_ROOT).is_dir() and (ROOT / serve.DEFAULT_VERSIONS_DIR / "ACTIVE").is_file()


class HomonymRegionTest(unittest.TestCase):
    def test_province_qualified_query_rejects_bare_homonym_item(self) -> None:
        for q, item in [
            ("부산광역시 중구", "중구"), ("경상남도 고성군", "고성군"), ("강원특별자치도 고성군", "고성군"),
            ("인천광역시 서구", "서구"), ("서울특별시 강서구", "강서구"), ("대구광역시 북구", "북구"),
        ]:
            self.assertFalse(serve.region_matches(q, item), (q, item))

    def test_bare_homonym_query_matches_nothing(self) -> None:
        for q, item in [("중구", "부산광역시 중구"), ("고성군", "경상남도 고성군"), ("중구", "중구")]:
            self.assertFalse(serve.region_matches(q, item), (q, item))

    def test_cross_province_homonyms_blocked(self) -> None:
        provs = ["서울특별시", "부산광역시", "대구광역시", "인천광역시", "대전광역시", "울산광역시"]
        for a in provs:
            for b in provs:
                self.assertEqual(serve.region_matches(f"{a} 중구", f"{b} 중구"), a == b, (a, b))
        self.assertFalse(serve.region_matches("광주광역시 서구", "경기도 광주시"))
        self.assertFalse(serve.region_matches("경기도 광주시", "광주광역시"))
        self.assertTrue(serve.region_matches("경기도 광주시", "경기도 광주시"))

    def test_unique_localities_still_match(self) -> None:
        self.assertTrue(serve.region_matches("경기도 수원시", "수원시"))
        self.assertTrue(serve.region_matches("경기도", "경기도 수원시"))
        self.assertTrue(serve.region_matches("경기도 수원시", "경기도"))
        self.assertFalse(serve.region_matches("경기도", "충청남도 천안시"))


class WikiVaultLawOnlyTest(unittest.TestCase):
    def test_range_and_catalog_are_law_only(self) -> None:
        view = [
            {"unit_key": "LAW:000001/제2조/제1호", "state": "checked", "tag_id": "a"},
            {"unit_key": "LAW:0000010/제2조", "state": "checked", "tag_id": "b"},
            {"unit_key": "ORDIN:000001/제2조/제1호", "state": "checked", "tag_id": "c"},
        ]
        ledger = [
            {"unit_key": "LAW:000001/제2조/제1호", "law_name": "가법"},
            {"unit_key": "ORDIN:000001/제2조/제1호", "law_name": "부산광역시 중구 가 조례"},
        ]
        src = wiki_vault._TagSource("governance", view=view, ledger=ledger)
        self.assertEqual(set(src.law_catalog()), {"LAW:000001"})
        self.assertEqual([r["tag_id"] for r in src.tags_for("LAW:000001")], ["a"])
        self.assertNotIn("ORDIN:000001", set(src.tag_counts()))


if __name__ == "__main__":
    unittest.main()
