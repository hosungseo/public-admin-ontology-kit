"""Cycle 26: standalone Tier 2 admrul bridge cards + admin-rule 별지서식 (T5) + 약칭 citation parser.

All tests use offline synthetic SQLite fixtures (clean-clone portable, $0, Jev=0).
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import deterministic_bridges as db, serve  # noqa: E402


def _bridges_fixture(path: Path) -> None:
    con = sqlite3.connect(str(path))
    db._init_bridge_schema(con)
    con.executemany(
        "INSERT INTO admrul_nodes(mst, rule_id, name, kind, ministry, art1_snip) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("M1", "R1", "소음방지를 위한 층간 바닥충격음 차단 구조기준", "고시", "국토교통부", ""),
            ("M2", "R2", "공동주택 바닥충격음 차단구조 인정 및 검사기준", "고시", "국토교통부", ""),
            ("M3", "R3", "건축물 설비기준 고시", "고시", "국토교통부", ""),
        ],
    )
    con.executemany(
        "INSERT INTO admrul_law_links(mst, law_key, law_name, law_norm, art, article_key) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("M1", "LAW:001", "건축법", "건축법", "제49조", "LAW:001/제49조"),
            ("M2", "LAW:002", "주택법", "주택법", "제35조", "LAW:002/제35조"),
            ("M3", "LAW:001", "건축법", "건축법", "제62조", "LAW:001/제62조"),
            ("M3", "LAW:001", "건축법", "건축법", "", ""),
        ],
    )
    con.commit()
    con.close()


class StandaloneAdmrulBridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        p = Path(self._tmp.name) / "bridges.sqlite"
        _bridges_fixture(p)
        self.store = db.DeterministicBridgeStore(p)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_query_anchor_and_name_overlap_finds_article(self) -> None:
        hits = self.store.search_admrul_by_query("건축법 층간 바닥충격음 차단 구조기준 고시", ["건축법"])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["article_key"], "LAW:001/제49조")
        self.assertIn("바닥충격음", hits[0]["name"])

    def test_no_cross_law_misattribution(self) -> None:
        # Rule M2 belongs to 주택법; a 건축법-anchored query must not borrow it.
        hits = self.store.search_admrul_by_query("건축법 공동주택 바닥충격음 차단구조 인정 검사기준 고시", ["건축법"])
        self.assertTrue(all(h["law_key"] == "LAW:001" for h in hits))
        self.assertFalse(any(h["mst"] == "M2" for h in hits))

    def test_explicit_article_in_query_must_match(self) -> None:
        self.assertEqual(self.store.search_admrul_by_query("건축법 제62조 층간 바닥충격음 차단 구조기준 고시", ["건축법"]), [])

    def test_weak_overlap_and_missing_anchor_return_nothing(self) -> None:
        self.assertEqual(self.store.search_admrul_by_query("건축법 바닥 고시", ["건축법"]), [])
        self.assertEqual(self.store.search_admrul_by_query("층간 바닥충격음 차단 구조기준 고시", []), [])

    def test_serve_builds_standalone_tier2_item_and_skips_duplicates(self) -> None:
        fake = types.SimpleNamespace(_bridges=self.store)
        q = "건축법 층간 바닥충격음 차단 구조기준 고시"
        item = serve.FTSIndex._standalone_admrul_bridge_item(fake, q, [])
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item["unit_key"], "LAW:001/제49조")
        self.assertEqual(item["batch"], "deterministic_bridges")
        self.assertEqual(serve._extract_law_name_for_bridge(item), "건축법")
        card = serve._build_fact_card(item, q, tier=2)
        self.assertEqual(card["tier"], 2)
        ad, _ = self.store.format_compact_labels(card["unit_key"], law_name="건축법", query=q)
        self.assertTrue(any("바닥충격음" in a for a in ad))
        # Same article already served by a Tier 2 tag row -> no duplicate standalone card.
        self.assertIsNone(serve.FTSIndex._standalone_admrul_bridge_item(fake, q, [{"unit_key": "LAW:001/제49조/제1항"}]))
        # Non admin-rule intent -> no card.
        self.assertIsNone(serve.FTSIndex._standalone_admrul_bridge_item(fake, "건축법 층간 바닥충격음 차단 구조", []))


def _admrul_all_fixture(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.executescript("""
        CREATE TABLE versions(mst TEXT PRIMARY KEY, rule_id TEXT, name TEXT, kind TEXT, ministry TEXT,
            issuance_no TEXT, issuance_date TEXT, effective_date TEXT, fetched_at TEXT);
        CREATE TABLE texts(hash TEXT PRIMARY KEY, body TEXT);
        CREATE TABLE parts(mst TEXT, part TEXT, seq INTEGER, title TEXT, number TEXT, hash TEXT,
            PRIMARY KEY(mst, part, seq));
    """)
    con.executemany(
        "INSERT INTO versions VALUES (?, ?, ?, ?, ?, '', '', ?, '')",
        [
            ("OLD", "R9", "테스트화물관리에 관한 고시", "고시", "관세청", "20200101"),
            ("NEW", "R9", "테스트화물관리에 관한 고시", "고시", "관세청", "20260101"),
        ],
    )
    con.executemany(
        "INSERT INTO texts VALUES (?, ?)",
        [
            ("h1", "(별지 제13호서식) 내국물품 보세창고 장치신고서"),
            ("h2", "[별표 2] 장치기간표"),
            ("h3", "[별지 제2호서식] 장치허가 신청서"),
            ("h4", "[별지 제7호서식] 반출 승인서"),
            ("h0", "[별지 제13호서식] 옛 서식"),
        ],
    )
    con.executemany(
        "INSERT INTO parts VALUES (?, 'annex', ?, ?, ?, ?)",
        [
            ("NEW", 1, "내국물품 보세창고 장치신고서", "0013:00", "h1"),
            ("NEW", 2, "장치기간표", "0002:00", "h2"),  # 별표 with colliding number -> rejected
            ("NEW", 3, "장치허가 신청서", "0003:00", "h3"),  # head says 제2호 -> number mismatch
            ("NEW", 4, "반출 승인서", "0007:00", "h4"),
            ("OLD", 1, "옛 서식", "0013:00", "h0"),
        ],
    )
    con.commit()
    con.close()


class AdmrulFormT5Test(unittest.TestCase):
    def test_index_keeps_latest_version_and_head_verified_forms_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "admrul-all.db"
            _admrul_all_fixture(p)
            idx = db.load_admrul_form_index(p)
            table = idx[db.norm_law("테스트화물관리에 관한 고시")]
            self.assertEqual(set(table), {(13, 0), (7, 0)})
            self.assertEqual(table[(13, 0)]["mst"], "NEW")

    def test_match_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "admrul-all.db"
            _admrul_all_fixture(p)
            idx = db.load_admrul_form_index(p)
        raw = ["내국물품 보세창고 장치신고서 테스트화물관리에관한고시"]
        m, why = db._match_admrul_formno(raw, [(13, 0)], "내국물품 보세창고 장치신고서", "내국물품 장치신고", True, idx)
        self.assertIsNotNone(m)
        self.assertEqual(why, "")
        # Apply-type minwon pointing at an approval certificate -> G3 block.
        m, why = db._match_admrul_formno(["반출 승인 신청서 테스트화물관리에관한고시"], [(7, 0)], "반출 승인 신청서", "반출 승인 신청", True, idx)
        self.assertIsNone(m)
        self.assertEqual(why, "G3_blocked_cert_in_admrul_formno")
        # Unknown rule name -> stays blocked (no cross-law fallback).
        m, why = db._match_admrul_formno(["무슨무슨 운영지침"], [(1, 0)], "x", "x", True, idx)
        self.assertEqual(why, "G1R_admrul_name_not_in_corpus")
        # Missing number -> blocked.
        m, why = db._match_admrul_formno(raw, [(99, 0)], "x", "x", True, idx)
        self.assertEqual(why, "G1R_admrul_formno_missing")
        # No admrul corpus at all -> legacy G1 counter.
        self.assertEqual(db._match_admrul_formno(raw, [(13, 0)], "x", "x", True, {})[1], "G1_blocked_admrul_crosslaw_fallback")


class AliasCitationParserTest(unittest.TestCase):
    def test_alias_sub_law_articles(self) -> None:
        out = db.parse_art1_basis(
            '제1조(목적) 이 고시는 「주택법」(이하 "법"이라 한다) 제35조, 법 시행령 제14조 및 '
            "법 시행규칙 제12조의2에 따른 사항을 정한다. 제2조(정의) 법 제99조"
        )
        pairs = {(a, b) for a, b, _ in out}
        self.assertIn(("주택법", "제35조"), pairs)
        self.assertIn(("주택법 시행령", "제14조"), pairs)
        self.assertIn(("주택법 시행규칙", "제12조의2"), pairs)
        self.assertNotIn(("주택법", "제99조"), pairs)

    def test_alias_guards(self) -> None:
        out = db.parse_art1_basis(
            '제1조(목적) 이 규정은 「건축법」(이하 "법"이라 한다) 제49조와 같은 법 시행령 제53조 및 방법 제3조를 정한다. '
            '제1조의2(정의) "소송"이란 법 제7조에 따른 것을 말한다. 제2조(적용)'
        )
        pairs = {(a, b) for a, b, _ in out}
        self.assertIn(("건축법", "제49조"), pairs)
        self.assertNotIn(("건축법", "제3조"), pairs)  # '방법' is not the alias '법'
        self.assertNotIn(("건축법", "제7조"), pairs)  # 제1조의2 is outside the purpose article

    def test_alias_of_enforcement_decree_has_no_sub_law(self) -> None:
        out = db.parse_art1_basis(
            '제1조(목적) 이 예규는 「테스트계약법 시행령」(이하 "시행령"이라 한다) 제79조 및 시행령 제102조에 따른다.'
        )
        pairs = {(a, b) for a, b, _ in out}
        self.assertIn(("테스트계약법 시행령", "제102조"), pairs)


if __name__ == "__main__":
    unittest.main()
