"""Regression tests for Cycle 16 EGM Release Readiness Audit (P0/P1 fixes).

Zero external API calls ($0, Jev=0), clean-clone portable (no dependency on runs/).
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from audit import judges, yesno  # noqa: E402
from governance import citation_guard as cg, ingest, serve  # noqa: E402
from mcp import server as legacy_mcp  # noqa: E402
from tag import crosscheck, lanes, schematag as st  # noqa: E402


class TestYesnoMissingVerdictSafety(unittest.TestCase):
    def test_missing_and_unparseable_verdict_keys_demote_to_candidate(self) -> None:
        self.assertEqual(yesno.parse_verdict("예"), "yes")
        self.assertEqual(yesno.parse_verdict("예, 원문과 일치"), "yes")
        self.assertEqual(yesno.parse_verdict("아니오"), "no")
        for bad in (None, "", "   ", "불명", "판정불가", "YES", 123):
            self.assertEqual(yesno.parse_verdict(bad), "undecided", msg=f"bad={bad!r}")

        # Missing required field 'target' must NEVER silently pass as 'yes'
        tag, demote, verdicts = yesno.evaluate_answer("apply_duty", {"kind": "예"})
        self.assertTrue(demote)
        self.assertEqual(tag, "undecided:target")
        self.assertEqual(verdicts, {"kind": "yes", "target": "undecided"})

        # Empty dict must demote both fields as undecided
        tag2, demote2, _ = yesno.evaluate_answer("apply_duty", {})
        self.assertTrue(demote2)
        self.assertEqual(tag2, "undecided:kind,target")

        # Explicit 'no' + missing key reports both and demotes
        tag3, demote3, _ = yesno.evaluate_answer("apply_duty", {"kind": "아니오"})
        self.assertTrue(demote3)
        self.assertEqual(tag3, "no:kind;undecided:target")

        # Both explicitly '예' passes without demotion
        tag4, demote4, _ = yesno.evaluate_answer("apply_duty", {"kind": "예", "target": "예"})
        self.assertFalse(demote4)
        self.assertEqual(tag4, "yes")


class TestUnattendedBatchResilience(unittest.TestCase):
    def test_schematag_ledger_creates_missing_parent_dir(self) -> None:
        orig_ledger = st.LEDGER
        try:
            with tempfile.TemporaryDirectory() as td:
                nested = Path(td) / "nonexistent_runs" / "sub" / "spend_ledger.jsonl"
                self.assertFalse(nested.parent.exists())
                st.LEDGER = nested
                og, up = st.ledger(add_og=0.01, run="clean_clone_test")
                self.assertTrue(nested.is_file())
                self.assertAlmostEqual(og, 0.01)
                self.assertEqual(up, 0.0)
        finally:
            st.LEDGER = orig_ledger

    def test_circuit_breaker_trips_on_same_and_fatal_errors_with_log_cap(self) -> None:
        cb = st.CircuitBreaker(max_consecutive=5, max_same=3, max_logs=2, sleep_fn=lambda _: None)
        cb.record_error(RuntimeError("timeout"))
        self.assertFalse(cb.tripped)
        cb.record_error(RuntimeError("timeout"))
        self.assertFalse(cb.tripped)
        cb.record_error(RuntimeError("timeout"))
        self.assertTrue(cb.tripped)
        self.assertIn("same_error_x3", cb.trip_reason)
        self.assertEqual(cb.logged, 2)
        self.assertEqual(cb.suppressed, 1)

        cb_fatal = st.CircuitBreaker(max_consecutive=5, max_same=3, sleep_fn=lambda _: None)
        cb_fatal.record_error(lanes.FatalLaneError("OG_API_KEY not set"), fatal=True)
        self.assertTrue(cb_fatal.tripped)
        self.assertTrue(cb_fatal.trip_reason.startswith("fatal:"))

    def test_lanes_parse_and_gate_log_bounded(self) -> None:
        with self.assertRaises(ValueError):
            lanes._parse("no json here at all")
        g = lanes.Gate(start=6, lo=2, hi=20, grow_after=1)
        for _ in range(300):
            g.throttled()
        self.assertLessEqual(len(g.log), lanes.Gate.MAX_LOG)

    def test_judges_empty_candidates_raises_value_error(self) -> None:
        orig_post = judges._post
        try:
            judges._post = lambda *a, **kw: {"candidates": [{"finishReason": "SAFETY"}]}
            with self.assertRaises(ValueError):
                judges._gemini("k", "m", "text")
        finally:
            judges._post = orig_post

    def test_crosscheck_missing_key_never_falsely_agrees(self) -> None:
        row_a = {"id": "1", "grade": "candidate", "items": [{"doc": "등본"}]}
        row_b = {"id": "1", "grade": "candidate", "items": [{"doc": "초본"}]}
        self.assertIsNone(crosscheck.sig(row_a, "kind"))
        self.assertIsNone(crosscheck.sig(row_b, "kind"))
        # Present key matches normally
        self.assertEqual(crosscheck.sig(row_a, "doc"), ("등본",))


class TestRegistryAndCLISafety(unittest.TestCase):
    def test_schema_registry_prefers_superseding_v2_schemas(self) -> None:
        cg.load_schema_registry(refresh=True)
        expc = cg.get_schema_spec("expc_holding")
        self.assertIsNotNone(expc)
        self.assertEqual(expc["version"], "2.0")
        press = cg.get_schema_spec("press_policy_meta")
        self.assertIsNotNone(press)
        self.assertEqual(press["version"], "2.0")
        dfa = cg.get_schema_spec("deadline-fee-appeal")
        self.assertIsNotNone(dfa)
        self.assertEqual(dfa["version"], "1.1")

    def test_delegation_code_map_matches_schema_enums(self) -> None:
        self.assertEqual(ingest.DELEGATION_TO_CODE["총리령·부령"], "총리령부령")
        self.assertEqual(ingest.DELEGATION_TO_CODE["고시·훈령"], "고시훈령")

    def test_format_fact_cards_text_includes_digests(self) -> None:
        payload = {
            "results": [],
            "context_only": [],
            "digests": [
                {
                    "digest_id": "DG-TEST01",
                    "state_label": "검토인증",
                    "layer": "normative",
                    "title": "이동형 영업 경계사례",
                    "unit_key": "LAW:001592/제37조/제4항",
                    "cite": "영업을 하려는 자는 신고하여야 한다.",
                }
            ],
            "token_budget": {"used_tokens": 100, "max_tokens": 1200, "dropped_by_budget": 0},
            "canonical_status": {"mode": "fallback_base_only"},
            "region_isolation": {"local_isolated": True},
            "include_context": False,
        }
        txt = serve.format_fact_cards_text(payload)
        self.assertIn("DG-TEST01", txt)
        self.assertIn("이동형 영업 경계사례", txt)

    def test_press_search_missing_db_does_not_create_empty_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing_db = Path(td) / "does_not_exist.db"
            proc = subprocess.run(
                [sys.executable, "-m", "governance.press_ingest", "search", "테스트", "--db", str(missing_db)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(missing_db.exists(), "missing DB must not be created as an empty file")
            self.assertNotIn("Traceback", proc.stderr)

    def test_graph_cli_default_and_governance_flag(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "governance.graph", "god-nodes", "--limit", "3"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIn("god_nodes", data)

        with tempfile.TemporaryDirectory() as td:
            out_json = Path(td) / "nested" / "graph.json"
            proc2 = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "governance.graph",
                    "build",
                    "--governance",
                    str(ROOT / "data" / "governance"),
                    "--out-json",
                    str(out_json),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertTrue(out_json.is_file())

    @unittest.skipUnless((ROOT / "data" / "confirmed" / "manifest.json").is_file(), "tag data pack (data/confirmed) is not installed")
    def test_legacy_mcp_handle_rejects_malformed_payloads_cleanly(self) -> None:
        store = legacy_mcp.Store(str(ROOT / "data" / "confirmed"))
        res1 = legacy_mcp.handle(store, [1, 2, 3])
        self.assertIn("error", res1)
        res2 = legacy_mcp.handle(store, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": None})
        self.assertIn("result", res2)
        res3 = legacy_mcp.handle(store, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": "bad"})
        self.assertIn("error", res3)


if __name__ == "__main__":
    unittest.main()
