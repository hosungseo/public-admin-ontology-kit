"""Tests for governance.wiki_vault: 4-tier law notes, subset selection, MOC and link integrity."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import wiki_vault as wv  # noqa: E402

LAW = "LAW:000001"
LAW2 = "LAW:000002"


def _ledger() -> list[dict]:
    return [
        {"kind": "law_article", "unit_key": f"{LAW}/제3조/본문", "law_name": "시험/영업법", "article": "제3조",
         "title": "영업신고", "unit": "본문", "text": "영업을 하려는 자는 신고하여야 한다."},
        {"kind": "law_article", "unit_key": f"{LAW2}/제1조/본문", "law_name": "다른법", "article": "제1조",
         "title": "목적", "unit": "본문", "text": "목적"},
    ]


def _view() -> list[dict]:
    return [
        {"tag_id": "t1", "identity": "apply_duty::a", "category": "apply_duty", "state": "certified_g",
         "unit_key": f"{LAW}/제3조/제1항", "fields": {"kind": "신고(의무)", "receiver": "구청장"},
         "cite": "신고하여야 한다", "agency_cite": "소관부처 회신 2026-12-01"},
        {"tag_id": "t2", "identity": "penalty::b", "category": "penalty", "state": "checked",
         "unit_key": f"{LAW}/제9조/제1항", "fields": {"sanction": "과태료", "q_x": "hidden"}, "cite": "과태료를 부과한다"},
        {"tag_id": "t3", "identity": "penalty::c", "category": "penalty", "state": "rejected",
         "unit_key": f"{LAW}/제9조/제2항", "fields": {"sanction": "거짓"}, "cite": "x"},
        {"tag_id": "t4", "identity": "delegation::d", "category": "delegation", "state": "checked",
         "unit_key": f"{LAW2}/제1조/제1항", "fields": {"to": "대통령령"}, "cite": "대통령령으로 정한다"},
    ]


def _write_jsonl(p: Path, rows: list[dict]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _make_index_db(p: Path, view: list[dict], ledger: list[dict]) -> None:
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE view_docs (rowid INTEGER PRIMARY KEY, tag_id TEXT, identity TEXT, unit_key TEXT, state TEXT, doc_json TEXT)")
    con.execute("CREATE TABLE ledger_docs (rowid INTEGER PRIMARY KEY, unit_key TEXT, human_key TEXT, sha TEXT, searchable_fts INTEGER, doc_json TEXT)")
    for r in view:
        con.execute("INSERT INTO view_docs (tag_id, identity, unit_key, state, doc_json) VALUES (?,?,?,?,?)",
                    (r["tag_id"], r["identity"], r["unit_key"], r["state"], json.dumps(r, ensure_ascii=False)))
    for r in ledger:
        con.execute("INSERT INTO ledger_docs (unit_key, human_key, sha, searchable_fts, doc_json) VALUES (?,?,?,?,?)",
                    (r["unit_key"], "", "", 1, json.dumps(r, ensure_ascii=False)))
    con.commit()
    con.close()


def _make_bridges(p: Path) -> None:
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE admrul_nodes (mst TEXT PRIMARY KEY, rule_id TEXT, name TEXT, kind TEXT, ministry TEXT, art1_snip TEXT)")
    con.execute("CREATE TABLE admrul_law_links (id INTEGER PRIMARY KEY, mst TEXT, law_key TEXT, law_name TEXT, law_norm TEXT, art TEXT, article_key TEXT, match_basis TEXT)")
    con.execute("CREATE TABLE minwon_form_links (minwon_id INTEGER PRIMARY KEY, code TEXT, mw_name TEXT, mw_name_norm TEXT, mw_org TEXT, form_law_id TEXT, law_key TEXT, form_law_name TEXT, law_norm TEXT, form_key TEXT, form_no TEXT, form_title TEXT, match_tier TEXT, title_sim REAL, hwp_url TEXT, pdf_url TEXT, period TEXT, fee TEXT, guide_snip TEXT, officer_check TEXT, has_consent INTEGER, backfill_docs INTEGER)")
    con.execute("INSERT INTO admrul_nodes VALUES ('900','9','영업신고 처리: 고시*','고시','시험부','제1조(목적) 이 고시는 ...')")
    con.execute(f"INSERT INTO admrul_law_links (mst, law_key, law_name, law_norm) VALUES ('900','{LAW}','시험/영업법','시험/영업법')")
    con.execute("INSERT INTO minwon_form_links (code, mw_name, mw_org, law_key, form_law_name, law_norm, form_key, form_no, form_title, match_tier, period) "
                "VALUES ('M1','영업 신고','시험부','LAW:000099','시험/영업법 시행규칙','시험/영업법시행규칙','F1','별지 제1호서식','영업신고서','T1','3일')")
    con.commit()
    con.close()


INTERP = {"unit_key": "EXPC:1", "case_no": "26-0001", "title": "「시험/영업법」 제3조(신고 대상)", "interp_date": "2026-01-02",
          "primary_law_key": LAW, "citations": [{"law_key": LAW}], "query_summary": "이동형 영업도 신고 대상인지",
          "answer": "신고 대상입니다.", "authority_badge": "행정청 해석층(비규범)", "authority_tier": "moleg_expc"}
PRESS = {"unit_key": "PRESS:1/body", "title": "시험/영업법 개정 안내", "body": "시험/영업법 개정", "pub_date": "2026-01-03",
         "norm_agency": "시험부"}


class WikiVaultTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.gov = self.dir / "gov"
        _write_jsonl(self.gov / "view.jsonl", _view())
        _write_jsonl(self.gov / "ledger.jsonl", _ledger())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _canonical_root(self) -> Path:
        root = self.dir / "canonical"
        v = root / "b1" / "versions" / "V1"
        v.mkdir(parents=True)
        (root / "b1" / "versions" / "ACTIVE").write_text("V1", encoding="utf-8")
        _make_index_db(v / "index.db", _view(), _ledger())
        iv = root / "expc" / "versions" / "V1"
        iv.mkdir(parents=True)
        (root / "expc" / "versions" / "ACTIVE").write_text("V1", encoding="utf-8")
        _write_jsonl(iv / "interp.jsonl", [INTERP])
        _write_jsonl(iv / "press.jsonl", [PRESS])
        (root / "deterministic_bridges").mkdir()
        _make_bridges(root / "deterministic_bridges" / "bridges.sqlite")
        return root

    def test_clean_clone_governance_only(self):
        corpus = wv.CanonicalCorpus(governance_dir=self.gov)
        out = self.dir / "vault"
        res = wv.export_law_vault(out, corpus, laws=["시험/영업법"])
        self.assertEqual(res["laws"], 1)
        note = (out / "법령" / "시험_영업법.md").read_text(encoding="utf-8")
        self.assertIn(wv.TIER1_HEAD, note)
        self.assertIn(wv.TIER2_HEAD, note)
        self.assertNotIn(wv.TIER3_HEAD, note)  # empty section omitted
        self.assertNotIn("거짓", note)  # rejected excluded
        self.assertNotIn("hidden", note)  # q_ fields hidden
        self.assertTrue(note.startswith("---\nid: \"LAW:000001\""))
        self.assertTrue((out / "_INDEX.md").is_file())
        self.assertFalse((out / "해석례").exists())  # empty folder dropped
        rep = wv.verify_vault(out)
        self.assertEqual(rep["broken_links"], [])

    def test_canonical_subset_tiers_and_bidirectional_links(self):
        corpus = wv.CanonicalCorpus(canonical_root=self._canonical_root())
        out = self.dir / "vault"
        try:
            res = wv.export_law_vault(out, corpus, query="영업")
        finally:
            corpus.close()
        self.assertEqual(res["selected"], ["시험/영업법"])
        note = (out / "법령" / "시험_영업법.md").read_text(encoding="utf-8")
        t1, rest = note.split(wv.TIER2_HEAD)
        t2, t3 = rest.split(wv.TIER3_HEAD)
        self.assertIn("소관부처 회신", t1)
        self.assertIn("[[영업신고 처리_ 고시]]", t2)
        self.assertIn("[[시험_영업법 시행규칙 별지 제1호서식 영업신고서]]", t2)
        self.assertNotIn("EXPC", t1 + t2)
        self.assertIn("[비규범] [[EXPC_1_26-0001]]", t3)
        self.assertNotIn(wv.TIER4_HEAD, note)  # press off by default
        interp = (out / "해석례" / "EXPC_1_26-0001.md").read_text(encoding="utf-8")
        self.assertIn("[[시험_영업법]]", interp)
        self.assertIn("non_normative: true", interp)
        self.assertIn("[[시험_영업법]]", (out / "행정규칙" / "영업신고 처리_ 고시.md").read_text(encoding="utf-8"))
        self.assertIn("[[영업 신고]]", (out / "별지서식" / "시험_영업법 시행규칙 별지 제1호서식 영업신고서.md").read_text(encoding="utf-8"))
        rep = wv.verify_vault(out)
        for k in ("broken_links", "empty", "abs_paths", "pii", "interp_isolation_violations"):
            self.assertEqual(rep[k], [], k)

    def test_press_only_with_option_and_top_laws(self):
        corpus = wv.CanonicalCorpus(canonical_root=self._canonical_root())
        out = self.dir / "vault"
        try:
            res = wv.export_law_vault(out, corpus, top_laws=1, include_press=True)
        finally:
            corpus.close()
        self.assertEqual(res["selected"], ["시험/영업법"])  # 2 live tags vs 1
        note = (out / "법령" / "시험_영업법.md").read_text(encoding="utf-8")
        self.assertIn(wv.TIER4_HEAD, note)
        self.assertEqual(res["press"], 1)
        self.assertEqual(wv.verify_vault(out)["broken_links"], [])

    def test_select_by_id_and_unknown(self):
        corpus = wv.CanonicalCorpus(governance_dir=self.gov)
        self.assertEqual(corpus.select(laws=["000002"]), [LAW2])
        self.assertEqual(corpus.select(laws=["LAW:000001/제3조"]), [LAW])
        self.assertEqual(corpus.select(laws=["없는법"]), [])

    def test_verify_detects_broken_link(self):
        out = self.dir / "v"
        (out / "법령").mkdir(parents=True)
        (out / "법령" / "a.md").write_text("# a\n[[b]]\n", encoding="utf-8")
        self.assertEqual(wv.verify_vault(out)["broken_links"], ["a -> b"])

    def test_cli_subset(self):
        out = self.dir / "cli"
        r = subprocess.run([sys.executable, "-m", "governance.digest_loop", "export-obsidian", "--out", str(out),
                            "--governance", str(self.gov), "--canonical-root", str(self.dir / "none"), "--law", "다른법"],
                           cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual(res["selected"], ["다른법"])
        self.assertEqual(res["canonical"], "data/governance only")
        self.assertTrue((out / "법령" / "다른법.md").is_file())


if __name__ == "__main__":
    unittest.main()
