"""33사이클: 광역+기초 공식 소속 검증(fail-closed) 회귀."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import serve  # noqa: E402


class MetroBasicHierarchyTest(unittest.TestCase):
    def test_invalid_combos_rejected(self) -> None:
        bad_pairs = [
            ("경북 태백시", "태백시"),
            ("경상북도 태백시", "강원특별자치도 태백시"),
            ("경북태백시", "태백시"),
            ("경북 태백", "태백시"),
            ("서울 수원시", "수원시"),
            ("서울특별시 수원시", "경기도 수원시"),
            ("서울수원시", "수원시"),
            ("서울 수원시", "서울특별시"),
            ("전남 고창군", "전북특별자치도 고창군"),
            ("경북 고성군", "강원특별자치도 고성군"),
            ("경북 고성군", "경상남도 고성군"),
            ("대구 강서구", "부산광역시 강서구"),
            ("인천 강서구", "서울특별시 강서구"),
            ("전남 중구", "부산광역시 중구"),
            ("경북 군위군", "대구광역시 군위군"),
            ("광주광역시 광양시", "전남광주통합특별시 광양시"),
            ("전남광주통합특별시 태백시", "태백시"),
            ("전남광주통합특별시 중구", "서울특별시 중구"),
            ("세종시 수원시", "경기도 수원시"),
            ("경기도 수원시 분당구", "경기도 수원시"),
            ("경상북도 남구", "울산광역시 남구"),
            ("경북 없는시", "경상북도"),
            ("경북 태백시", "경북 태백시"),
            ("경기도 광주시", "경북 광주시"),
        ]
        for q_reg, item_reg in bad_pairs:
            self.assertFalse(serve.region_matches(q_reg, item_reg), (q_reg, item_reg))

    def test_valid_combos_including_aliases_and_special_units(self) -> None:
        good_pairs = [
            ("강원 태백시", "태백시"),
            ("강원도 태백시", "태백시"),
            ("강원특별자치도 태백시", "태백시"),
            ("강원도태백시", "태백시"),
            ("전라북도 고창군", "전북특별자치도 고창군"),
            ("전북 고창군", "전북특별자치도 고창군"),
            ("전북특별자치도 고창군", "전북특별자치도 고창군"),
            ("강원 고성군", "강원특별자치도 고성군"),
            ("경남 고성군", "경상남도 고성군"),
            ("부산 강서구", "부산광역시 강서구"),
            ("서울 강서구", "서울특별시 강서구"),
            ("경기도 광주시", "경기도 광주시"),
            ("경기도광주시", "경기도 광주시"),
            ("경기도 수원시 영통구", "경기도 수원시 영통구"),
            ("경기도 수원시 영통구", "경기도"),
            ("경기도 화성시 만세구", "경기도 화성시 만세구"),
            ("경상북도 포항시 남구", "경상북도 포항시 남구"),
            ("전남광주통합특별시 광양시", "전남광주통합특별시 광양시"),
            ("전남광주통합특별시 강진", "전남광주통합특별시 강진"),
            ("대구 군위군", "대구광역시 군위군"),
            ("인천 제물포구", "인천광역시 제물포구"),
            ("인천 영종구", "인천광역시 영종구"),
            ("인천 검단구", "인천광역시 검단구"),
            ("인천 서해구", "인천광역시 서해구"),
            ("인천 서구", "인천광역시 서구"),
            ("세종특별자치시", "세종특별자치시"),
            ("제주 제주시", "제주특별자치도 제주시"),
            ("제주 서귀포시", "제주특별자치도 서귀포시"),
            ("부산 부산진구", "부산광역시 부산진구"),
        ]
        for q_reg, item_reg in good_pairs:
            self.assertTrue(serve.is_valid_region_combo(q_reg), q_reg)
            self.assertTrue(serve.region_matches(q_reg, item_reg), (q_reg, item_reg))
        self.assertTrue(serve.region_matches("강원특별자치도 태백시", "강원특별자치도 태백시 보건소 보건과"))
        self.assertFalse(serve.is_valid_region_combo("강원특별자치도 태백시 보건소 보건과"))
        self.assertEqual(serve._extract_gov24_region("전남광주통합특별시강진의료원"), "전남광주통합특별시 강진")

    def test_query_text_invalid_pair_detection(self) -> None:
        for q in (
            "경북 태백시 공유재산 사용료 납부 기한",
            "경북 태백시의 가상가족 지원",
            "경북태백시 가상가족",
            "서울 수원시 전입 지원",
            "전남광주통합특별시 태백시 조례",
            "경기도 수원시 분당구 청년 지원",
            "서울 영통구 주차장",
        ):
            self.assertTrue(serve._query_has_invalid_region_pair(q), q)

        for q in (
            "강원 태백시 공유재산 사용료 납부 기한",
            "강원도 태백시 가상가족",
            "경기도 광주시 청년 기본소득",
            "경기도 수원시 영통구 지원",
            "경북 포항시 남구 지원",
            "전남광주통합특별시 광양시 난임",
            "서울에서 수원시로 전입",
            "서울과 부산 중구 비교",
            "서울특별시 중구와 부산광역시 중구",
            "서울, 광주 비교",
            "경기도 도시계획 조례",
            "경북 시범사업 신청",
        ):
            self.assertFalse(serve._query_has_invalid_region_pair(q), q)

    def test_cli_base_ledger_blocks_wrong_metro_basic_combo(self) -> None:
        base = [sys.executable, "-m", "governance.serve", "--canonical-root", "examples/sample_canonical", "search"]

        bad = subprocess.run(
            [*base, "공유재산 사용료 납부 기한", "--region", "경북 태백시", "--max-tokens", "600"],
            cwd=str(ROOT), capture_output=True, text=True, check=True,
        ).stdout
        self.assertNotIn("ORDIN:1749695", bad)
        self.assertIn("차단(광역·기초 불일치=경북 태백시)", bad)

        bad_attached = subprocess.run(
            [*base, "공유재산 사용료 납부 기한", "--region", "경북태백시", "--max-tokens", "600"],
            cwd=str(ROOT), capture_output=True, text=True, check=True,
        ).stdout
        self.assertNotIn("ORDIN:1749695", bad_attached)
        self.assertIn("차단(광역·기초 불일치=경북태백시)", bad_attached)

        bad_in_query = subprocess.run(
            [*base, "경북 태백시 공유재산 사용료 납부 기한", "--region", "태백시", "--max-tokens", "600"],
            cwd=str(ROOT), capture_output=True, text=True, check=True,
        ).stdout
        self.assertNotIn("ORDIN:1749695", bad_in_query)
        self.assertIn("차단(광역·기초 불일치=태백시)", bad_in_query)

        good_alias = subprocess.run(
            [*base, "공유재산 사용료 납부 기한", "--region", "강원도 태백시", "--max-tokens", "600"],
            cwd=str(ROOT), capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn("ORDIN:1749695", good_alias)

        bad_json = subprocess.run(
            [*base, "공유재산 사용료 납부 기한", "--region", "서울 수원시", "--max-tokens", "600", "--json"],
            cwd=str(ROOT), capture_output=True, text=True, check=True,
        ).stdout
        payload = json.loads(bad_json)
        self.assertFalse([r for r in payload["results"] if str(r.get("unit_key")).startswith("ORDIN:")])
        self.assertTrue(payload["region_isolation"]["local_isolated"])
        self.assertTrue(payload["region_isolation"]["invalid_region_combo"])


if __name__ == "__main__":
    unittest.main()
