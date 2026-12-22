"""22사이클 서빙 규칙 테스트."""

from __future__ import annotations

import re
import sys
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import serve  # noqa: E402

HOLDOUT_SET = ROOT / "governance" / "eval" / "autorag_holdout_30.json"
V18_PATH = ROOT / "governance" / "docs" / "TAG_RULES.md"
V17_PATH = ROOT / "governance" / "docs" / "TAG_RULES.md"
_HAS_LOCAL = (ROOT / serve.DEFAULT_CANONICAL_ROOT).is_dir() and (ROOT / serve.DEFAULT_VERSIONS_DIR / "ACTIVE").is_file()


class Cycle22ServeRuleUnitTest(unittest.TestCase):
    def test_tier1_generic_only_detection(self) -> None:
        self.assertTrue(serve._tier1_is_generic_only("신청서 성명 주소 첨부 서류"))
        self.assertTrue(serve._tier1_is_generic_only("등록 변경 신청서 서류"))
        self.assertTrue(serve._tier1_is_generic_only("지원 신청서 서류"))
        self.assertFalse(serve._tier1_is_generic_only("청년 월세 지원 신청"))
        self.assertFalse(serve._tier1_is_generic_only("농약관리법 원제 등록 신청 의무"))

    def test_extract_law_name_for_bridge(self) -> None:
        self.assertEqual(
            serve._extract_law_name_for_bridge({
                "unit_key": "LAW:014653/제33조/제1항",
                "source": "자연유산의 보존 및 활용에 관한 법률 시행령 제33조(역사문화환경 보존지역에서의 건설공사 신고)",
            }),
            "자연유산의 보존 및 활용에 관한 법률 시행령",
        )
        self.assertEqual(
            serve._extract_law_name_for_bridge({
                "unit_key": "G24:999000000024/card",
                "source": "장기전세 주택공급 (국토교통부)",
            }),
            "",
        )

    def test_extract_item_region_no_midword_truncation(self) -> None:
        self.assertEqual(
            serve.extract_item_region({"source": "포항시 전통시장 및 상점가 육성을 위한 조례 제15조 본문"}),
            "포항시",
        )
        self.assertEqual(
            serve.extract_item_region({"source": "충청남도천안시"}),
            "충청남도 천안시",
        )


if __name__ == "__main__":
    unittest.main()
