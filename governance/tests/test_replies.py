"""Agency replies that the using agency puts in itself: file formats, search, attachment to articles, citation check."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from governance import replies, serve, source_search

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "examples" / "replies_sample"


class RepliesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def app(self, path: Path) -> serve.MCPApp:
        ledger = self.dir / "ledger.empty"
        ledger.write_text("", encoding="utf-8")  # an empty reply ledger must work, as in the public bundle
        app = serve.MCPApp(serve.FTSIndex(view_path=ledger, ledger_path=ledger, replies=replies.ReplyStore(path)))
        app.use_source(source_search.SourceIndex(rows=source_search.sample_rows(ROOT / "examples" / "source_sample")))
        return app

    def test_sample_is_found_attached_and_citable(self):
        app = self.app(SAMPLE)
        out = app.call_tool("search_replies", {"query": "숙박비 영수증을 잃어버렸을 때 정산"})
        self.assertEqual(out["results"][0]["tag_id"], "예시-1")
        hit = next(h for h in app.call_tool("find_articles", {"query": "출장 결과의 정산", "name": "여비지급규정"})["hits"] if h["art"] == "제5조")
        read = app.call_tool("read_articles", {"ids": [hit["id"]]})
        reply = read["articles"][0]["agency_replies"][0]
        self.assertEqual(reply["tag_id"], "예시-1")
        ok = app.call_tool("check_citations", {"answer": f"숙박 사실과 금액을 알 수 있는 다른 증거서류를 내면 정산할 수 있다 [{reply['ref']}]."})
        self.assertTrue(ok["ok"], ok)

    def test_no_replies_says_how_to_add_them(self):
        (self.dir / "empty").mkdir()
        out = self.app(self.dir / "empty").call_tool("search_replies", {"query": "숙박비 정산"})
        self.assertEqual(out["results"], [])
        self.assertIn("data/replies/", out["note"])

    def test_reads_cp949_csv_and_jsonl_and_reloads(self):
        (self.dir / "a.csv").write_bytes("번호,기관,답변,규정,조문\n가-1,가상과,사유서를 낸다,「여비 지급규정」,5조 제1항\n".encode("cp949"))
        store = replies.ReplyStore(self.dir)
        self.assertEqual([r["tag_id"] for r in store.for_article("여비지급규정", "제5조")], ["가-1"])
        self.assertEqual(store.for_article("여비지급규정", "제5조의2"), [])
        (self.dir / "b.jsonl").write_text('{"번호": "가-2", "기관": "가상과", "답변": "된다"}\n', encoding="utf-8")
        self.assertEqual(len(store.rows()), 2)

    def test_bad_rows_name_the_line(self):
        for text, word in (("번호,기관,답변\n1,,된다\n", "기관"), ("번호,기관,답변\n1,가,된다\n1,가,된다\n", "겹칩니다")):
            (self.dir / "a.csv").write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(source_search.SourceError, word):
                replies.load(self.dir)
            self.assertIn("error", self.app(self.dir).call_tool("search_replies", {"query": "된다 안된다"}))

    def test_unquoted_comma_and_wrong_header_are_refused(self):
        head = "번호,기관,답변,답한날,규정\n"
        for text, word in ((head + "1,가,된다, 다만 예외가 있다,2026-01-01,여비규정\n", "큰따옴표"),
                           (head + "1,가,된다, 다만 예외가 있다\n", "큰따옴표"),
                           ("번호,기관명,답변\n1,가,된다\n", "기관 열이 없습니다"), ("번호;기관;답변\n1;가;된다\n", "쉼표로 나눕니다")):
            (self.dir / "a.csv").write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(source_search.SourceError, word):
                replies.load(self.dir)
        (self.dir / "a.csv").write_text(" 번호 , 기관 , 답변 \n1,가,\"된다, 다만 예외가 있다\"\n", encoding="utf-8")
        self.assertEqual(replies.load(self.dir)[0]["답변"], "된다, 다만 예외가 있다")

    def test_mcp_text_carries_the_note(self):
        (self.dir / "empty").mkdir()
        for path, query, word in ((self.dir / "empty", "숙박비 정산", "data/replies/"), (SAMPLE, "우주선 착륙 허가", "맞는 공식 답변이 없습니다")):
            res = self.app(path).handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_replies", "arguments": {"query": query}}})
            self.assertIn(word, res["result"]["content"][0]["text"])

    def test_broken_answer_file_does_not_block_reading(self):
        (self.dir / "a.csv").write_text("번호,기관,답변\n1,가,된다\n1,가,된다\n", encoding="utf-8")
        app = self.app(self.dir)
        hit = app.call_tool("find_articles", {"query": "출장 결과의 정산"})["hits"][0]
        res = app.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_articles", "arguments": {"ids": [hit["id"]]}}})
        text = res["result"]["content"][0]["text"]
        self.assertIn("겹칩니다", text)
        self.assertIn("[e1]", text)

    def test_check_names_files_it_does_not_read(self):
        (self.dir / "답변.xlsx").write_bytes(b"x")
        self.assertIn("답변.xlsx", replies.check(self.dir))

    def test_check_warns_about_contacts_and_unknown_articles(self):
        (self.dir / "a.csv").write_text("번호,기관,답변,규정,조문\n1,가,02-123-4567로 문의,없는규정,제1조\n", encoding="utf-8")
        text = replies.check(self.dir)
        self.assertIn("전화번호", text)
        self.assertIn("없는규정", text)

    def test_command_line(self):
        done = subprocess.run([sys.executable, "-m", "governance.serve", "replies", "숙박비 영수증 정산", "--replies", str(SAMPLE)],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("예시-1", done.stdout)


if __name__ == "__main__":
    unittest.main()
