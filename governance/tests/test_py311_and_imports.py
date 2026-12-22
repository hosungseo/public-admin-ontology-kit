"""Every shipped module compiles on the oldest supported Python and imports without help from another test."""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class CompileAndImportTest(unittest.TestCase):
    def test_every_source_file_compiles(self):
        # On 3.11 this catches f-string syntax that only newer versions accept.
        bad = []
        for top in ("audit", "governance", "mcp", "public_admin_ontology_kit", "tag", "tools"):
            for folder, _, names in os.walk(os.path.join(ROOT, top)):
                for name in names:
                    if name.endswith(".py"):
                        path = os.path.join(folder, name)
                        with open(path, encoding="utf-8") as fh:
                            try:
                                compile(fh.read(), path, "exec")
                            except SyntaxError as exc:
                                bad.append(f"{path}: {exc}")
        self.assertEqual(bad, [])

    def test_audit_module_imports_in_a_fresh_process(self):
        p = subprocess.run([sys.executable, "-c", "from audit import yesno; print(yesno.judges.__name__)"],
                           cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
