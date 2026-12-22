"""The pre-publication checks catch planted leaks, with and without git, including in history."""
import gzip
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
# Built from pieces so this file does not trip the checks it tests.
NAME = "홍길" + "동 주무관"
RECEIPT = "1AA-" + "2601-" + "0000001"
KEY = "sk-" + "a" * 24
PHONE = "010-" + "1234-" + "5678"
RRN = "900" + "101-" + "1234" + "567"
MAC = "studio-mac" + ".lo" + "cal"


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "bash 필요")
class PublicChecksTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("check_public.sh", "check_private.py"):
            self.put(f"tools/{name}", (ROOT / "tools" / name).read_bytes())
        self.put(".gitignore", "/runs/\n")
        self.put("data/a.jsonl", "{}\n")

    def put(self, rel, body):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=self.root, check=True, capture_output=True)

    def commit(self):
        if not (self.root / ".git").exists():
            self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "x")

    def check(self, *args):
        return subprocess.run(["bash", "tools/check_public.sh", *args], cwd=self.root, capture_output=True, text=True,
                              env={**os.environ, "PYTHON": sys.executable})

    def test_clean_tree_passes(self):
        self.commit()
        p = self.check("--history")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_planted_leaks_fail_with_and_without_git(self):
        cases = (("note.md", KEY), ("note.md", PHONE), ("note.md", NAME), ("data/a.jsonl", RECEIPT),
                 ("docs/runs/a.md", KEY), ("data/b.jsonl.gz", gzip.compress(RECEIPT.encode())),
                 ("examples/b.gz", gzip.compress(NAME.encode())),
                 ("data/a.txt", PHONE), ("data/sub/a.md", RRN), ("docs/a.jsonl.gz", gzip.compress(KEY.encode())),
                 ("docs/b.gz", gzip.compress(PHONE.encode())), ("data/c.jsonl.gz", b"\x1f\x8bbroken"))

        def run(i, rel, body, with_git):
            case = PublicChecksTest()
            case.root = self.root / f"case{i}{with_git}"
            shutil.copytree(self.root / "tools", case.root / "tools")
            case.put(".gitignore", "/runs/\n")
            case.put("data/a.jsonl", "{}\n")
            case.put(rel, body)
            if with_git:
                case.git("init", "-q")
            return case.check().returncode

        # Each case has its own folder, so they can run side by side.
        with ThreadPoolExecutor(4) as pool:
            jobs = [(rel, g, pool.submit(run, i, rel, body, g))
                    for i, (rel, body) in enumerate(cases) for g in (False, True)]
        for rel, g, job in jobs:
            with self.subTest(rel=rel, git=g):
                self.assertNotEqual(job.result(), 0)

    def test_local_hosts_are_leaks_but_a_method_call_is_not(self):
        self.put("a.py", "x = self." + "local(region)\nself." + "local()\n")
        p = self.check()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        host = "." + "local"
        for text in (MAC, f"http://{MAC}:8080/x", f"{MAC}(내 PC)", f"{MAC}에서", f"x = self{host}(a)  # {MAC}",
                     f"myself{host}(1)", f"my-self{host}(1)", f"self{host}:22", f"ping self{host}"):
            with self.subTest(text=text):
                self.put("note.md", text + "\n")
                p = self.check()
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("tree=1 ", p.stdout)

    def test_history_keeps_what_the_tree_no_longer_shows(self):
        self.put("data/b.jsonl.gz", gzip.compress(NAME.encode()))
        self.commit()
        (self.root / "data/b.jsonl.gz").unlink()
        self.commit()
        self.assertEqual(self.check().returncode, 0)
        p = self.check("--history")
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn(NAME, p.stdout + p.stderr)

    def test_history_covers_deleted_gzip_and_messages(self):
        self.commit()
        self.assertEqual(self.check("--history").returncode, 0)
        for i, (rel, secret) in enumerate((("docs/old.gz", KEY), ("data/old.jsonl.gz", RRN), (None, KEY), (None, PHONE))):
            with self.subTest(rel=rel, case=i):
                case = PublicChecksTest()
                case.root = self.root.parent / f"{self.root.name}-{i}"
                self.addCleanup(shutil.rmtree, case.root, True)
                shutil.copytree(self.root, case.root)
                if rel:
                    case.put(rel, gzip.compress(secret.encode()))
                    case.commit()
                    (case.root / rel).unlink()
                    case.commit()
                else:
                    case.git("commit", "--allow-empty", "-qm", f"fix: x\n\nnote {secret}")
                self.assertEqual(case.check().returncode, 0)
                p = case.check("--history")
                self.assertNotEqual(p.returncode, 0)
                self.assertNotIn(secret, p.stdout + p.stderr)

    def test_co_author_trailers_are_not_contacts(self):
        self.commit()
        self.git("commit", "--allow-empty", "-qm", "fix: x\n\nCo-Authored-By: Bot <noreply" + "@example.invalid>")
        self.assertEqual(self.check("--history").returncode, 0)

    def test_particles_before_a_rank_are_not_names(self):
        self.put("note.md", "서류를 주무관에게 낸다. 이내에 사무관이 조합의 감독관과 국장과 과장에게 알린다.\n")
        self.assertEqual(self.check().returncode, 0)


if __name__ == "__main__":
    unittest.main()
