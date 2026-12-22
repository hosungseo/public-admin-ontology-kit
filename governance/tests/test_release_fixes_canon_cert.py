"""Regression tests for the canonical promotion, certification and agency-reply fixes (synthetic data only)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import canonical, certify, citation_guard as cg, serve  # noqa: E402

ROW_ID = "LAW:000001:제1조"
REAL_Q = "신청인은 확인서를 제출하여야 한다"
FAKE_Q = "신청인은 수수료 백만원을 납부하여야 한다"
AUDIT_OK = {"harmful_rate": 0.01, "wrong_rate": 0.03, "sample_items": 100, "wrong_H": 1, "wrong_L": 2}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def _json(self, name: str, obj) -> Path:
        p = self.dir / name
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return p

    def _rows(self) -> Path:
        return cg.atomic_write_jsonl(self.dir / "rows.jsonl", [{
            "id": ROW_ID, "src_type": "LAW", "law_id": "000001", "law_name": "시험법", "article_no": "제1조",
            "article": "제1조", "text": f"제1조(신청) {REAL_Q}.", "kind": "law_article",
        }])

    def _src(self, cites=(REAL_Q,), ids=None) -> Path:
        src = self.dir / "src"
        led = cg.build_ledger(cg.load_jsonl(self._rows()))
        uk = led[0]["unit_key"]
        tags = [{
            "tag_id": ids[i] if ids else f"t{i}", "identity": f"law_defs::{uk}::{i}", "category": "law_defs",
            "unit_key": uk, "fields": {"term": f"용어{i}"}, "cite": q, "value": "ok", "cite_check": "sufficient",
        } for i, q in enumerate(cites)]
        cg.atomic_write_jsonl(src / "ledger.jsonl", led)
        cg.atomic_write_jsonl(src / "tags.jsonl", tags)
        cg.atomic_write_jsonl(src / "checks.jsonl", cg.check_records(cg.EvidenceLedger(led, build_gram_index=False), tags))
        return src

    def _cli(self, cmd: str, *args) -> None:
        argv = ["canonical", cmd, "--batch", "b", "--out-root", str(self.dir / "out"),
                "--public-manifest", str(self.dir / "pub.json"), *map(str, args)]
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"), mock.patch("sys.stderr"):
            canonical.main()

    def _active(self) -> str:
        p = self.dir / "out/b/versions/ACTIVE"
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""


class PromotionGateTests(_Base):
    def _manifest(self, audit, items=None) -> Path:
        items = items or [{"id": "i1", "subject_id": ROW_ID, "task": "law_defs", "value": {"term": "확인서"}, "q": REAL_Q}]
        clean = cg.atomic_write_jsonl(self.dir / "clean.jsonl", items)
        return self._json("m.json", {"batches": {"k": {
            "status": "READY_FOR_CANONICAL", "clean_file": clean.name, "audit_result": audit,
            "stats": {"sha256": canonical.sha256_file(clean), "items": len(items), "spans_ok_rate": 1.0},
        }}})

    def _build_manifest(self, audit, items=None):
        return canonical.build_manifest_batch(self._manifest(audit, items), "k", [self._rows()], self.dir / "mb")

    # canon_cert-01
    def test_duplicate_tag_id_cannot_inherit_a_pass(self) -> None:
        for cites in ((FAKE_Q, REAL_Q), (REAL_Q, FAKE_Q)):
            with self.subTest(cites=cites), self.assertRaisesRegex(RuntimeError, "중복"):
                canonical.build_tag_batch(self._src(cites, ids=("same", "same")), self.dir / "b")
        src = self._src((REAL_Q, REAL_Q))
        rows = cg.load_jsonl(src / "checks.jsonl")
        cg.atomic_write_jsonl(src / "checks.jsonl", rows[:1] + [dict(rows[1], tag_id="t0")])
        with self.assertRaisesRegex(RuntimeError, "checks"):
            canonical.build_tag_batch(src, self.dir / "b")

    def test_manifest_batch_rejects_duplicate_item_ids(self) -> None:
        items = [{"id": "i1", "subject_id": ROW_ID, "task": "law_defs", "value": {"term": t}, "q": q}
                 for t, q in (("가", FAKE_Q), ("나", REAL_Q))]
        with self.assertRaisesRegex(RuntimeError, "중복"):
            self._build_manifest({"gate_pass_le_5pct": True, "true_H_rate": 0, "true_H": 0, "sample_n": 100}, items)

    def test_compute_status_does_not_share_a_duplicate_check(self) -> None:
        for cites in ((FAKE_Q, REAL_Q), (REAL_Q, FAKE_Q)):
            src = self._src(cites, ids=("same", "same"))
            certs = cg.atomic_write_jsonl(self.dir / "none.jsonl", [])
            for keep in (slice(None), slice(1, 2), slice(0, 1)):
                checks = cg.atomic_write_jsonl(self.dir / "c.jsonl", cg.load_jsonl(src / "checks.jsonl")[keep])
                view = certify.compute_status(certs, src / "ledger.jsonl", src / "tags.jsonl", checks)
                fake = next(r for r in view if r["cite"] == FAKE_Q)
                with self.subTest(cites=cites, keep=keep):
                    self.assertEqual((fake["mech"], fake["state"]), ("fail", "draft"))

    # canon_cert-02
    def _interp(self, q: str, text: str | None, concl: str | None = None, **kw):
        base = self.dir / "base"
        canonical.build_tag_batch(self._src(), base)
        res = cg.atomic_write_jsonl(self.dir / "res.jsonl", [{
            "id": "EXPC:900001", "doc_key": "EXPC:900001", "law": "시험기관",
            "items": [{"holding": "긍정", "q": q, "q_conclusion_sentence": concl or q}],
        }])
        if text is not None:
            kw["rows_jsonl"] = cg.atomic_write_jsonl(self.dir / "irows.jsonl", [
                {"id": "EXPC:900001", "doc_key": "EXPC:900001", "title": "시험", "text": text}])
        canonical.build_interp_batch(res, base, self.dir / "ib", include_repo_catalog=False, **kw)
        return cg.load_jsonl(self.dir / "ib/interp.jsonl")[0]

    def test_interp_quote_must_exist_in_source(self) -> None:
        text = "[제목] 시험\n[질의요지] 감면되는지?\n[회답] 감면 대상이 아닙니다.\n[이유] 규정이 없습니다."
        self.assertEqual(self._interp("감면 대상이 아닙니다.", text)["answer"], "감면 대상이 아닙니다.")
        with self.assertRaisesRegex(RuntimeError, "원문"):
            self._interp("감면 대상에 해당합니다.", text)
        with self.assertRaisesRegex(RuntimeError, "원문"):
            self._interp("감면 대상이 아닙니다.", text, concl="감면 대상에 해당합니다.")

    def test_interp_without_source_is_refused_and_quote_never_becomes_answer(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "원문이 없어"):
            self._interp("감면 대상입니다.", None)
        # Source text without a [회답] section: the model quote must not be stored as the official answer.
        self.assertEqual(self._interp("감면 대상입니다.", "검토 결과 감면 대상입니다.")["answer"], "")

    def test_interp_missing_source_paths_are_errors(self) -> None:
        text = "[회답] 감면 대상입니다."
        for name in ("expc_db", "lawids_db"):
            with self.subTest(name), self.assertRaisesRegex(RuntimeError, name):
                self._interp("감면 대상입니다.", text, **{name: self.dir / "no_such.db"})
        with self.assertRaisesRegex(RuntimeError, "rows_jsonl"):
            self._interp("감면 대상입니다.", None, rows_jsonl=self.dir / "typo.jsonl")

    # canon_cert-03
    def test_gate_id_needs_an_audit_summary(self) -> None:
        src = self._src()
        with self.assertRaises(SystemExit) as ctx:
            self._cli("tags", "--src", src, "--gate-id", "GATE-NEVER-RUN")
        self.assertEqual(ctx.exception.code, 2)
        with self.assertRaises(SystemExit):
            self._cli("interp", "--results-jsonl", self.dir / "r.jsonl", "--gate-id", "GATE-NEVER-RUN")
        self.assertEqual(self._active(), "")
        self._cli("tags", "--src", src, "--gate-id", "GATE-RUN", "--audit-summary", self._json("a.json", AUDIT_OK))
        self.assertTrue(self._active())

    # canon_cert-04
    def test_promote_recomputes_rates_when_counts_exist(self) -> None:
        build = self.dir / "b"
        canonical.build_tag_batch(self._src(), build)

        def promote(summary):
            return certify.promote(build, self.dir / "v", audit_summary_path=self._json("a.json", summary),
                                   max_wrong=0.4, prebuild_index=False)

        bad = {
            "zero_sample": {"harmful_rate": 0.0, "wrong_rate": 0.0, "sample_items": 0},
            "h_contradiction": {"harmful_rate": 0.0, "wrong_rate": 0.0, "sample_items": 100, "wrong_H": 90, "wrong_L": 10},
            "w_contradiction": {"harmful_rate": 0.0, "wrong_rate": 0.0, "sample_items": 100, "wrong_H": 0, "wrong_L": 30},
            "over_gate_within_rounding": {"harmful_rate": 0.05, "wrong_rate": 0.054, "sample_items": 1000, "wrong_H": 54, "wrong_L": 0},
            "count_without_sample": {"harmful_rate": 0.0, "wrong_rate": 0.0, "wrong_H": 50},
            "bool_count": {"harmful_rate": 0.0, "wrong_rate": 0.0, "sample_items": True, "wrong_H": 0},
            "nothing_asked": {"asked_items": 0},
        }
        for name, summary in bad.items():
            with self.subTest(name), self.assertRaises(RuntimeError):
                promote(summary)
        # Rates without counts (what ingest.py writes) and consistent, rounded counts still pass.
        promote({"harmful_rate": 0.0, "wrong_rate": 0.0})
        promote({"harmful_rate": 0.0333, "wrong_rate": 0.1, "sample_items": 30, "wrong_H": 1, "wrong_L": 2})

    def test_manifest_audit_needs_consistent_counts(self) -> None:
        ok = {"gate_pass_le_5pct": True, "true_H_rate": 0.02, "true_H": 2, "sample_n": 100}
        self._build_manifest(ok)
        bad = {
            "contradiction": {"true_H": 9, "true_H_rate": 0.0},
            "string_flag": {"gate_pass_le_5pct": "false"},
            "missing_h": {"true_H": None},
        }
        for name, change in bad.items():
            with self.subTest(name), self.assertRaises(RuntimeError):
                self._build_manifest({**ok, **change})

    def test_dualcert_audit_needs_n_and_h(self) -> None:
        good = canonical._dualcert_audit({"combined": {"n": 100, "H": 1, "H_pct": 1.0}})
        self.assertEqual((good["sample_n"], good["true_H"]), (100, 1))
        for comb in ({"n": 100}, {"n": 100, "h": 60}, {"H": 0}, {"n": 0, "H": 0}, {"n": 100, "H": 0, "H_pct": 60.0}):
            for entry in ({"combined": comb}, {"combined_unexposed": comb},
                          {"audits": {"inherited_combined_conservative": comb}}):
                with self.subTest(entry=entry), self.assertRaises(RuntimeError):
                    canonical._dualcert_audit(entry)

    # canon_cert-05
    def test_index_failure_keeps_previous_active(self) -> None:
        src = self._src()
        self._cli("tags", "--src", src)
        before, pub = self._active(), (self.dir / "pub.json").read_bytes()
        with mock.patch.object(serve, "prebuild_version_index", side_effect=OSError(28, "disk full")):
            with self.assertRaises(OSError):
                self._cli("tags", "--src", src)
            self.assertEqual(self._active(), before)
            self.assertEqual((self.dir / "pub.json").read_bytes(), pub)
            self.assertEqual([p.name for p in (self.dir / "out/b/versions").iterdir() if p.is_dir()], [before])
            # certify.promote alone keeps its in-memory fallback contract.
            build = self.dir / "b"
            canonical.build_tag_batch(src, build)
            dest = certify.promote(build, self.dir / "v")
        self.assertEqual((self.dir / "v/ACTIVE").read_text(encoding="utf-8").strip(), dest.name)

    # canon_cert-06
    def test_failed_manifest_write_keeps_previous_file(self) -> None:
        pub = self.dir / "pub.json"
        (self.dir / "b").mkdir()
        canonical.write_manifest(self.dir, "b", {"n": 1}, pub)
        old = pub.read_bytes(), (self.dir / "b/MANIFEST.json").read_bytes()
        real_open = open

        def short_open(file, mode="r", *a, **k):
            fh = real_open(file, mode, *a, **k)
            if "w" in mode:
                def write(text):
                    type(fh).write(fh, text[:5])
                    raise OSError(28, "disk full")
                proxy = mock.MagicMock(wraps=fh)
                proxy.__enter__.return_value = proxy
                proxy.__exit__.side_effect = lambda *_: fh.close()
                proxy.write.side_effect = write
                return proxy
            return fh

        with mock.patch("builtins.open", short_open), mock.patch("io.open", short_open):
            for target in (pub, None):
                with self.assertRaises(OSError):
                    canonical.write_manifest(self.dir, "b", {"n": 2}, target)
        self.assertEqual((pub.read_bytes(), (self.dir / "b/MANIFEST.json").read_bytes()), old)
        with mock.patch.object(cg, "atomic_write_text", wraps=cg.atomic_write_text) as spy:
            canonical.write_manifest(self.dir, "b", {"n": 3}, pub)
        self.assertEqual([c.args[0].name for c in spy.call_args_list], ["MANIFEST.json", "pub.json"])
        self.assertTrue(pub.read_bytes().endswith(b"}\n"))

    # canon_cert-07
    def test_empty_press_source_is_refused(self) -> None:
        base = self.dir / "base"
        canonical.build_tag_batch(self._src(), base)
        (self.dir / "press.jsonl").write_text("\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "0건"):
            canonical.build_press_batch(self.dir / "press.jsonl", base, self.dir / "pb")


class ServiceStatusTests(_Base):
    """canon_cert-09: a discontinued service stays stale until a reply says it is active again."""

    def _view(self, *replies):
        src = self._src()
        cert = self.dir / "cert.jsonl"
        cert.unlink(missing_ok=True)
        inq_rows = cg.atomic_write_jsonl(self.dir / "inq_rows.jsonl", [{"inq_id": "INQ-901", "status": "pending_agency_reply"}])
        for i, (decision, status, fields) in enumerate(replies, 1):
            certify.add_certification(
                cert, src / "ledger.jsonl", src / "tags.jsonl", "t0", decision, "tier_g", "시험기관",
                category="law_defs", ref="INQ-901", agency_answer=f"회신 {i}", agency_fields=fields,
                answered_at=f"2026-01-0{i}", inquiries_path=inq_rows, service_status=status,
            )
        view = certify.compute_status(cert, src / "ledger.jsonl", src / "tags.jsonl", src / "checks.jsonl")
        top = max(view, key=lambda r: r["rank"])
        return top, cg.load_jsonl(inq_rows)[0]["status"]

    def test_later_reply_without_status_does_not_revive(self) -> None:
        stop = ("supplement", "discontinued", {"term": "중단"})
        for later in (("supplement", None, {"term": "수정"}), ("certify", None, None)):
            top, inq = self._view(stop, later)
            with self.subTest(later=later):
                self.assertEqual(top["state"], "stale")
                self.assertEqual(top["cert"]["service_status"], "discontinued")
                self.assertTrue(any("2026-01-01" in w and "사업 중단" in w for w in top["why"]))
                self.assertEqual(inq, "stale")

    def test_explicit_active_revives(self) -> None:
        top, inq = self._view(
            ("supplement", "discontinued", {"term": "중단"}), ("supplement", "active", {"term": "재개"}),
            ("supplement", None, {"term": "수정"}),
        )
        self.assertEqual(top["state"], "certified_g")
        self.assertEqual(inq, "answered")


if __name__ == "__main__":
    unittest.main()
