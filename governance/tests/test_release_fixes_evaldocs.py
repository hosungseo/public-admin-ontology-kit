"""Regression tests for ingest and certification from the command line and the commands shown in the documents."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import serve  # noqa: E402


def quiet(fn, *args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = fn(*args)
    return code, out.getvalue(), err.getvalue()


class IngestAndCertifyTest(unittest.TestCase):
    ROWS = "examples/showcase/my_guideline_rows.jsonl"
    CATEGORY = "subsidy_eligibility_v1"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.build = Path(tmp.name) / "gov"

    def run_cli(self, module, *args):
        return subprocess.run([sys.executable, "-m", module, *args], cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    def ingest(self, results, *extra):
        p = self.run_cli("governance.ingest", "schematag", "--rows", self.ROWS, "--results", str(results),
                         "--category", self.CATEGORY, "--out-dir", str(self.build), "--run-status", *extra)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout), p.stderr

    def files(self):
        return [x for k, n in (("cert", "certifications"), ("ledger", "ledger"), ("tags", "tags"))
                for x in (f"--{k}", str(self.build / f"{n}.jsonl"))]

    def tag_ids(self):
        return [json.loads(line)["tag_id"] for line in (self.build / "tags.jsonl").read_text(encoding="utf-8").splitlines()]

    def promote(self):
        return self.run_cli("governance.certify", "promote", "--build", str(self.build), "--versions", str(self.build / "versions"))

    def test_blocked_promotion_tells_the_next_commands_and_they_work(self):
        summary, err = self.ingest("examples/showcase/my_guideline_tags.jsonl")
        self.assertEqual((summary["audit_status"], summary["harmful_rate"], summary["wrong_rate"], summary["mech_fail"]),
                         ("not_measured", None, None, 0))
        self.assertIn("미측정", err)
        p = self.promote()
        self.assertNotEqual(p.returncode, 0)
        for part in ("다음 할 일", "certify add", "certify status", self.tag_ids()[0]):
            self.assertIn(part, p.stderr)
        # Follow the printed steps exactly as shown.
        for line in p.stderr.splitlines():
            if "python3 -m " in line:
                step = shlex.split(line.split("python3 -m ", 1)[1]) if os.name != "nt" else None
                if step is None:
                    self.skipTest("POSIX quoting")
                done = self.run_cli(*step)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn("주의", done.stderr)
        p = self.promote()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("미측정", p.stderr)

    def test_invented_quote_is_counted_and_certifying_it_warns_at_once(self):
        row = json.loads((ROOT / "examples/showcase/my_guideline_tags.jsonl").read_text(encoding="utf-8").splitlines()[0])
        row["items"][0]["q"] = "군수는 모든 주민에게 매월 백만원을 조건 없이 지급하여야 한다."
        self.build.parent.mkdir(parents=True, exist_ok=True)
        results = self.build.parent / "bad.jsonl"
        results.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        summary, err = self.ingest(results)
        self.assertEqual(summary["mech_fail"], 1)
        self.assertIn("원문 대조 실패 1/3건", err)
        bad, good = self.tag_ids()[:2]
        for tag, warned in ((bad, True), (good, False)):
            p = self.run_cli("governance.certify", "add", *self.files(), "--tag", tag, "--level", "reviewed",
                             "--decision", "certify", "--by", "검토자")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual("인증이 적용되지 않습니다" in p.stderr, warned)
        p = self.promote()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("다음 할 일", p.stderr)

    def test_audited_results_keep_their_rates_and_an_empty_rate_is_refused(self):
        audit = self.build.parent / "audit.json"
        audit.write_text(json.dumps({"harmful_rate": 0.02, "wrong_rate": 0.04}), encoding="utf-8")
        summary, _err = self.ingest("examples/showcase/my_guideline_tags.jsonl", "--audit-summary", str(audit))
        self.assertEqual((summary["audit_status"], summary["harmful_rate"], summary["wrong_rate"]), ("measured", 0.02, 0.04))
        self.run_cli("governance.certify", "add", *self.files(), "--tag", self.tag_ids()[0], "--level", "reviewed",
                     "--decision", "certify", "--by", "검토자")
        self.run_cli("governance.certify", "status", *self.files(), "--out", str(self.build / "view.jsonl"))
        (self.build / "audit_summary.json").write_text(json.dumps({"harmful_rate": None, "wrong_rate": 0.0}), encoding="utf-8")
        p = self.promote()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("비어 있어", p.stderr)

    def test_unmeasured_summary_can_be_fed_back_and_stays_unmeasured(self):
        results = "examples/showcase/my_guideline_tags.jsonl"
        self.ingest(results)
        again = self.build.parent / "again.json"
        again.write_bytes((self.build / "audit_summary.json").read_bytes())
        summary, err = self.ingest(results, "--audit-summary", str(again))
        self.assertEqual((summary["audit_status"], summary["harmful_rate"], summary["wrong_rate"]), ("not_measured", None, None))
        self.assertIn("미측정", err)
        # A run that asked nothing has no wrong rate either.
        again.write_text(json.dumps({"harmful_rate": None, "wrong_rate": None, "asked_items": 0}), encoding="utf-8")
        self.assertIsNone(self.ingest(results, "--audit-summary", str(again))[0]["wrong_rate"])

        again.write_text(json.dumps({"harmful_rate": None, "wrong_rate": 0.04}), encoding="utf-8")
        summary, err = self.ingest(results, "--audit-summary", str(again))
        self.assertEqual((summary["audit_status"], summary["harmful_rate"], summary["wrong_rate"]), ("partial", None, 0.04))
        self.assertIn("harmful_rate는 재지 않아", err)
        self.run_cli("governance.certify", "add", *self.files(), "--tag", self.tag_ids()[0], "--level", "reviewed",
                     "--decision", "certify", "--by", "검토자")
        self.run_cli("governance.certify", "status", *self.files(), "--out", str(self.build / "view.jsonl"))
        p = self.promote()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("일부는 미측정", p.stderr)

        # Canonical batches keep the null too, and cannot claim a passed audit gate with it.
        out, summ = self.build.parent / "canon", str(self.build / "audit_summary.json")
        args = ("governance.canonical", "tags", "--batch", "b", "--out-root", str(out), "--src", str(self.build),
                "--audit-summary", summ, "--public-manifest", str(out / "public.json"))
        p = self.run_cli(*args, "--gate-id", "g1")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("미측정", p.stderr)
        p = self.run_cli(*args)
        self.assertEqual(p.returncode, 0, p.stderr)
        entry = json.loads((out / "b" / "MANIFEST.json").read_text(encoding="utf-8"))
        self.assertIsNone(entry["audit_summary"]["harmful_rate"])

    def test_wrong_rate_over_the_limit_still_blocks_a_partial_audit(self):
        results = "examples/showcase/my_guideline_tags.jsonl"
        audit = self.build.parent / "audit.json"
        audit.parent.mkdir(parents=True, exist_ok=True)
        audit.write_text(json.dumps({"harmful_rate": None, "wrong_rate": 0.5}), encoding="utf-8")
        self.ingest(results, "--audit-summary", str(audit))
        self.run_cli("governance.certify", "add", *self.files(), "--tag", self.tag_ids()[0], "--level", "reviewed",
                     "--decision", "certify", "--by", "검토자")
        self.run_cli("governance.certify", "status", *self.files(), "--out", str(self.build / "view.jsonl"))
        p = self.promote()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("오답 비율", p.stderr)


def _doc(name):
    with open(ROOT / name, encoding="utf-8") as f:
        return f.read()


def _commands(text):
    """Python commands of the sh blocks, as argument lists without the interpreter."""
    out = []
    for block in re.findall(r"```sh\n(.*?)```", text, re.S):
        for line in block.splitlines():
            if line.startswith("python3 "):
                out.append(shlex.split(line, comments=True)[1:])
    return out


def _run(args, cwd=ROOT):
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    env.pop("ONTOLOGY_SCHEMA_DIR", None)
    return subprocess.run([sys.executable] + args, cwd=cwd, env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=300)


def _has_sample_ledger() -> bool:
    """The documents describe the public bundle, whose default ledger is the restaurant example."""
    p = ROOT / "data" / "governance" / "ledger.jsonl"
    return p.is_file() and '"LAW:001805/제39조/제3항"' in p.read_text(encoding="utf-8")


needs_sample_ledger = unittest.skipUnless(_has_sample_ledger(), "the default ledger is not the public sample")


class DocumentedCommandTest(unittest.TestCase):
    """Commands shown to a first-time user must work on a clone without runs/."""

    def test_no_flag_is_hidden_behind_a_comment_sign(self):
        for name in ("README.md", "docs/QUICKSTART_NON_DEV.md", "docs/TAG_PACK.md", "docs/TAGGING_GUIDE.md", "docs/CUSTOM_SCHEMA_GUIDE.md"):
            for line in _doc(name).splitlines():
                self.assertNotRegex(line, r"python3? \S+\.py\s+#\s+--", name)

    def test_region_examples_ship_with_their_data(self):
        """An example that names a region must find that region with files in the repository."""
        seen = 0
        for name in ("docs/TAG_PACK.md", "docs/TAGGING_GUIDE.md"):
            for args in _commands(_doc(name)):
                if args[:2] != ["-m", "governance.serve"] or "--region" not in args:
                    continue
                with self.subTest(name=name, args=args):
                    self.assertIn("--canonical-root", args)
                    done = _run(args)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn("[지역:", done.stdout)
                    seen += 1
        self.assertGreaterEqual(seen, 3)

    def test_interp_examples_return_an_interpretation(self):
        seen = 0
        for args in _commands(_doc("docs/TAG_PACK.md")):
            if "interp" not in args:
                continue
            done = _run(args)
            self.assertTrue(json.loads(done.stdout)["results"], args)
            seen += 1
        self.assertTrue(seen)

    @needs_sample_ledger
    def test_first_search_shows_the_card_the_document_promises(self):
        for name in ("docs/TAGGING_GUIDE.md", "docs/TAG_PACK.md"):
            first = next(a for a in _commands(_doc(name)) if "search" in a)
            self.assertIn("식품위생법 제39조", _run(first).stdout.split("[e2]")[0], name)

    def test_reply_examples_find_the_made_up_reply(self):
        for name in ("README.md", "docs/QUICKSTART_NON_DEV.md"):
            args = next(a for a in _commands(_doc(name)) if "replies" in a)
            self.assertIn("예시-1", _run(args).stdout, name)

    @needs_sample_ledger
    def test_digest_example_can_be_submitted_and_promoted(self):
        steps = [a for a in _commands(_doc("docs/TAGGING_GUIDE.md")) if "--store" in a]
        self.assertEqual([a[2] for a in steps], ["submit", "promote"])
        with tempfile.TemporaryDirectory() as tmp:
            digest_id = None
            for args in steps:
                args[args.index("--store") + 1] = os.path.join(tmp, "digests.jsonl")
                if digest_id:
                    args[args.index("--id") + 1] = digest_id
                done = _run(args)
                self.assertEqual(done.returncode, 0, done.stderr or done.stdout)
                digest_id = json.loads(done.stdout)["digest_id"]
        self.assertEqual(json.loads(done.stdout)["state"], "reviewed")

    def test_custom_schema_guide_runs_from_init_to_search(self):
        text = _doc("docs/CUSTOM_SCHEMA_GUIDE.md")
        text = text[:text.index("## 4. ")]
        done = {}
        with tempfile.TemporaryDirectory() as tmp:
            for args in _commands(text):
                step = next((s for s in ("init", "ingest", "add", "status", "promote", "search")
                             if s in args or "governance." + s in args), None)
                if step:
                    done[step] = _run(args, cwd=tmp)
                    self.assertEqual(done[step].returncode, 0, (args, done[step].stderr))
        self.assertEqual(set(done), {"init", "ingest", "add", "status", "promote", "search"})
        self.assertIn("시범 정책 지원 조례", done["search"].stdout)


if __name__ == "__main__":
    unittest.main()
