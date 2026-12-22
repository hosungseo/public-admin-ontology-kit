"""Tests for governance.digest_loop: draft feedback loop invariants and Obsidian export."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import citation_guard as cg, digest_loop as dl, serve  # noqa: E402

LAW_KEY = "LAW:000001/제3조/제1항"
LAW_TEXT = "① 영업을 하려는 자는 시장·군수·구청장에게 신고하여야 한다."
PRESS_KEY = "PRESS:N1/p1"
EXPC_KEY = "EXPC:2026-001"


def _ledger_rows() -> list[dict]:
    return [
        {"kind": "law_article", "src_type": "LAW", "unit_key": LAW_KEY, "doc": "LAW:000001",
         "law_name": "시험법", "article": "제3조", "unit": "제1항", "effective": "2026-01-01",
         "eid": "e1", "sha": "x", "text": LAW_TEXT},
        {"kind": "press_release", "src_type": "PRESS", "unit_key": PRESS_KEY, "source_role": "context_only",
         "non_binding": True, "title": "보도", "text": "정부는 영업 신고 절차를 간소화한다고 밝혔다."},
        {"kind": "expc", "src_type": "EXPC", "unit_key": EXPC_KEY, "title": "해석례",
         "text": "신고 대상에는 이동형 영업도 포함된다고 회신함."},
    ]


class DigestLoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = self.dir / "digests.jsonl"
        self.ledger = cg.EvidenceLedger(_ledger_rows())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _submit(self, **kw):
        base = dict(title="신고 주체 경계", body="이동형 영업도 신고 대상인지 질의가 잦다.")
        base.update(kw)
        return dl.submit_digest(self.store, self.ledger, **base)

    def test_submit_is_draft_and_idempotent(self):
        a = self._submit(source_key=LAW_KEY, quote="시장·군수·구청장에게 신고하여야 한다")
        b = self._submit(source_key=LAW_KEY, quote="시장·군수·구청장에게 신고하여야 한다")
        self.assertEqual(a["state"], dl.STATE_DRAFT)
        self.assertEqual(a["digest_id"], b["digest_id"])
        self.assertEqual(a["check"]["mech"], "pass")
        self.assertEqual(len(dl.read_events(self.store)), 1)

    def test_promote_passes_with_valid_quote(self):
        d = self._submit(source_key=LAW_KEY, quote="시장·군수·구청장에게 신고하여야 한다")
        p = dl.promote_digest(self.store, self.ledger, d["digest_id"], by="검토자")
        self.assertEqual(p["state"], dl.STATE_REVIEWED)
        row = dl.to_view_row(p)
        self.assertTrue(row["certified"])
        self.assertEqual(row["unit_key"], LAW_KEY)
        self.assertTrue(row["identity"].startswith("digest::" + LAW_KEY))

    def test_missing_quote_blocks_promotion(self):
        d = self._submit(source_key=LAW_KEY, quote="")
        with self.assertRaises(dl.PromotionBlocked) as cm:
            dl.promote_digest(self.store, self.ledger, d["digest_id"], by="검토자")
        self.assertIn("불-1", str(cm.exception))
        self.assertEqual(dl.list_digests(self.store)[0]["state"], dl.STATE_DRAFT)

    def test_missing_source_key_blocks_promotion(self):
        d = self._submit(quote="신고하여야 한다")
        with self.assertRaises(dl.PromotionBlocked):
            dl.promote_digest(self.store, self.ledger, d["digest_id"], by="검토자")

    def test_fabricated_quote_blocks_promotion(self):
        d = self._submit(source_key=LAW_KEY, quote="허가를 받아야 한다는 규정은 없다")
        self.assertEqual(d["check"]["mech"], "fail")
        with self.assertRaises(dl.PromotionBlocked) as cm:
            dl.promote_digest(self.store, self.ledger, d["digest_id"], by="검토자")
        self.assertIn("불-2", str(cm.exception))
        self.assertEqual(dl.list_digests(self.store, dl.STATE_DRAFT)[0]["digest_id"], d["digest_id"])

    def test_press_source_never_promotes(self):
        d = self._submit(source_key=PRESS_KEY, quote="영업 신고 절차를 간소화한다")
        self.assertTrue(d["non_binding"])
        with self.assertRaises(dl.PromotionBlocked) as cm:
            dl.promote_digest(self.store, self.ledger, d["digest_id"], by="검토자")
        self.assertIn("불-3", str(cm.exception))

    def test_certified_g_requires_agency_ref(self):
        d = self._submit(source_key=LAW_KEY, quote="신고하여야 한다")
        with self.assertRaises(dl.PromotionBlocked) as cm:
            dl.promote_digest(self.store, self.ledger, d["digest_id"], by="검토자", level=dl.STATE_CERTIFIED_G)
        self.assertIn("불-4", str(cm.exception))
        p = dl.promote_digest(self.store, self.ledger, d["digest_id"], by="검토자",
                              level=dl.STATE_CERTIFIED_G, agency_ref="INQ-901")
        self.assertEqual(p["state"], dl.STATE_CERTIFIED_G)

    def test_expc_promotes_to_interpretation_layer(self):
        d = self._submit(source_key=EXPC_KEY, quote="이동형 영업도 포함된다")
        p = dl.promote_digest(self.store, self.ledger, d["digest_id"], by="검토자")
        self.assertEqual(p["layer"], dl.LAYER_INTERP)

    def test_promotion_rechecks_against_current_ledger(self):
        d = self._submit(source_key=LAW_KEY, quote="신고하여야 한다")
        changed = _ledger_rows()
        changed[0]["text"] = "① 영업을 하려는 자는 허가를 받아야 한다."
        with self.assertRaises(dl.PromotionBlocked):
            dl.promote_digest(self.store, cg.EvidenceLedger(changed), d["digest_id"], by="검토자")

    def test_only_draft_can_be_promoted_and_reject(self):
        d = self._submit(source_key=LAW_KEY, quote="신고하여야 한다")
        dl.reject_digest(self.store, d["digest_id"], by="검토자", reason="중복")
        with self.assertRaises(dl.PromotionBlocked):
            dl.promote_digest(self.store, self.ledger, d["digest_id"], by="검토자")
        self.assertEqual(dl.list_digests(self.store)[0]["state"], dl.STATE_REJECTED)

    def test_invalid_kind(self):
        with self.assertRaises(ValueError):
            self._submit(kind="opinion")

    def test_obsidian_export(self):
        ok = self._submit(source_key=LAW_KEY, quote="신고하여야 한다", tags=["음식점"])
        dl.promote_digest(self.store, self.ledger, ok["digest_id"], by="검토자")
        self._submit(title="보도 요약", body="간소화 발표", source_key=PRESS_KEY, quote="간소화한다")
        view = [{"tag_id": "apply_duty#01", "identity": "apply_duty::" + LAW_KEY + "::S1", "category": "apply_duty",
                 "unit_key": LAW_KEY, "state": "certified_g", "fields": {"kind": "신고"}, "cite": "신고하여야 한다"},
                {"tag_id": "apply_duty#02", "category": "apply_duty", "unit_key": LAW_KEY, "state": "rejected"}]
        out = self.dir / "wiki"
        counts = dl.export_obsidian_wiki(out, ledger_rows=_ledger_rows(), view_rows=view,
                                         digests=dl.list_digests(self.store))
        self.assertEqual(counts["canonical"], 1)
        self.assertEqual(counts["digest"], 2)
        self.assertEqual(counts["source"], 1)
        self.assertEqual(counts["press"], 1)
        law_note = (out / "원문" / f"{dl.note_name(LAW_KEY)}.md").read_text(encoding="utf-8")
        self.assertTrue(law_note.startswith("---\n"))
        self.assertIn("[[digest/" + ok["digest_id"] + "]]", law_note)
        self.assertIn("[[정본/apply_duty_apply_duty_01]]", law_note)
        dnote = (out / "digest" / f"{ok['digest_id']}.md").read_text(encoding="utf-8")
        self.assertIn("tags: [digest, reviewed, boundary_case, 음식점]", dnote)
        self.assertIn(f"[[{dl.note_name(LAW_KEY)}]]", dnote)
        canon = (out / "정본" / "apply_duty_apply_duty_01.md").read_text(encoding="utf-8")
        self.assertIn("certified_g", canon)
        press = (out / "보도자료" / f"{dl.note_name(PRESS_KEY)}.md").read_text(encoding="utf-8")
        self.assertIn("non_binding", press)

    def test_cli_roundtrip(self):
        ledger_path = self.dir / "ledger.jsonl"
        ledger_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in _ledger_rows()) + "\n", encoding="utf-8")
        run = lambda *a: subprocess.run([sys.executable, "-m", "governance.digest_loop", *a],
                                        cwd=ROOT, capture_output=True, text=True)
        r = run("submit", "--store", str(self.store), "--ledger", str(ledger_path), "--title", "t", "--body", "b",
                "--source-key", PRESS_KEY, "--quote", "간소화한다")
        self.assertEqual(r.returncode, 0, r.stderr)
        did = json.loads(r.stdout)["digest_id"]
        r = run("promote", "--store", str(self.store), "--ledger", str(ledger_path), "--id", did, "--by", "x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("draft 유지", r.stderr)

    def test_serve_promoted_digest_integration_and_invariants(self):
        # 1. 거버넌스 최소 원장 + 승격/초안/기각/변조 PRESS/해석례 digest 혼합 저장소 구성
        vdir = self.dir / "gov"
        vdir.mkdir()
        ledger_rows = _ledger_rows()
        (vdir / "ledger.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in ledger_rows) + "\n",
            encoding="utf-8",
        )
        view_rows = [
            {
                "tag_id": "apply_duty#01",
                "identity": f"apply_duty::{LAW_KEY}::S1",
                "category": "apply_duty",
                "unit_key": LAW_KEY,
                "state": "certified_g",
                "certified": True,
                "fields": {"kind": "신고", "authority": "시장·군수·구청장"},
                "cite": "시장·군수·구청장에게 신고하여야 한다",
                "source": "시험법 제3조 제1항",
            }
        ]
        (vdir / "view.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in view_rows) + "\n",
            encoding="utf-8",
        )

        # (a) 정상 승격 규범 digest (reviewed)
        d_ok = self._submit(
            title="이동형 영업 신고 경계",
            body="이동형 영업도 시장·군수·구청장에게 신고하여야 한다.",
            source_key=LAW_KEY,
            quote="시장·군수·구청장에게 신고하여야 한다",
            tags=["이동형"],
        )
        dl.promote_digest(self.store, self.ledger, d_ok["digest_id"], by="검토자")

        # (b) 정상 승격 해석층 digest (EXPC -> interpretation layer)
        d_expc = self._submit(
            title="이동형 영업 유권해석 요약",
            body="법제처 해석례상 이동형 영업도 신고 대상에 포함된다.",
            source_key=EXPC_KEY,
            quote="이동형 영업도 포함된다",
        )
        dl.promote_digest(self.store, self.ledger, d_expc["digest_id"], by="검토자")

        # (c) draft / rejected digest (서빙에 절대 노출 금지)
        d_draft = self._submit(
            title="미검토 초안 특이키워드Z",
            body="초안 전용 특이키워드Z 내용",
            source_key=LAW_KEY,
            quote="신고하여야 한다",
        )
        d_rej = self._submit(
            title="기각된 메모 특이키워드R",
            body="기각 전용 특이키워드R 내용",
            source_key=LAW_KEY,
            quote="신고하여야 한다",
        )
        dl.reject_digest(self.store, d_rej["digest_id"], by="검토자", reason="중복")

        # (d) JSONL 변조 공격 주입: 가짜 승격 PRESS, 인용 없는 certified_g, agency_ref 없는 certified_g, EXPC를 normative로 위장
        tampered_events = [
            {
                "event": "submit",
                "digest_id": "DG-FAKEPRESS",
                "identity": f"digest::{PRESS_KEY}::DG-FAKEPRESS",
                "category": "digest",
                "kind": "summary",
                "title": "변조 보도자료 특이키워드P",
                "body": "보도자료로 규범층 오염 시도",
                "source_key": PRESS_KEY,
                "quote": "영업 신고 절차를 간소화한다",
                "state": "reviewed",
                "check": {"mech": "pass"},
                "layer": "normative",
                "non_binding": False,
            },
            {
                "event": "submit",
                "digest_id": "DG-NOAGENCY",
                "identity": f"digest::{LAW_KEY}::DG-NOAGENCY",
                "category": "digest",
                "kind": "summary",
                "title": "회신없는 골드 위장 특이키워드G",
                "body": "agency_ref 없이 certified_g 위장",
                "source_key": LAW_KEY,
                "quote": "신고하여야 한다",
                "state": "certified_g",
                "agency_ref": "",
                "check": {"mech": "pass"},
                "layer": "normative",
            },
            {
                "event": "submit",
                "digest_id": "DG-STALEQUOTE",
                "identity": f"digest::{LAW_KEY}::DG-STALEQUOTE",
                "category": "digest",
                "kind": "summary",
                "title": "원문불일치 인용 특이키워드S",
                "body": "원문에 없는 구절로 위장",
                "source_key": LAW_KEY,
                "quote": "원문에 절대 없는 문장입니다",
                "state": "reviewed",
                "check": {"mech": "pass"},
                "layer": "normative",
            },
        ]
        with open(self.store, "a", encoding="utf-8") as fh:
            for ev in tampered_events:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")

        idx = serve.FTSIndex(
            view_path=vdir / "view.jsonl",
            ledger_path=vdir / "ledger.jsonl",
            digest_store=self.store,
        )
        try:
            # 승격된 2건(d_ok, d_expc)만 적재되고 draft/rejected/변조 3건은 모두 차단되어야 함
            self.assertEqual(idx.digest_count, 2)
            # 규범층 view_docs는 digest로 오염되지 않음 (원래 1건 유지)
            self.assertEqual(len(idx.view), 1)
            self.assertIsNone(idx.get_digest(d_draft["digest_id"]))
            self.assertIsNone(idx.get_digest(d_rej["digest_id"]))
            self.assertIsNone(idx.get_digest("DG-FAKEPRESS"))
            self.assertIsNone(idx.get_digest("DG-NOAGENCY"))
            self.assertIsNone(idx.get_digest("DG-STALEQUOTE"))

            # 층 분리 확인: EXPC는 interpretation, LAW는 normative
            norm_hits = idx.search_digests("이동형 영업", layer="normative")
            interp_hits = idx.search_digests("이동형 영업", layer="interpretation")
            self.assertEqual([h["digest_id"] for h in norm_hits], [d_ok["digest_id"]])
            self.assertEqual([h["digest_id"] for h in interp_hits], [d_expc["digest_id"]])
            self.assertEqual(idx.search_digests("특이키워드Z"), [])
            self.assertEqual(idx.search_digests("특이키워드P"), [])

            # MCP search: 규범층 results([eN])와 분리된 digests 필드로 안전 조회
            app = serve.MCPApp(idx)
            s_out = app.call_tool("search", {"query": "이동형 영업 신고", "k": 5})
            self.assertIn("digests", s_out)
            self.assertIn("digests_notice", s_out)
            self.assertTrue(all(r["kind"] != "digest" for r in s_out["results"]))
            self.assertTrue(any(d["digest_id"] == d_ok["digest_id"] for d in s_out["digests"]))
            # [eN] 발급 장부(registry)에 digest가 혼입되지 않음
            issued = app.registry.resolve()
            self.assertTrue(all(v.get("kind") != "digest" for v in issued.values()))

            # MCP get_evidence: 해당 조문 원문과 연결된 related_digests 함께 조회
            ev_out = app.call_tool("get_evidence", {"unit_key": LAW_KEY})
            self.assertIn("related_digests", ev_out)
            self.assertEqual(ev_out["related_digests"][0]["digest_id"], d_ok["digest_id"])

            # MCP search_digests / get_digest
            sd_out = app.call_tool("search_digests", {"query": "이동형 영업", "layer": "interpretation"})
            self.assertTrue(sd_out["normative_isolated"])
            self.assertEqual(sd_out["results"][0]["digest_id"], d_expc["digest_id"])
            gd_out = app.call_tool("get_digest", {"digest_id": d_ok["digest_id"]})
            self.assertEqual(gd_out["digest"]["digest_id"], d_ok["digest_id"])
            gd_miss = app.call_tool("get_digest", {"digest_id": d_draft["digest_id"]})
            self.assertIn("error", gd_miss)

            # check_citations: digest를 억지로 근거에 넣어도 규범 근거 대체 차단
            cit_rep = serve.check_citations(
                "이동형 영업은 신고 대상이다 [e1].",
                {"e1": {"kind": "digest", "state": "reviewed", "cite": "신고하여야 한다", "text": "이동형 영업 신고"}},
            )
            self.assertFalse(cit_rep[0]["ok"])
            self.assertTrue(any("위키 digest" in iss for iss in cit_rep[0]["issues"]))

            # 핫리로드: draft 승격 즉시 재색인 반영
            dl.promote_digest(self.store, self.ledger, d_draft["digest_id"], by="검토자")
            hot_hits = idx.search_digests("특이키워드Z")
            self.assertEqual(len(hot_hits), 1)
            self.assertEqual(hot_hits[0]["digest_id"], d_draft["digest_id"])
        finally:
            idx.close()

    def test_serve_prebuild_index_with_sidecar_digests_and_cli(self):
        vdir = self.dir / "versions" / "20261219_000001"
        vdir.mkdir(parents=True)
        (self.dir / "versions" / "ACTIVE").write_text("20261219_000001\n", encoding="utf-8")
        (vdir / "ledger.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in _ledger_rows()) + "\n",
            encoding="utf-8",
        )
        (vdir / "view.jsonl").write_text(
            json.dumps(
                {
                    "tag_id": "apply_duty#01",
                    "identity": f"apply_duty::{LAW_KEY}::S1",
                    "category": "apply_duty",
                    "unit_key": LAW_KEY,
                    "state": "certified_g",
                    "certified": True,
                    "fields": {"kind": "신고"},
                    "cite": "시장·군수·구청장에게 신고하여야 한다",
                    "source": "시험법 제3조",
                },
                ensure_ascii=False,
            ) + "\n",
            encoding="utf-8",
        )
        sidecar = vdir / "digests.jsonl"
        d = dl.submit_digest(
            sidecar,
            self.ledger,
            title="사이드카 승격 노트",
            body="사이드카 자동 적재 검증용 이동형 영업 신고 안내",
            source_key=LAW_KEY,
            quote="신고하여야 한다",
        )
        dl.promote_digest(sidecar, self.ledger, d["digest_id"], by="검토자")
        db_path = serve.prebuild_version_index(vdir)
        self.assertTrue(db_path.exists())

        idx = serve.FTSIndex(versions_dir=self.dir / "versions")
        try:
            self.assertEqual(idx.digest_count, 1)
            hits = idx.search_digests("사이드카 자동 적재")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["digest_id"], d["digest_id"])
        finally:
            idx.close()

        # CLI digests 명령 확인
        proc = subprocess.run(
            [sys.executable, "-m", "governance.serve", "digests", "사이드카", "--versions", str(self.dir / "versions")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertTrue(out["normative_isolated"])
        self.assertEqual(out["results"][0]["digest_id"], d["digest_id"])


if __name__ == "__main__":
    unittest.main()
