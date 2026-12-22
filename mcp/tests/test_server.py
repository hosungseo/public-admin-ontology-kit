"""Unit tests for the public ontology MCP server, one class per tool, run over real stdio."""
import json, os, subprocess, sys, unittest

SRV = os.path.join(os.path.dirname(__file__), "..", "server.py")
DISC = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"
BANNED_TAG = "AI " + "\ud310\uc815"  # the retired verdict tag must never appear in output


class Client:
    def __init__(self):
        self.p = subprocess.Popen([sys.executable, SRV], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        self.n = 0
        self.rpc("initialize", {"protocolVersion": "2025-03-26"})

    def rpc(self, m, params=None):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": m, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def call(self, name, args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        return json.loads(r["content"][0]["text"])

    def close(self):
        self.p.stdin.close(); self.p.wait(5)


C = None
def setUpModule():
    global C
    if not os.path.isfile(os.path.join(os.path.dirname(SRV), "..", "data", "confirmed", "manifest.json")):
        raise unittest.SkipTest("tag data pack (data/confirmed) is not installed")
    C = Client()
def tearDownModule():
    C.close()


class Common(unittest.TestCase):
    def check_env(self, out):
        self.assertEqual(out["disclaimer"], DISC)
        self.assertNotIn(BANNED_TAG, json.dumps(out, ensure_ascii=False))
        self.assertEqual(out["as_of"], "2026-12-10")
        for it in out["items"]:
            for k in ("grade", "q", "src"):
                self.assertIn(k, it)
            self.assertIn(it["grade"], ("확정", "후보", "추정"))
            self.assertTrue(it["q"])
            self.assertEqual(it.get("layer", "common"), "common")


class TestList(Common):
    def test_tools(self):
        names = {t["name"] for t in C.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(names, {"search", "node", "as_of", "cite"})


class TestSearch(Common):
    def test_hit(self):
        out = C.call("search", {"query": "등기사항증명서", "limit": 5})
        self.check_env(out)
        self.assertTrue(out["items"]); self.assertLessEqual(len(out["items"]), 5)
        self.assertIn("등기사항증명서", out["items"][0]["label"])
        self.assertIn("score", out["items"][0]); self.assertEqual(out["items"][0]["layer"], "common")

    def test_grade_min_and_kind(self):
        out = C.call("search", {"query": "소득", "kind": "조건", "grade_min": "확정", "limit": 50})
        self.check_env(out)
        self.assertTrue(all(i["kind"] == "조건" and i["grade"] == "확정" for i in out["items"]))

    def test_zero_note(self):
        out = C.call("search", {"query": "쀍쀍쀍"})
        self.assertEqual(out["items"], []); self.assertTrue(any("수록 범위" in n for n in out["notes"]))

    def test_bad_input(self):
        self.assertEqual(C.call("search", {})["error"]["code"], "BAD_INPUT")
        self.assertEqual(C.call("search", {"query": "x", "grade_min": "추정"})["error"]["code"], "BAD_INPUT")

    def test_limit_cap(self):
        self.assertLessEqual(len(C.call("search", {"query": "서류", "limit": 500})["items"]), 50)


class TestNode(Common):
    def test_subject_links(self):
        out = C.call("node", {"id": "LAW:005770:제63조@20261012"})
        self.check_env(out)
        links = out["items"][0]["links"]
        self.assertTrue(links and all(l["rel"] == "요구 서류" and l["q"] and l["src"] for l in links))

    def test_item_hops2(self):
        out = C.call("node", {"id": "SD:LAW:005770:제63조@20261012#0", "hops": 2})
        self.check_env(out)
        rels = {l["rel"] for l in out["items"][0]["links"]}
        self.assertIn("근거", rels); self.assertIn("요구 서류", rels)

    def test_hops0_and_errors(self):
        self.assertEqual(C.call("node", {"id": "SD:LAW:005770:제63조@20261012#0", "hops": 0})["items"][0]["links"], [])
        self.assertEqual(C.call("node", {"id": "nope"})["error"]["code"], "NOT_FOUND")
        self.assertEqual(C.call("node", {"id": "x", "hops": 3})["error"]["code"], "BAD_INPUT")


class TestAsOf(Common):
    ID = "SD:LAW:005770:제63조@20261012#0"

    def test_valid(self):
        out = C.call("as_of", {"id": self.ID, "date": "2026-12-01"})
        self.check_env(out)
        self.assertEqual(out["items"][0]["effective_from"], "2026-10-12")
        self.assertIsNone(out["items"][0]["effective_to"])

    def test_before_and_after(self):
        for d in ("2020-01-01", "2027-06-01"):
            out = C.call("as_of", {"id": self.ID, "date": d})
            self.assertEqual(out["items"], []); self.assertTrue(any("스냅샷 밖" in n for n in out["notes"]))

    def test_bad(self):
        self.assertEqual(C.call("as_of", {"id": self.ID, "date": "2020/1/1"})["error"]["code"], "BAD_INPUT")


class TestCite(Common):
    def test_item_fields(self):
        out = C.call("cite", {"id": "SD:LAW:005770:제63조@20261012#0"})
        self.check_env(out)
        self.assertEqual({r["field"] for r in out["items"]}, {"doc", "sharing", "procedure", "target"})
        self.assertTrue(all("proviso" in r for r in out["items"]))

    def test_field_filter_subject(self):
        out = C.call("cite", {"id": "LAW:005770:제63조@20261012", "field": "doc"})
        self.assertTrue(len(out["items"]) >= 2 and all(r["field"] == "doc" for r in out["items"]))

    def test_proviso_verbatim(self):
        snap = os.path.join(os.path.dirname(SRV), "..", "data", "confirmed", "shared_docs.jsonl")
        with open(snap, encoding="utf-8") as f:
            rid = next(d["id"] for d in map(json.loads, f) if "다만," in d["q"] or "다만 " in d["q"])
        r = C.call("cite", {"id": rid})["items"][0]
        self.assertTrue(r["proviso"] and r["proviso"].startswith("다만"))
        self.assertIn(r["proviso"], r["q"])

    @unittest.skipUnless(os.path.isfile(os.path.join(os.path.dirname(SRV), "..", "data", "confirmed", "gov24_income_unit.jsonl")), "Government24 rows are not in this bundle")
    def test_income_unit(self):
        it = C.call("search", {"query": "디딤돌", "kind": "조건"})["items"][0]
        r = C.call("cite", {"id": it["id"]})["items"][0]
        self.assertEqual(r["field"], "cond.income.unit"); self.assertTrue(r["src"]["url"].startswith("https://www.gov.kr"))


if __name__ == "__main__":
    unittest.main()
