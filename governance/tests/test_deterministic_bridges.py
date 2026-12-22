"""Cycle 17: $0 deterministic bridges (minwon<->forms v3 + law<->admrul Art 1) unit & integration tests.

All core tests use offline synthetic SQLite fixtures in TemporaryDirectory (100% clean-clone portable,
zero dependency on runs/, zero external API calls ($0, Jev=0)).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import certify, deterministic_bridges as db, graph, serve  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _create_synthetic_forms_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.executescript("""
        CREATE TABLE laws(law_id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE forms(
            law_id TEXT, key TEXT, no TEXT, branch TEXT, gubun TEXT, title TEXT,
            hwp_url TEXT, pdf_url TEXT, deleted INT, text_chars INT, text TEXT,
            PRIMARY KEY(law_id, key)
        );
    """)
    con.executemany(
        "INSERT INTO laws VALUES (?, ?)",
        [
            ("009901", "테스트안전법 시행규칙"),
            ("009902", "테스트안전법"),
            ("009903", "테스트폐기물법 시행규칙"),
            ("009904", "테스트직거래법 시행규칙"),
            ("009905", "테스트폐기물법"),
        ],
    )
    con.executemany(
        "INSERT INTO forms VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "009901", "000100F", "0001", "00", "서식", "안전진단기관 등록 신청서",
                "/LSW/flDownload.do?flSeq=1001", "/LSW/flDownload.do?flSeq=1002", 0, 200,
                "처리기간: 7일\n수수료: 없음\n작성방법: 1. 신청인 성명을 기재한다.\n담당 공무원 확인사항: 사업자등록증\n행정정보 공동이용 동의서",
            ),
            (
                "009901", "000200F", "0002", "00", "서식", "전혀다른현황조사표",
                "/LSW/flDownload.do?flSeq=1003", "", 0, 50, "내용 없음",
            ),
            (
                "009901", "000300F", "0003", "00", "서식", "안전진단기관 등록증",
                "/LSW/flDownload.do?flSeq=1004", "", 0, 50, "등록증 발급용",
            ),
            (
                "009901", "000400F", "0004", "00", "서식", "안전진단 변경신고서",
                "/LSW/flDownload.do?flSeq=1005", "", 0, 80, "처리기간: 즉시\n수수료: 무료",
            ),
            (
                "009903", "000100F", "0001", "00", "서식", "임시보관장소 설치승인 신청서",
                "/LSW/flDownload.do?flSeq=2001", "", 0, 80, "처리기간: 5일",
            ),
            (
                "009903", "000200F", "0002", "00", "서식", "임시보관장소 설치승인서",
                "/LSW/flDownload.do?flSeq=2002", "", 0, 80, "교부용 승인서",
            ),
            (
                "009904", "000600F", "0006", "00", "서식", "직거래 우수사업장 지정신청서",
                "/LSW/flDownload.do?flSeq=3001", "", 0, 80, "신청서",
            ),
            (
                "009904", "000700F", "0007", "00", "서식", "직거래 우수사업장 지정서",
                "/LSW/flDownload.do?flSeq=3002", "", 0, 80, "지정서",
            ),
            (
                "009901", "000900F", "0009", "00", "서식", "삭제된 구서식",
                "/LSW/flDownload.do?flSeq=9999", "", 1, 20, "삭제",
            ),
        ],
    )
    con.commit()
    con.close()


def _create_synthetic_minwon_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        '''CREATE TABLE minwon(
            id INTEGER PRIMARY KEY, "분류번호" TEXT, "사무명" TEXT, "소관부처" TEXT,
            "근거법령" TEXT, "신청서" TEXT, "구비서류" TEXT
        )'''
    )
    con.executemany(
        "INSERT INTO minwon VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            # 1) T1 정상 매칭 + URL 정규화 + 서식 원문 스니펫 + 구비서류 보충
            (1, "C001", "안전진단기관 등록 신청", "행정안전부",
             "1. 테스트안전법 시행규칙(제5조)",
             "안전진단기관 등록 신청서 테스트안전법 시행규칙 : 별지서식 1호", ""),
            # 2) G1 차단: 고시/규정이 명시되었는데 forms.db에 없음 -> 타 법령 폴백 금지
            (2, "C002", "안전진단기관 등록 신청", "행정안전부",
             "1. 테스트안전법 시행규칙(제5조)",
             "안전진단기관 등록 신청서 안전심사기준에 관한 규정 : 별지서식 1호", "제출서류"),
            # 3) G2 차단: 법령+별지번호 일치지만 제목 유사도 < 0.20 (개정 드리프트)
            (3, "C003", "공정안전보고서 심사신청", "행정안전부",
             "1. 테스트안전법 시행규칙(제6조)",
             "공정안전보고서 심사신청서 테스트안전법 시행규칙 : 별지서식 2호", "제출서류"),
            # 4) G3 차단 (T1): 신청 민원인데 raw 별지번호가 지정서(발급서식)를 가리킴
            (4, "C004", "직거래 우수사업장 인증 신청", "농식품부",
             "1. 테스트직거래법 시행규칙(제18조)",
             "직거래 우수사업장 인증 신청서 테스트직거래법 시행규칙 : 별지서식 7호", "제출서류"),
            # 5) T4 + G3 차단: 승인서 대신 설치승인 신청서 선택 (reg: mw_id=2428)
            (5, "C005", "임시보관장소 설치승인", "환경부",
             "1. 테스트폐기물법 시행규칙(제9조)", "", "제출서류"),
            # 6) T2B: 신청서 공란, 근거법령 내 [별지 제4호]
            (6, "C006", "안전진단 변경신고", "행정안전부",
             "1. 테스트안전법 시행규칙(제8조 [별지 제4호 서식])", "", "제출서류"),
            # 7) T3 발급 민원은 등록증 매칭 허용
            (7, "C007", "안전진단기관 등록증 재발급", "행정안전부",
             "1. 테스트안전법 시행규칙(제7조)",
             "안전진단기관 등록증 테스트안전법 시행규칙 : 별지서식 3호", "제출서류"),
        ],
    )
    con.commit()
    con.close()


def _create_synthetic_admrul_dbs(index_db: Path, admrul_db: Path) -> None:
    ic = sqlite3.connect(str(index_db))
    ic.execute(
        "CREATE TABLE rules(mst TEXT PRIMARY KEY, rule_id TEXT, name TEXT, kind TEXT, ministry TEXT, head TEXT)"
    )
    ic.executemany(
        "INSERT INTO rules VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                "900001", "R1", "안전진단기관 세부운영기준", "행정안전부고시", "행정안전부",
                '제1장 총칙 제1조(목적) 이 고시는 「테스트안전법」(이하 "법"이라 한다) 제10조, 제12조의2 및 '
                '「훈령·예규 등의 발령 및 관리에 관한 규정」 제7조에 따른 세부기준을 정함을 목적으로 한다. '
                '제2조(정의) 이 고시는 「테스트폐기물법」 제99조를 따른다.',
            ),
            (
                "900002", "R2", "안전관리 일반지침", "행정안전부훈령", "행정안전부",
                '제1조(목적) 이 지침은 「테스트안전법」 및 같은 법 시행령 및 시행규칙에 따른 일반사항을 정함을 목적으로 한다. '
                '제2조(적용범위) 세부 사항은 「테스트직거래법」 제1조에 따른다.',
            ),
            (
                "900003", "R3", "재검토기한 상투어 전용규칙", "행정안전부훈령", "행정안전부",
                "제1조(목적) 이 훈령은 「훈령ㆍ예규 등의 발령 및 관리에 관한 규정」에 따른 관리 사항만 정한다. "
                "제2조(기타) 생략.",
            ),
            (
                "900004", "R4", "본문 참조형 유의사항", "대법원재판예규", "법원행정처",
                "1. 근로자의 임금채권 배당요구 시 첨부할 소명자료는 「테스트안전법」 제99조 참조.",
            ),
            (
                "900005", "R5", "로마숫자 목적형 요강", "행정안전부예규", "행정안전부",
                "Ⅰ. 목적 이 요강은 「테스트폐기물법」에 따른 운영절차를 정함을 목적으로 한다. "
                "Ⅱ. 기본사항 담당자는 「테스트직거래법」 제3조에 따라 지정한다.",
            ),
        ],
    )
    ic.commit()
    ic.close()

    ac = sqlite3.connect(str(admrul_db))
    ac.executescript("""
        CREATE TABLE versions(mst TEXT PRIMARY KEY, rule_id TEXT, name TEXT, kind TEXT, ministry TEXT);
        CREATE TABLE arts(mst TEXT, seq INTEGER, art_no TEXT, hash TEXT);
        CREATE TABLE texts(hash TEXT PRIMARY KEY, body TEXT);
    """)
    ac.executemany(
        "INSERT INTO versions VALUES (?, ?, ?, ?, ?)",
        [
            ("900001", "R1", "안전진단기관 세부운영기준", "고시", "행정안전부"),
            ("900002", "R2", "안전관리 일반지침", "훈령", "행정안전부"),
            ("900005", "R5", "로마숫자 목적형 요강", "예규", "행정안전부"),
        ],
    )
    ac.execute("INSERT INTO texts VALUES (?, ?)", ("h1", '이 고시는 「테스트안전법」 제10조에 따른 기준을 정한다.'))
    ac.execute("INSERT INTO arts VALUES (?, ?, ?, ?)", ("900001", 1, "제1조(목적)", "h1"))
    ac.commit()
    ac.close()


class TestDeterministicBridgesUnit(unittest.TestCase):
    def test_clean_clone_missing_db_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "no_such_bridges.sqlite"
            store = db.DeterministicBridgeStore(missing)
            try:
                self.assertFalse(store.available)
                st = store.status()
                self.assertFalse(st["available"])
                self.assertEqual(store.lookup_admrul(law_key="LAW:009902"), [])
                self.assertEqual(store.lookup_forms(law_key="LAW:009901"), [])
                self.assertEqual(
                    store.enrich_unit_links("LAW:009902/제10조", query="안전진단"),
                    {"admrul": [], "forms": []},
                )
            finally:
                store.close()

            # Build with omitted source DBs produces empty, valid SQLite cleanly
            empty_out = Path(td) / "empty_bridges.sqlite"
            rep = db.build_bridges_db(empty_out, include_repo_catalog=False)
            self.assertEqual(rep["external_api_cost_usd"], 0.0)
            self.assertEqual(rep["jev_calls"], 0)
            self.assertTrue(rep["minwon_forms"]["skipped"])
            self.assertTrue(rep["admrul_basis"]["skipped"])
            self.assertTrue(empty_out.is_file())

    def test_minwon_forms_v3_guards_and_admrul_art1_parser(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            forms_db = tmp / "forms.db"
            minwon_db = tmp / "minwon.db"
            idx_db = tmp / "index.db"
            ad_db = tmp / "admrul-all.db"
            out_db = tmp / "bridges.sqlite"
            _create_synthetic_forms_db(forms_db)
            _create_synthetic_minwon_db(minwon_db)
            _create_synthetic_admrul_dbs(idx_db, ad_db)

            rep = db.build_bridges_db(
                out_db,
                forms_db=forms_db,
                minwon_db=minwon_db,
                admrul_index_db=idx_db,
                admrul_db=ad_db,
                include_repo_catalog=False,
            )
            mf = rep["minwon_forms"]
            self.assertEqual(mf["stats"]["matched_total"], 4)  # ids: 1, 5, 6, 7
            self.assertEqual(mf["guard_drops"]["G1_blocked_admrul_crosslaw_fallback"], 1)  # id 2
            self.assertEqual(mf["guard_drops"]["G2_low_sim_formno_drift"], 1)  # id 3
            self.assertEqual(mf["guard_drops"]["G3_blocked_cert_in_formno"], 1)  # id 4

            con = sqlite3.connect(str(out_db))
            try:
                rows = {
                    r[0]: r
                    for r in con.execute(
                        "SELECT minwon_id, law_key, form_no, form_title, hwp_url, period, fee, has_consent, backfill_docs "
                        "FROM minwon_form_links"
                    ).fetchall()
                }
                self.assertEqual(set(rows.keys()), {1, 5, 6, 7})
                # id 1 normalized URL & snippets & missing docs backfill
                self.assertEqual(rows[1][1], "LAW:009901")
                self.assertEqual(rows[1][4], "https://www.law.go.kr/LSW/flDownload.do?flSeq=1001")
                self.assertEqual(rows[1][5], "7일")
                self.assertEqual(rows[1][6], "없음")
                self.assertEqual(rows[1][7], 1)
                self.assertEqual(rows[1][8], 1)
                # id 5 picked 설치승인 신청서, NOT 설치승인서
                self.assertEqual(rows[5][2], "별지 제1호서식")
                self.assertIn("신청서", rows[5][3])
                # id 6 T2B & id 7 issue minwon allowed
                self.assertEqual(rows[6][2], "별지 제4호서식")
                self.assertEqual(rows[7][3], "안전진단기관 등록증")

                # Admrul links: R1 -> LAW:009902 제10조/제12조의2 (no 제99조, no denylist),
                # R2 -> LAW:009902 (no art) + LAW:009901 (시행규칙, no art, no 제1조 misattrib),
                # R3 denied, R4 body-prose excluded, R5 -> LAW:009903 only (stops at Ⅱ.)
                al = con.execute(
                    "SELECT mst, law_key, art FROM admrul_law_links ORDER BY mst, law_key, art"
                ).fetchall()
                self.assertEqual(
                    al,
                    [
                        ("900001", "LAW:009902", "제10조"),
                        ("900001", "LAW:009902", "제12조의2"),
                        ("900002", "LAW:009901", ""),
                        ("900002", "LAW:009902", ""),
                        ("900005", "LAW:009905", ""),
                    ],
                )
                # Clean kind from admrul-all.db versions table
                kinds = dict(con.execute("SELECT mst, kind FROM admrul_nodes").fetchall())
                self.assertEqual(kinds, {"900001": "고시", "900002": "훈령", "900005": "예규"})
                # No personal or source DB path leaked into bridge_meta
                meta_blob = " ".join(v for (v,) in con.execute("SELECT v FROM bridge_meta").fetchall())
                self.assertNotIn(str(forms_db), meta_blob)
                self.assertNotIn(str(tmp), meta_blob)
                self.assertNotIn(str(Path.home()), meta_blob)
            finally:
                con.close()

            # Standalone admrul-all.db mode works too
            out_standalone = tmp / "bridges_standalone.sqlite"
            rep2 = db.build_bridges_db(
                out_standalone,
                forms_db=forms_db,
                admrul_db=ad_db,
                include_repo_catalog=False,
            )
            self.assertEqual(rep2["admrul_basis"]["source_mode"], "admrul_db_only")
            self.assertEqual(rep2["counts"]["admrul_law_links"], 1)


class TestBridgesServeAndGraphIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        forms_db = self.tmp / "forms.db"
        minwon_db = self.tmp / "minwon.db"
        idx_db = self.tmp / "index.db"
        ad_db = self.tmp / "admrul-all.db"
        self.bridges_db = self.tmp / "bridges.sqlite"
        _create_synthetic_forms_db(forms_db)
        _create_synthetic_minwon_db(minwon_db)
        _create_synthetic_admrul_dbs(idx_db, ad_db)
        db.build_bridges_db(
            self.bridges_db,
            forms_db=forms_db,
            minwon_db=minwon_db,
            admrul_index_db=idx_db,
            admrul_db=ad_db,
            include_repo_catalog=False,
        )

        # Base governance (Tier 1)
        base_build = self.tmp / "base_build"
        self.base_versions = self.tmp / "base_versions"
        base_build.mkdir()
        _write_jsonl(base_build / "ledger.jsonl", [
            {
                "eid": "e1", "kind": "law_article", "src_type": "LAW", "doc_id": "009901",
                "unit_key": "LAW:009901/제5조", "human_key": "테스트안전법시행규칙/제5조",
                "doc": "LAW:009901", "law_name": "테스트안전법 시행규칙", "law_level": "부령",
                "article": "제5조", "title": "등록", "unit": "본문", "effective": "2026-01-01",
                "url": "", "sha": "1111aaaa",
                "text": "안전진단기관 등록을 신청하려는 자는 신청서를 제출하여야 한다.",
            }
        ])
        _write_jsonl(base_build / "view.jsonl", [
            {
                "tag_id": "base#1", "identity": "base::LAW:009901/제5조::1",
                "category": "apply_duty", "unit_key": "LAW:009901/제5조",
                "state": "reviewed", "certified": True, "mech": "pass",
                "fields": {"kind": "등록신청", "agency": "가상부"},
                "cite": "안전진단기관 등록을 신청하려는 자는 신청서를 제출하여야 한다.",
                "source": "테스트안전법 시행규칙 제5조", "why": [],
            }
        ])
        _write_jsonl(base_build / "certifications.jsonl", [])
        _write_jsonl(base_build / "inquiries.jsonl", [])
        certify.promote(base_build, self.base_versions)

        # Canonical Tier 2 batch containing LAW:009901, LAW:009902/제10조, LAW:009902/제99조, ORDIN:local
        self.canon_root = self.tmp / "canonical"
        b_build = self.tmp / "t2_build"
        b_versions = self.canon_root / "t2_sample" / "versions"
        b_build.mkdir()
        _write_jsonl(b_build / "ledger.jsonl", [
            {
                "eid": "t1", "kind": "law_article", "src_type": "LAW", "doc_id": "009902",
                "unit_key": "LAW:009902/제10조", "doc": "LAW:009902",
                "law_name": "테스트안전법", "article": "제10조", "title": "안전진단",
                "unit": "본문", "sha": "2222bbbb",
                "text": "안전진단기관 등록 및 세부 운영 기준은 고시로 정한다.",
            },
            {
                "eid": "t2", "kind": "law_article", "src_type": "LAW", "doc_id": "009901",
                "unit_key": "LAW:009901/제5조", "doc": "LAW:009901",
                "law_name": "테스트안전법 시행규칙", "article": "제5조", "title": "등록신청",
                "unit": "본문", "sha": "3333cccc",
                "text": "안전진단기관 등록 신청 서식을 제출한다.",
            },
            {
                "eid": "t3", "kind": "law_article", "src_type": "LAW", "doc_id": "009902",
                "unit_key": "LAW:009902/제99조", "doc": "LAW:009902",
                "law_name": "테스트안전법", "article": "제99조", "title": "무관조문",
                "unit": "본문", "sha": "4444dddd",
                "text": "안전진단기관 벌칙 조항이다.",
            },
        ])
        _write_jsonl(b_build / "view.jsonl", [
            {
                "tag_id": "t2#1", "identity": "duty::LAW:009902/제10조::1",
                "category": "apply_duty", "unit_key": "LAW:009902/제10조",
                "state": "checked", "certified": False, "mech": "pass",
                "fields": {"kind": "등록신청", "target": "안전진단기관"},
                "cite": "안전진단기관 등록 및 세부 운영 기준은 고시로 정한다.",
                "source": "테스트안전법 제10조", "why": [],
            },
            {
                "tag_id": "t2#2", "identity": "duty::LAW:009901/제5조::1",
                "category": "apply_duty", "unit_key": "LAW:009901/제5조",
                "state": "checked", "certified": False, "mech": "pass",
                "fields": {"kind": "등록신청", "doc": "안전진단기관 등록 신청서"},
                "cite": "안전진단기관 등록 신청 서식을 제출한다.",
                "source": "테스트안전법 시행규칙 제5조", "why": [],
            },
            {
                "tag_id": "t2#3", "identity": "pen::LAW:009902/제99조::1",
                "category": "penalty", "unit_key": "LAW:009902/제99조",
                "state": "checked", "certified": False, "mech": "pass",
                "fields": {"kind": "벌칙", "detail": "무관조문 테스트"},
                "cite": "안전진단기관 벌칙 조항이다.",
                "source": "테스트안전법 제99조", "why": [],
            },
        ])
        _write_jsonl(b_build / "certifications.jsonl", [])
        _write_jsonl(b_build / "inquiries.jsonl", [])
        certify.promote(b_build, b_versions, prebuild_index=True)

        self.manifest = self.tmp / "canonical_manifest.json"
        self.manifest.write_text(
            json.dumps({"batches": {"t2_sample": {"kind": "tags", "version": "v1"}}}),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_tier2_fact_cards_attach_bridges_within_budget_and_avoid_wrong_article(self) -> None:
        idx = serve.FTSIndex(
            versions_dir=self.base_versions,
            canonical_root=self.canon_root,
            canonical_manifest=self.manifest,
            bridges_db=self.bridges_db,
        )
        try:
            st = idx.canonical_status()
            self.assertTrue(st["bridges"]["available"])
            self.assertEqual(st["bridges"]["admrul_nodes"], 3)

            res = idx.search_4tier("안전진단기관 등록 신청", max_tokens=1400)
            self.assertTrue(res["token_budget"]["within_budget"])
            self.assertLessEqual(res["token_budget"]["used_tokens"], 1400)

            t2_by_uk = {c["unit_key"]: c for c in res["results"] if c["tier"] == 2}
            # Exact article match LAW:009902/제10조 gets 고시 900001
            self.assertIn("LAW:009902/제10조", t2_by_uk)
            self.assertTrue(
                any("안전진단기관 세부운영기준" in x for x in t2_by_uk["LAW:009902/제10조"].get("related_admrul", []))
            )
            # LAW:009901/제5조 gets 별지 제1호서식
            self.assertIn("LAW:009901/제5조", t2_by_uk)
            self.assertTrue(
                any("별지 제1호서식" in x for x in t2_by_uk["LAW:009901/제5조"].get("related_forms", []))
            )
            # Specific wrong article LAW:009902/제99조 must NOT receive 제10조's admrul
            if "LAW:009902/제99조" in t2_by_uk:
                self.assertFalse(
                    any("세부운영기준" in x for x in t2_by_uk["LAW:009902/제99조"].get("related_admrul", []))
                )

            # Text formatter renders compact lines
            txt = serve.format_fact_cards_text(res)
            self.assertIn("하위규칙:", txt)
            self.assertIn("별지서식:", txt)

            # Tight token budget strictly respected
            res_tight = idx.search_4tier("안전진단기관 등록 신청", max_tokens=260)
            self.assertTrue(res_tight["token_budget"]["within_budget"])
            self.assertLessEqual(res_tight["token_budget"]["used_tokens"], 260)

            # Local unit keys never pull central admrul/forms
            self.assertEqual(idx._bridges.enrich_unit_links("ORDIN:12345/제1조", query="안전진단"), {"admrul": [], "forms": []})
        finally:
            idx.close()

    def test_graph_attaches_admrul_and_form_edges_cleanly(self) -> None:
        g = graph.KnowledgeGraph.from_governance_dir(
            versions_dir=self.canon_root / "t2_sample" / "versions",
            bridges_db=self.bridges_db,
        )
        self.assertIn("ADMRUL:900001", g.nodes)
        self.assertIn(("ADMRUL:900001", "LAW:009902/제10조", "IMPLEMENTS_ARTICLE"), g.edges)
        self.assertIn(("LAW:009902/제10조", "ADMRUL:900001", "HAS_ADMRUL"), g.edges)
        self.assertIn("FORM:009901/000100F", g.nodes)
        self.assertIn(("LAW:009901", "FORM:009901/000100F", "HAS_FORM"), g.edges)

    def test_cli_bridges_status_missing_and_serve_no_bridges_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "absent.sqlite"
            proc = subprocess.run(
                [sys.executable, "-m", "governance.deterministic_bridges", "status", "--bridges-db", str(missing)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(json.loads(proc.stdout)["available"])

        proc2 = subprocess.run(
            [
                sys.executable, "-m", "governance.serve", "canonical-status",
                "--versions", str(self.base_versions),
                "--canonical-root", str(self.canon_root),
                "--canonical-manifest", str(self.manifest),
                "--no-bridges",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertFalse(json.loads(proc2.stdout)["bridges"]["available"])

    def test_live_bridges_db_smoke(self) -> None:
        live_bridges = ROOT / "runs" / "canonical" / "deterministic_bridges" / "bridges.sqlite"
        live_versions = ROOT / "data" / "governance" / "versions"
        live_canon = ROOT / "runs" / "canonical"
        live_manifest = ROOT / "data" / "governance" / "canonical_manifest.json"
        if not live_bridges.is_file() or not (live_versions / "ACTIVE").is_file() or not live_canon.is_dir():
            self.skipTest("로컬 bridges.sqlite 미존재 환경(클린 클론)")

        idx = serve.FTSIndex(
            versions_dir=live_versions,
            canonical_root=live_canon,
            canonical_manifest=live_manifest,
        )
        try:
            st = idx.canonical_status()
            self.assertEqual(st["mode"], "full")
            self.assertTrue(st["bridges"]["available"])
            self.assertGreater(st["bridges"]["minwon_form_links"], 4000)
            self.assertGreater(st["bridges"]["admrul_nodes"], 10000)
            q = idx.search_4tier("영업정지 과태료 감경", max_tokens=1200)
            self.assertTrue(q["token_budget"]["within_budget"])
            self.assertLessEqual(q["token_budget"]["used_tokens"], 1200)
        finally:
            idx.close()


if __name__ == "__main__":
    unittest.main()
