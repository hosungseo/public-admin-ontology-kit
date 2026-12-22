#!/usr/bin/env python3
"""한국어 Windows 기본 인코딩(CP949)에서도 명령 입출력이 UTF-8로 나오는지 확인한다(PYTHONIOENCODING으로 흉내)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


def _run(*args: str, stdin: str = "") -> subprocess.CompletedProcess[bytes]:
    env = {**os.environ, "PYTHONIOENCODING": "cp949", "PYTHONUTF8": "0"}
    return subprocess.run([sys.executable, *args], cwd=ROOT, env=env, input=stdin.encode("utf-8"), capture_output=True, timeout=60)


class TestKoreanWindowsIO(unittest.TestCase):
    def test_output_outside_cp949_is_written_as_utf8(self) -> None:
        p = _run("-m", "governance.schema_cli", "list", "--benchmarks")
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        self.assertIn("₩", p.stdout.decode("utf-8"))

    def test_mcp_reads_and_writes_utf8(self) -> None:
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "search_4tier", "arguments": {"query": "영업정지 과태료 감경"}}}
        p = _run("-m", "governance.serve", "mcp", stdin=json.dumps(req, ensure_ascii=False) + "\n")
        out = json.loads(p.stdout.decode("utf-8").splitlines()[0])
        self.assertIn("과태료", json.dumps(out, ensure_ascii=False))

    def test_every_text_file_call_names_its_encoding(self) -> None:
        call = re.compile(r"(?<![\w.])(?<!def )open\(|\.(?:read|write)_text\(")
        missing = []
        for d in ("governance", "tag", "audit", "mcp", "tools"):
            for f in sorted((ROOT / d).rglob("*.py")):
                if "test" in f.name:
                    continue
                src = f.read_text(encoding="utf-8")
                for m in call.finditer(src):
                    depth, i = 1, m.end()
                    while depth and i < len(src):
                        depth += {"(": 1, ")": -1}.get(src[i], 0)
                        i += 1
                    body = src[m.end():i]
                    if "encoding" not in body and not re.search(r"""['"][rwax]?\+?b\+?['"]|['"]a\+b['"]|\bmode\b""", body):
                        missing.append(f"{f.relative_to(ROOT)}:{src.count(chr(10), 0, m.start()) + 1}")
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
