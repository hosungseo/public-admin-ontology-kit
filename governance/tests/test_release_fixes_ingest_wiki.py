"""Regression tests for the release fixes in digest_loop, wiki_vault, press_ingest and expc_ingest (synthetic data only)."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import citation_guard as cg, digest_loop as dl, expc_ingest, ingest, press_ingest, serve, wiki_vault as wv  # noqa: E402

LAW = "LAW:000001"
KEY = f"{LAW}/제3조/제1항"
HUMAN = "시험법/제3조/제1항"
TEXT = "① 영업을 하려는 자는 시장에게 신고하여야 한다."
QUOTE = "시장에게 신고하여야 한다"
CHANGED = "① 영업을 하려는 자는 도지사의 허가를 받아야 한다."


def _unit(key: str = KEY, text: str = TEXT, name: str = "시험법", human: str = HUMAN) -> dict:
    return {"kind": "law_article", "src_type": "LAW", "unit_key": key, "human_key": human, "doc": key.split("/")[0],
            "law_name": name, "article": "제3조", "unit": "제1항", "eid": "e1", "sha": "x", "text": text}


def _interp(key: str = "EXPC:1", **kw) -> dict:
    # Same columns as the canonical interp.jsonl: no text/body.
    return {"unit_key": key, "doc_key": key, "kind": "expc", "src_type": "EXPC", "source_role": "official_interpretation",
            "non_normative": True, "title": "시험 해석", "query_summary": "이동형 영업도 신고 대상인지", "answer": "이동형 영업도 신고 대상에 포함됩니다.",
            "reason": "장소를 제한하는 규정이 없습니다.", **kw}


def _tag(tid: str, state: str, key: str = KEY, **kw) -> dict:
    return {"tag_id": tid, "identity": f"penalty::{tid}", "category": "penalty", "state": state, "unit_key": key,
            "mech": "pass", "fields": {"sanction": f"내용{tid}"}, "cite": QUOTE, **kw}


def _cert(ref: str, decision: str, **kw) -> dict:
    return {"identity": f"x::{ref}", "tag_id": ref, "level": "tier_g", "decision": decision, "ref": ref, "inquiry_id": ref, **kw}


def _write(p: Path, rows: list[dict]) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return p


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.gov = self.dir / "gov"
        self.store = self.dir / "digests.jsonl"
        self.out = self.dir / "wiki"
        self.put([_unit()])

    def put(self, ledger: list[dict], view: list[dict] = (), certs: list[dict] | None = None) -> None:
        _write(self.gov / "ledger.jsonl", ledger)
        _write(self.gov / "view.jsonl", list(view))
        if certs is not None:
            _write(self.gov / "certifications.jsonl", certs)

    def cli(self, *args: object, mod=dl) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = mod.main([str(a) for a in args])
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    def export(self, *args: object) -> tuple[int, str, str]:
        return self.cli("export-obsidian", "--out", self.out, "--governance", self.gov, *args)

    def vault(self, *args: object) -> tuple[int, str, str]:
        return self.export("--canonical-root", self.dir / "none", *args)

    def promoted(self, key: str = KEY, quote: str = QUOTE, ledger: list[dict] | None = None, **kw) -> str:
        led = cg.EvidenceLedger(ledger or [_unit()])
        d = dl.submit_digest(self.store, led, title=f"메모 {key}", body="본문", source_key=key, quote=quote)
        dl.promote_digest(self.store, led, d["digest_id"], by="검토자", **kw)
        return d["digest_id"]

    def served(self, **kw) -> set[str]:
        with contextlib.redirect_stderr(io.StringIO()):
            idx = serve.FTSIndex(view_path=self.gov / "view.jsonl", ledger_path=self.gov / "ledger.jsonl",
                                 digest_store=self.store, **kw)
        try:
            return {json.loads(r[0])["digest_id"] for r in idx.conn.execute("SELECT doc_json FROM digest_docs")}
        finally:
            idx.close()


class DigestServingTest(_Base):
    def test_02_changed_or_missing_unit_is_not_served(self) -> None:
        ids = {self.promoted(KEY), self.promoted(HUMAN)}
        self.assertEqual(self.served(), ids)
        self.put([_unit(text=CHANGED)])
        self.assertEqual(self.served(), set())
        self.put([_unit(key=f"{LAW}/제9조/제1항", human="시험법/제9조/제1항")])
        self.assertEqual(self.served(), set())

    def test_02_prebuilt_index_uses_the_same_check(self) -> None:
        did = self.promoted(HUMAN)
        for text, expected in ((TEXT, [did]), (CHANGED, [])):
            self.put([_unit(text=text)])
            with contextlib.redirect_stderr(io.StringIO()):
                db = serve.prebuild_version_index(self.gov, digest_store=self.store)
            con = sqlite3.connect(db)
            self.addCleanup(con.close)
            self.assertEqual([r[0] for r in con.execute("SELECT digest_id FROM digest_docs")], expected)

    def test_02_17_interpretation_digest_survives_presence_check(self) -> None:
        did = self.promoted("EXPC:1", "신고 대상에 포함됩니다", ledger=[_interp()])
        _write(self.gov / "interp.jsonl", [_interp()])
        self.assertEqual(self.served(), {did})
        with contextlib.redirect_stderr(io.StringIO()):
            con = sqlite3.connect(serve.prebuild_version_index(self.gov, digest_store=self.store))
        self.addCleanup(con.close)
        self.assertEqual([r[0] for r in con.execute("SELECT digest_id FROM digest_docs")], [did])
        _write(self.gov / "interp.jsonl", [_interp(answer="포함되지 않습니다.")])
        self.assertEqual(self.served(), set())

    def test_02_units_in_canonical_batches_are_found(self) -> None:
        far = _unit(key="LAW:000009/제1조/본문", human="먼법/제1조/본문", name="먼법")
        ids = {self.promoted(far["unit_key"], ledger=[far]), self.promoted("EXPC:1", "신고 대상에 포함됩니다", ledger=[_interp()])}
        root = self.dir / "canonical"
        for name, ledger, interp in (("tags_b", [far], []), ("interp_b", [], [_interp()])):
            v = root / name / "versions" / "V1"
            _write(v / "ledger.jsonl", ledger)
            _write(v / "view.jsonl", [_tag("a", "checked", far["unit_key"])] if ledger else [])
            if interp:
                _write(v / "interp.jsonl", interp)
            serve.prebuild_version_index(v)
            (root / name / "versions" / "ACTIVE").write_text("V1", encoding="utf-8")
        self.assertEqual(self.served(canonical_root=root, canonical_manifest=self.dir / "none.json"), ids)
        self.assertEqual(self.served(), set())

    def test_17_quote_must_stay_inside_one_column(self) -> None:
        led = cg.EvidenceLedger([_interp()])
        for quote, mech in (("신고 대상에 포함됩니다", "pass"), ("장소를 제한하는 규정이 없습니다", "pass"),
                            ("신고 대상인지 이동형 영업도", "fail"), ("없는 문장입니다", "fail")):
            self.assertEqual(dl.guard_digest(led, {"source_key": "EXPC:1", "quote": quote})["mech"], mech, quote)

    def test_06_certified_g_needs_a_confirmed_reply(self) -> None:
        certs = [_cert("INQ-901", "supplement"), _cert("INQ-902", "pending_agency_reply"),
                 _cert("INQ-903", "supplement"), _cert("재검토:INQ-903", "reject", inquiry_id="INQ-903", identity="x::INQ-903")]
        self.put([_unit()], certs=certs)
        led = self.gov / "ledger.jsonl"
        rc, out, _ = self.cli("submit", "--store", self.store, "--ledger", led, "--title", "t", "--body", "b",
                              "--source-key", KEY, "--quote", QUOTE)
        self.assertEqual(rc, 0)
        did = json.loads(out)["digest_id"]
        base = ("promote", "--store", self.store, "--ledger", led, "--id", did, "--by", "x", "--level", "certified_g")
        for ref in ("-", "INQ-999", "INQ-902", "INQ-903"):
            rc, _, err = self.cli(*base, "--agency-ref", ref)
            self.assertEqual((rc, "불-4" in err), (2, True), ref)
        self.assertEqual(self.cli(*base, "--agency-ref", "INQ-901")[0], 0)
        self.assertEqual(self.served(), {did})
        # The serving side checks again: a withdrawn confirmation takes the digest down.
        self.put([_unit()], certs=[*certs, _cert("INQ-901", "reject")])
        self.assertEqual(self.served(), set())

    def test_06_missing_reply_records_fail_closed(self) -> None:
        did = self.promoted(level=dl.STATE_CERTIFIED_G, agency_ref="INQ-901")
        self.assertEqual(self.served(), set())
        rc, _, err = self.cli("promote", "--store", self.store, "--ledger", self.gov / "ledger.jsonl", "--id", did,
                              "--by", "x", "--level", "certified_g", "--agency-ref", "INQ-901")
        self.assertEqual(rc, 1)
        self.assertIn("회신 기록", err)

    def test_12_corrected_quote_is_recorded(self) -> None:
        led = cg.EvidenceLedger([_unit()])

        def submit(quote: str) -> dict:
            return dl.submit_digest(self.store, led, title="t", body="b", source_key=KEY, quote=quote)

        self.assertEqual(submit("틀린 인용문")["check"]["mech"], "fail")
        d = submit(QUOTE)
        self.assertEqual((d["quote"], d["check"]["mech"], d["state"]), (QUOTE, "pass", "draft"))
        self.assertEqual(submit(QUOTE)["digest_id"], d["digest_id"])
        self.assertEqual(len(dl.read_events(self.store)), 2)
        dl.promote_digest(self.store, led, d["digest_id"], by="x")
        with self.assertRaises(ValueError):
            submit("신고하여야 한다")


class WikiExportTest(_Base):
    def note(self, did: str) -> str:
        return (self.out / "digest" / f"{did}.md").read_text(encoding="utf-8")

    def test_03_export_marks_outdated_promoted_digest(self) -> None:
        did = self.promoted()
        self.assertEqual(self.export("--store", self.store)[0], 0)
        self.assertIn('state: "reviewed"', self.note(did))
        self.put([_unit(text=CHANGED)])
        _, _, err = self.export("--store", self.store)
        self.assertIn('state: "stale"', self.note(did))
        self.assertIn("근거로 인용하지 않는다", self.note(did))
        self.assertNotIn("reviewed", self.note(did))
        self.assertIn(did, err)

    def test_03_extra_ledger_units_are_not_outdated(self) -> None:
        did = self.promoted("EXPC:1", "신고 대상에 포함됩니다", ledger=[_interp()])
        extra = _write(self.dir / "interp.jsonl", [_interp()])
        self.export("--store", self.store, "--extra-ledger", extra)
        self.assertIn('state: "reviewed"', self.note(did))
        self.assertIn("이동형 영업도 신고 대상에 포함됩니다.", (self.out / "해석례" / "EXPC_1.md").read_text(encoding="utf-8"))

    def test_04_reexport_removes_generated_notes_only(self) -> None:
        a, b = self.promoted(), self.promoted(HUMAN)
        self.export("--store", self.store)
        mine = self.out / "digest" / "내 메모.md"
        mine.write_text("직접 쓴 글", encoding="utf-8")
        edited = self.out / "digest" / f"{b}.md"
        edited.write_text(edited.read_text(encoding="utf-8") + "덧붙인 메모\n", encoding="utf-8")
        for did in (a, b):
            dl.reject_digest(self.store, did, by="x", reason="r")
        _, _, err = self.export("--store", self.store)
        self.assertFalse((self.out / "digest" / f"{a}.md").exists())
        self.assertTrue(mine.exists())
        self.assertTrue(edited.exists())
        self.assertIn(b, err)

    def test_04_law_vault_reports_notes_of_earlier_runs(self) -> None:
        self.put([_unit(), _unit("LAW:000002/제1조/본문", name="다른법")])
        self.vault("--law", "시험법")
        rc, out, err = self.vault("--law", "다른법")
        self.assertEqual((rc, json.loads(out).get("previous_notes")), (0, 1))
        self.assertIn("이전 노트", err)
        self.assertTrue((self.out / "법령" / "시험법.md").exists())
        self.assertIn("[[시험법]]", (self.out / "_INDEX.md").read_text(encoding="utf-8"))

    def test_07_missing_governance_folder_is_an_error(self) -> None:
        for extra in ((), ("--canonical-root", self.dir / "none", "--law", "시험법")):
            rc, _, _ = self.cli("export-obsidian", "--out", self.out, "--governance", self.dir / "nope", *extra)
            self.assertEqual(rc, 1, extra)
            self.assertFalse(self.out.exists())

    def test_11_long_keys_do_not_overwrite_each_other(self) -> None:
        keys = [f"ORDANNEX:1/별표 1/{'긴제목' * 45}/제{i}호" for i in (1, 2, 3)]
        self.put([_unit(k, human="") for k in keys], [_tag(f"t{i}", "checked", k) for i, k in enumerate(keys)])
        self.export()
        sources = {p.stem for p in (self.out / "원문").glob("*.md")}
        self.assertEqual(len(sources), 3)
        linked = {re.search(r"근거: \[\[(.+?)\]\]", p.read_text(encoding="utf-8")).group(1) for p in (self.out / "정본").glob("*.md")}
        self.assertEqual(linked, sources)
        self.assertEqual(dl.note_name("가" * 120), "가" * 120)

    def test_13_user_tags_cannot_imitate_a_state(self) -> None:
        d = dl.submit_digest(self.store, cg.EvidenceLedger([_unit()]), title="t", body="b", source_key=KEY, quote=QUOTE,
                             tags=["certified_g", "#Reviewed", "canonical", "음식점"])
        self.export("--store", self.store)
        self.assertIn("tags: [digest, draft, boundary_case, 음식점]", self.note(d["digest_id"]))

    def test_14_stale_tag_is_not_a_canonical_note(self) -> None:
        self.put([_unit()], [_tag("a", "stale"), _tag("b", "checked")])
        _, out, _ = self.export()
        self.assertEqual(json.loads(out)["canonical"], 1)

    def test_15_subset_mode_rejects_ignored_options(self) -> None:
        for extra in (("--store", self.store), ("--extra-ledger", "x.jsonl"), ("--no-drafts",)):
            self.assertEqual(self.vault("--law", "시험법", *extra)[0], 2, extra)


class LawVaultTest(_Base):
    def law_note(self, name: str = "시험법") -> str:
        return (self.out / "법령" / f"{name}.md").read_text(encoding="utf-8")

    def bridge_vault(self, *laws: str, limit: int = 40) -> dict:
        corpus = wv.CanonicalCorpus(governance_dir=self.gov, bridges_db=self.dir / "bridges.sqlite")
        try:
            return wv.export_law_vault(self.out, corpus, laws=laws, max_per_section=limit)
        finally:
            corpus.close()

    def bridges(self, rules: list[tuple[str, str, str]], forms: list[tuple[str, str]] = ()) -> None:
        con = sqlite3.connect(self.dir / "bridges.sqlite")
        con.execute("CREATE TABLE admrul_nodes (mst TEXT, name TEXT, kind TEXT, ministry TEXT, art1_snip TEXT)")
        con.execute("CREATE TABLE admrul_law_links (mst TEXT, law_key TEXT)")
        con.execute("CREATE TABLE minwon_form_links (code TEXT, mw_name TEXT, mw_org TEXT, law_key TEXT, law_norm TEXT, form_key TEXT, "
                    "form_no TEXT, form_title TEXT, form_law_name TEXT, match_tier TEXT, period TEXT, fee TEXT)")
        for mst, name, law in rules:
            con.execute("INSERT INTO admrul_nodes VALUES (?, ?, '훈령', ?, '')", (mst, name, f"기관{mst}"))
            con.execute("INSERT INTO admrul_law_links VALUES (?, ?)", (mst, law))
        for no, law in forms:
            con.execute("INSERT INTO minwon_form_links VALUES ('M', ?, '', ?, '', ?, ?, '신고서', '시험법 시행규칙', 'T1', '', '')",
                        (f"민원{no}", law, f"F{no}", f"별지 제{no}호"))
        con.commit()
        con.close()

    def test_01_unverified_tags_are_kept_out_of_tier2(self) -> None:
        self.put([_unit(), _unit("LAW:000002/제1조/본문", name="다른법")],
                 [_tag("ok", "reviewed"), _tag("wait", "pending_agency_reply", mech=None), _tag("raw", "draft"),
                  _tag("bad", "checked", mech="fail"),
                  *[_tag(f"w{i}", "pending_agency_reply", "LAW:000002/제1조/본문", mech=None) for i in range(5)]])
        self.vault("--law", "시험법")
        note = self.law_note()
        self.assertIn("tier2_count: 1", note)
        tier2, _, rest = note.split(wv.TIER2_HEAD)[1].partition("\n## ")
        self.assertIn("내용ok", tier2)
        for t in ("내용wait", "내용raw", "내용bad"):
            self.assertNotIn(t, tier2)
            self.assertIn(t, rest)
        self.assertIn("[회신 대기]", rest)
        self.assertIn("[초안]", rest)
        # Pending rows do not make a law rank higher either.
        self.assertEqual(json.loads(self.vault("--top-laws", 1)[1])["selected"], ["시험법"])

    def test_05_no_match_does_not_fall_back_to_top_laws(self) -> None:
        self.put([_unit()], [_tag("a", "checked")])
        corpus = wv.CanonicalCorpus(governance_dir=self.gov)
        self.assertEqual(corpus.select(laws=["없는법"], top_laws=2), [])
        self.assertEqual(corpus.select(query="없는주제", top_laws=2), [])
        self.assertEqual(corpus.select(top_laws=2), [LAW])

    def test_07_unknown_law_is_reported(self) -> None:
        rc, _, err = self.vault("--law", "오타법")
        self.assertEqual(rc, 1)
        self.assertIn("오타법", err)
        self.assertFalse(self.out.exists())
        rc, _, err = self.vault("--law", "시험법", "--law", "오타법")
        self.assertEqual(rc, 0)
        self.assertIn("오타법", err)
        self.assertIn("찾지 못함: 오타법", (self.out / "_INDEX.md").read_text(encoding="utf-8"))

    def test_08_cut_sections_show_the_full_count(self) -> None:
        self.bridges([(str(i), f"규칙{i}", LAW) for i in range(5)], [(str(i), LAW) for i in range(4)])
        self.bridge_vault("시험법", limit=2)
        note = self.law_note()
        self.assertIn("admrul_links: 5", note)
        self.assertIn("form_links: 4", note)
        self.assertEqual(re.findall(r"… 외 (\d+)건", note), ["3", "2"])
        self.assertIn("행정규칙 5 · 서식 4", (self.out / "_INDEX.md").read_text(encoding="utf-8"))

    def test_08_interpretations_beyond_the_limit_are_counted(self) -> None:
        corpus = wv.CanonicalCorpus(governance_dir=self.gov)
        corpus.interp_files = [_write(self.dir / "interp.jsonl", [_interp(f"EXPC:{i}", primary_law_key=LAW) for i in range(5)])]
        wv.export_law_vault(self.out, corpus, laws=["시험법"], max_per_section=2)
        self.assertIn("tier3_interp_count: 5", self.law_note())
        self.assertIn("… 외 3건", self.law_note())

    def test_09_shared_form_links_back_to_every_law(self) -> None:
        self.put([_unit(), _unit("LAW:000002/제1조/본문", name="시험법 시행규칙")])
        self.bridges([], [("1", LAW), ("1", "LAW:000002")])
        self.bridge_vault("시험법", "시험법 시행규칙")
        form = next((self.out / "별지서식").glob("*.md")).read_text(encoding="utf-8")
        self.assertIn("- [[시험법]]", form)
        self.assertIn("- [[시험법 시행규칙]]", form)

    def test_10_rules_with_the_same_name_get_their_own_note(self) -> None:
        self.bridges([("11", "처리 지침", LAW), ("12", "처리 지침", LAW), ("13", "단독 지침", LAW)])
        self.bridge_vault("시험법")
        self.assertEqual({p.stem for p in (self.out / "행정규칙").glob("*.md")}, {"처리 지침 11", "처리 지침 12", "단독 지침"})
        self.assertEqual(wv.verify_vault(self.out)["broken_links"], [])

    def test_16_press_about_a_longer_law_name_is_not_linked(self) -> None:
        corpus = wv.CanonicalCorpus(governance_dir=self.gov)
        rows = [{"unit_key": f"PRESS:{i}/body", "title": t, "body": ""} for i, t in
                enumerate(("유료시험법 개정", "유료시험법과 「시험법」 개정", "새 시험 법 시행"))]
        corpus.press_files = [_write(self.dir / "press.jsonl", rows)]
        b = {LAW: corpus.bundle(LAW)}
        corpus.attach_press(b)
        self.assertEqual([r["unit_key"] for r in b[LAW].press], ["PRESS:1/body", "PRESS:2/body"])


class IngestTest(_Base):
    def run_press(self, *args: object) -> object:
        argv, sys.argv = sys.argv, ["press_ingest", *map(str, args)]
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                press_ingest.main()
            return 0
        except SystemExit as exc:
            return exc.code
        finally:
            sys.argv = argv

    def test_18_empty_press_input_keeps_existing_output(self) -> None:
        good = _write(self.dir / "p.jsonl", [{"unit_key": "PRESS:1/body", "news_item_id": "1", "title": "제목", "body": "본문입니다. " * 20}])
        empty, db = _write(self.dir / "e.jsonl", []), self.dir / "p.db"
        self.assertEqual(self.run_press("build-db", "--press-jsonl", good, "--out-db", db), 0)
        (self.dir / "emptydir").mkdir()
        keep = _write(self.dir / "keep.jsonl", [{"a": 1}])
        for args in (("build-db", "--press-jsonl", empty, "--out-db", db), ("build-db", "--out-db", db),
                     ("ingest", "--press-dir", self.dir / "emptydir", "--out-db", db, "--out-jsonl", keep)):
            self.assertIn("0건", str(self.run_press(*args)))
        con = sqlite3.connect(db)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("SELECT count(*) FROM press_docs").fetchone()[0], 1)
        self.assertTrue(keep.read_text(encoding="utf-8"))

    def test_19_duplicate_document_is_stored_once(self) -> None:
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        res = expc_ingest.save_expc_sqlite(con, [_interp(holdings=[{"holding": "긍정"}, {"holding": "부정"}]),
                                                 _interp(holdings=[{"holding": "기타"}])])
        self.assertEqual((res["docs"], res["holdings"]), (1, 1))
        self.assertEqual(con.execute("SELECT holding FROM expc_holdings").fetchall(), [("기타",)])
        self.assertEqual(con.execute("SELECT count(*) FROM expc_fts").fetchone()[0], 1)

    def test_schematag_id_split_over_lines_keeps_tag_ids_unique(self) -> None:
        rid = "LAW:000777:제4조@20260101"
        rows = _write(self.dir / "rows.jsonl", [{"id": rid, "kind": "법률", "law": "가상시설법", "art": "제4조",
                                                 "text": "시설을 운영하려는 자는 신고하여야 한다. 시장은 신고를 받아야 한다."}])
        items = [{"term": t, "q": q, "item_grade": g} for t, q, g in (
            ("가", "시설을 운영하려는 자는 신고하여야 한다.", "adopted"), ("나", "시설을 운영하려는 자", "rejected"),
            ("다", "시장은 신고를 받아야 한다.", "adopted"))]

        def tag_ids(name: str, lines: list[list[dict]]) -> list[str]:
            res = _write(self.dir / f"{name}.jsonl", [{"id": rid, "grade": "adopted", "items": x} for x in lines])
            ingest.ingest_schematag(rows, res, self.dir / name, category="my_cat")
            return [json.loads(x)["tag_id"] for x in (self.dir / name / "tags.jsonl").read_text(encoding="utf-8").splitlines()]

        one_line = [f"my_cat#{rid}#1", f"my_cat#{rid}#3"]
        self.assertEqual(tag_ids("one", [items]), one_line)
        self.assertEqual(tag_ids("split", [[x] for x in items]), one_line)
        self.assertEqual(tag_ids("uneven", [items[:2], items[2:]]), one_line)


if __name__ == "__main__":
    unittest.main()
