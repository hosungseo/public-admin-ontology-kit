"""원문 검색(governance.source_search)과 이를 쓰는 MCP 도구의 시험. 네트워크를 쓰지 않는다."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from governance import DISCLAIMER, certify, serve
from governance import citation_guard as cg
from governance import source_search as ss

ROOT = Path(__file__).resolve().parents[2]

LAW_XML = """<?xml version="1.0" encoding="UTF-8"?><법령><기본정보><법령ID>000001</법령ID><법령명_한글>가상법</법령명_한글>
<시행일자>20260101</시행일자><소관부처>가상부</소관부처></기본정보><조문>
<조문단위><조문번호>1</조문번호><조문여부>전문</조문여부><조문내용>제1장 총칙</조문내용></조문단위>
<조문단위><조문번호>3</조문번호><조문가지번호>2</조문가지번호><조문여부>조문</조문여부><조문제목>등록</조문제목><조문시행일자>20260301</조문시행일자>
<조문내용>제3조의2(등록)</조문내용><항><항번호>①</항번호><항내용>① 다음 각 호의 자는 등록한다.</항내용><호><호번호>1.</호번호><호내용>1. 판매업자</호내용>
<목><목번호>가.</목번호><목내용>가. 도매</목내용></목></호></항></조문단위></조문></법령>""".encode()
ORDIN_XML = """<LawService><자치법규기본정보><자치법규ID>77</자치법규ID><자치법규명>가상시 주차 조례</자치법규명><시행일자>20250102</시행일자>
<자치법규종류>C0001</자치법규종류><지자체기관명>가상도 가상시</지자체기관명></자치법규기본정보><조문>
<조 조문번호="000100"><조문번호>000100</조문번호><조문여부>N</조문여부><조내용>제1장 총칙</조내용></조>
<조 조문번호="000200"><조문번호>000200</조문번호><조문여부>Y</조문여부><조제목>요금</조제목><조내용>제2조(요금) 주차 요금은 1천원으로 한다.</조내용></조></조문></LawService>""".encode()
RULE_XML = """<AdmRulService><행정규칙기본정보><행정규칙일련번호>9001</행정규칙일련번호><행정규칙명>가상 훈령</행정규칙명><소관부처명>가상부</소관부처명>
<시행일자>20260202</시행일자></행정규칙기본정보><조문내용>제1조(목적) 이 훈령은 목적을 정한다.</조문내용><조문내용>제2조(보고) 매월 보고한다.</조문내용></AdmRulService>""".encode()


def _rows(n: int = 3):
    for i in range(1, n + 1):
        yield {"key": f"LAW:{i}", "kind": "법령" if i % 2 else "조례", "name": f"가상{i}호법", "org": "가상부" if i % 2 else "가상시",
               "eff": "20260101", "art": "제1조", "title": "신고", "body": f"제1조(신고) 영업자는 {i}일 이내에 신고하여야 한다."}


class SplitTest(unittest.TestCase):
    def arts(self, text: str) -> list[str]:
        return [a["art"] for a in ss.split_document(text)]

    def test_articles_addenda_and_annex(self) -> None:
        a = ss.split_document("제1장 총칙\n제1조(목적) 가\n제2조의2(정의) 나\n부 칙 <2026. 1. 1.>\n제1조(시행일) 다\n제2조(경과조치) 라\n[별표 1] 금액\n1만원\n")
        self.assertEqual([x["art"] for x in a], ["제1조", "제2조의2", "부칙 <2026. 1. 1.> 제1조", "부칙 <2026. 1. 1.> 제2조", "별표 1"])
        self.assertEqual(a[1]["title"], "정의")
        self.assertEqual(a[-1]["title"], "금액")

    def test_wrapped_reference_is_not_a_heading(self) -> None:
        self.assertEqual(self.arts("제1조(목적) 이 규정은\n제5조에 따른 것과\n제6조(정의)에 따른 것을 정한다.\n제2조(정의) 뜻은 다음과 같다.\n제1조 및 제3조를 준용한다."), ["제1조", "제2조"])

    def test_no_text_is_lost(self) -> None:
        text = "머리말이 서른 글자를 넘게 길게 적힌 문서이므로 따로 남겨 두어야 하는 글이다.\n제1조(목적) 가나다\n라마바\n별지 제1호 서식\n성명\n부칙\n이 규정은 공포한 날부터 시행한다."
        joined = "".join(a["body"] for a in ss.split_document(text))
        for line in text.split("\n"):
            self.assertIn(line, joined)

    def test_document_without_articles_is_kept_in_pieces(self) -> None:
        text = "\n\n".join(f"{i}. " + "가나다라 " * 100 for i in range(12))
        a = ss.split_document(text)
        self.assertGreater(len(a), 2)
        self.assertEqual("".join("".join(x["body"].split()) for x in a), "".join(text.split()))


class LawXmlTest(unittest.TestCase):
    def test_three_sources(self) -> None:
        law, = ss.rows_from_law_xml(LAW_XML)
        self.assertEqual((law["key"], law["art"], law["title"], law["eff"]), ("LAW:000001", "제3조의2", "등록", "20260301"))
        self.assertIn("가. 도매", law["body"])
        ordin, = ss.rows_from_law_xml(ORDIN_XML)
        self.assertEqual((ordin["kind"], ordin["art"], ordin["org"]), ("조례", "제2조", "가상도 가상시"))
        self.assertEqual([r["art"] for r in ss.rows_from_law_xml(RULE_XML)], ["제1조", "제2조"])

    def test_error_response_and_entities_are_refused(self) -> None:
        with self.assertRaisesRegex(ss.SourceError, "검증에 실패"):
            ss.rows_from_law_xml("<Response><result>사용자 정보 검증에 실패</result><msg>등록</msg></Response>".encode())
        with self.assertRaises(ss.SourceError):
            ss.rows_from_law_xml(b'<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>')

    def test_fetch_resumes_stops_after_three_failures_and_hides_the_key(self) -> None:
        calls: list[str] = []

        def get(path: str, key: str, **p: object) -> bytes:
            calls.append(path)
            if path == "lawSearch.do":
                n = 100 if p["page"] == 1 else 20
                start = (int(str(p["page"])) - 1) * 100
                return ("<LawSearch><totalCnt>120</totalCnt>" + "".join(f"<law><법령일련번호>{start + i}</법령일련번호></law>" for i in range(n)) + "</LawSearch>").encode()
            if fail:
                return "<Response><result>오류</result></Response>".encode()
            return LAW_XML

        with tempfile.TemporaryDirectory() as td:
            out, logs = Path(td), []
            fail = False
            st = ss.fetch("law", out, "SECRET", delay=0, get=get, log=logs.append)
            self.assertEqual((st["listed"], st["saved"], st["failed"]), (120, 120, 0))
            self.assertEqual(ss.fetch("law", out, "SECRET", delay=0, get=get, log=logs.append)["already"], 120)
            for p in list(out.glob("*.xml"))[:5]:
                p.unlink()
            fail = True
            with self.assertRaisesRegex(ss.SourceError, "세 번"):
                ss.fetch("law", out, "SECRET", delay=0, get=get, log=logs.append)
            self.assertNotIn("SECRET", "".join(logs))
        with mock.patch("urllib.request.urlopen", side_effect=OSError("http://x?OC=SECRET")):
            with self.assertRaises(ss.SourceError) as cm:
                ss._get("lawSearch.do", "SECRET")
        self.assertNotIn("SECRET", str(cm.exception))


class IndexTest(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.db = Path(self.td.name) / "가상 색인" / "index.db"
        ss.build_index(_rows(9), self.db)
        self.idx = ss.SourceIndex(self.db)

    def tearDown(self) -> None:
        self.idx.close()
        self.td.cleanup()

    def test_find_filters_and_particles(self) -> None:
        self.assertEqual(self.idx.find("영업자가 신고를", n=50)["hits"].__len__(), 9)
        self.assertEqual({h["kind"] for h in self.idx.find("신고", kind="조례")["hits"]}, {"조례"})
        self.assertEqual({h["org"] for h in self.idx.find("신고", org="가상시")["hits"]}, {"가상시"})
        self.assertEqual([h["name"] for h in self.idx.find("신고", name="^가상3호")["hits"]], ["가상3호법"])

    def test_query_syntax_is_not_interpreted(self) -> None:
        for q in ('신고" OR kind:"x', "NEAR(신고)", "신고*", "{name}: 신고"):
            self.assertTrue(self.idx.find(q)["hits"])
        with self.assertRaises(ss.SourceError):
            self.idx.find("!!!")

    def test_grep_counts_everything_and_pages(self) -> None:
        out = self.idx.grep(["신고", r"[1-5]일"], n=2, offset=2)
        self.assertEqual((out["total"], len(out["hits"]), out["complete"], out["searched"]), (5, 2, True, 9))
        self.assertIn("offset=4", ss.format_text(out))
        self.assertEqual(self.idx.grep("신고", kind="조례")["searched"], 4)

    def test_grep_time_limit_is_reported(self) -> None:
        big = ss.SourceIndex(rows=_rows(3000))
        with mock.patch.object(ss.time, "time", side_effect=[0.0] + [1e9] * 50):
            out = big.grep("신고")
        big.close()
        self.assertFalse(out["complete"])
        self.assertIn("일부만 훑었습니다", ss.format_text(out))

    def test_bad_patterns(self) -> None:
        for p in ("(", "(a+)+", "(?:가*)*", "x" * 400):
            with self.assertRaises(ss.SourceError):
                self.idx.grep(p)
        self.assertEqual(self.idx.grep(r"(신고|보고)하여야")["total"], 9)

    def test_read_shows_what_is_left(self) -> None:
        out = self.idx.read([1, 99], chars=200)
        self.assertEqual(out["missing"], [99])
        long = ss.SourceIndex(rows=[{"key": "k", "kind": "내규", "name": "긴 규정", "org": "", "art": "", "title": "", "body": "가" * 500}])
        r = long.read([1], chars=200)["articles"][0]
        long.close()
        self.assertTrue(r["more"])
        self.assertEqual(len(ss.evidence_from_article(r)["text"]), 200)

    def test_sharded_parallel_index_gives_the_same_answers(self) -> None:
        db = Path(self.td.name) / "sharded.db"
        with mock.patch.object(ss, "SHARD_FROM", 5), mock.patch.object(ss, "POOL_FROM", 5):
            ss.build_index(_rows(40), db, procs=2)
            idx = ss.SourceIndex(db)
            self.assertEqual(idx.shards, ss.SHARDS)
            self.assertEqual(len(idx.find("신고", n=100)["hits"]), 40)
            out = idx.grep("신고", n=100)
            idx.close()
        self.assertEqual((out["total"], out["complete"], [h["id"] for h in out["hits"]]), (40, True, list(range(1, 41))))

    def test_failed_build_keeps_the_old_index(self) -> None:
        with self.assertRaises(ss.SourceError):
            ss.build_index([], self.db)
        self.assertEqual(ss.SourceIndex(self.db).articles, 9)
        self.assertEqual([p.name for p in self.db.parent.iterdir()], ["index.db"])

    def test_not_an_index(self) -> None:
        p = Path(self.td.name) / "x.db"
        p.write_text("x" * 5000)
        with self.assertRaises(ss.SourceError):
            ss.SourceIndex(p)


class CliTest(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "governance.source_search", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", env={k: v for k, v in os.environ.items() if k != ss.ENV_DB})

    def test_own_rules_end_to_end_and_unreadable_files_are_named(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "내규"
            d.mkdir()
            (d / "출장규정.txt").write_bytes("제1조(정산) 5일 안에 정산한다.".encode("cp949"))
            (d / "지침.hwp").write_bytes(b"x")
            db = str(Path(td) / "i.db")
            p = self.run_cli("build", "--folder", str(d), "--org", "우리기관", "--out", db)
            self.assertIn("지침.hwp", p.stdout)
            q = self.run_cli("grep", "정산", "--db", db)
            self.assertIn("맞은 조문 1개", q.stdout)
            self.assertIn("우리기관", q.stdout)

    def test_decomposed_hangul_is_found(self) -> None:
        nfd = lambda t: unicodedata.normalize("NFD", t)  # noqa: E731
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / nfd("출장규정.txt")).write_text(nfd("제1조(정산) 정산한다."), encoding="utf-8")
            idx = ss.SourceIndex(rows=ss.rows_from_folder(Path(td)))
            self.assertEqual(idx.find(nfd("출장"))["hits"][0]["name"], "출장규정")
            self.assertEqual(idx.grep(nfd("정산"), name=nfd("출장"))["total"], 1)
            idx.close()

    def test_errors_are_plain(self) -> None:
        for args in (("grep", "("), ("find", "가", "--db", "없는파일.db"), ("build", "--folder", "없는폴더", "--out", "runs/x.db")):
            p = self.run_cli(*args)
            self.assertEqual(p.returncode, 1)
            self.assertIn("오류:", p.stderr)
            self.assertNotIn("Traceback", p.stderr)


    def test_documented_commands_show_what_they_promise(self) -> None:
        for doc, cmds in (
            ("README.md", {"stats": '"articles": 310', "find": "여비지급규정 | 제5조 ", "grep": "맞은 조문 3개", "read": "14일 이내"}),
            ("docs/QUICKSTART_NON_DEV.md", {"find": "여비지급규정 | 제5조 ", "grep": "맞은 조문 3개", "read": "14일 이내"}),
        ):
            text = (ROOT / doc).read_text(encoding="utf-8")
            for cmd, want in cmds.items():
                line = re.search(rf"^python3 -m governance\.source_search ({cmd}\b.*)$", text, re.M)
                assert line
                out = self.run_cli(*shlex.split(line[1])).stdout
                self.assertIn(want, out.split("\n")[0] if cmd == "find" else out, (doc, cmd))

    def test_showcase_tells_right_from_wrong(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "i.db")
            self.assertIn("규정 2개, 조문 16개", self.run_cli("build", "--folder", "examples/source_sample/예시기관", "--org", "예시기관", "--out", db).stdout)
            self.assertIn("제5조의2", self.run_cli("find", "출장비 부정하게 받으면", "--db", db).stdout)
        self.assertIn("| 제11조 정보공개 여부의 결정 |", self.run_cli("find", "정보공개 청구하면 며칠 안에 결정하나").stdout)
        p = subprocess.run([sys.executable, "examples/showcase/check_answer.py"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual([x[:2] for x in p.stdout.splitlines()[-2:]], ["통과", "문제"], p.stderr)


class McpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # A made-up article with a made-up agency reply recorded through certify.
        tmp = Path(tempfile.mkdtemp())
        cg.atomic_write_jsonl(tmp / "ledger.jsonl", cg.build_ledger([
            {"kind": "law_article", "doc_id": "999001", "law_name": "가상신고법", "article_no": "4", "body": "제4조 영업자는 신고하여야 한다."}]))
        cg.atomic_write_jsonl(tmp / "tags.jsonl", [{"tag_id": "t1", "category": "apply_duty", "unit_key": "LAW:999001/제4조/본문",
                                                   "fields": {"kind": "신고(의무)"}, "cite": "영업자는 신고하여야 한다.", "value": "ok", "cite_check": "sufficient"}])
        certify.add_certification(tmp / "cert.jsonl", tmp / "ledger.jsonl", tmp / "tags.jsonl", tag_id="t1", category="apply_duty", decision="certify",
                                  level="tier_g", by="가상부", ref="가상-1", agency_answer="휴업 중인 영업자도 신고하여야 합니다.", answered_at="2026-01-02")
        certify.compute_status(tmp / "cert.jsonl", tmp / "ledger.jsonl", tmp / "tags.jsonl", out_path=tmp / "view.jsonl")
        cls.idx = serve.FTSIndex(view_path=tmp / "view.jsonl", ledger_path=tmp / "ledger.jsonl")
        cls.reply = cls.idx._certified_replies()[0]
        key, art = cls.reply["unit_key"].split("/")[:2]
        cls.db = Path(tempfile.mkdtemp()) / "i.db"
        ss.build_index([{"key": key, "kind": "법령", "name": "회신 있는 법", "org": "", "eff": "", "art": art, "title": "신고", "body": f"{art}(신고) 신고하여야 한다."}, *_rows(3)], cls.db)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.idx.close()

    def call(self, app: serve.MCPApp, name: str, **args: object) -> str:
        res = app.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        return res["result"]["content"][0]["text"]

    def test_source_tools_come_first_and_guide_says_search_repeatedly(self) -> None:
        self.assertEqual([t["name"] for t in serve.TOOLS[:5]], ["find_articles", "grep_articles", "read_articles", "search_replies", "check_citations"])
        init = serve.MCPApp(self.idx).handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertTrue(init["result"]["instructions"].startswith(DISCLAIMER))
        self.assertIn("여러 번", init["result"]["instructions"])

    def test_read_issues_citable_evidence_and_attaches_replies(self) -> None:
        app = serve.MCPApp(self.idx, source_db=self.db)
        text = self.call(app, "read_articles", ids=[1, 2])
        self.assertIn(self.reply["source"], text)
        app = serve.MCPApp(self.idx, source_db=self.db)
        self.call(app, "read_articles", ids=[2])
        ok = json.loads(self.call(app, "check_citations", answer="영업자는 1일 이내에 신고하여야 한다 [e1]."))
        bad = json.loads(self.call(app, "check_citations", answer="영업자는 7일 이내에 신고하여야 한다 [e1]."))
        self.assertEqual((ok["ok"], bad["ok"]), (True, False), (ok, bad))

    def test_search_alone_gives_nothing_to_cite(self) -> None:
        app = serve.MCPApp(self.idx, source_db=self.db)
        self.assertNotIn("[e1]", self.call(app, "find_articles", query="신고"))
        self.assertFalse(json.loads(self.call(app, "check_citations", answer="영업자는 1일 이내에 신고하여야 한다 [e1]."))["ok"])

    def test_replies_are_agency_answers_only(self) -> None:
        hits = self.idx.search_agency_replies(self.reply["target"] + " " + self.reply["agency_cite"][:80])
        self.assertIn(self.reply["tag_id"], [h["tag_id"] for h in hits])
        self.assertTrue(all(h["state"] == "certified_g" for h in hits))
        self.assertEqual(self.idx.search_agency_replies("우주 정거장 임대차 보증금 반환"), [])

    def test_bad_arguments(self) -> None:
        app = serve.MCPApp(self.idx, source_db=self.db)
        for name, args in (("find_articles", {}), ("find_articles", {"query": 1}), ("grep_articles", {"patterns": "신고"}), ("grep_articles", {"patterns": ["("]}),
                           ("read_articles", {"ids": ["1"]}), ("read_articles", {"ids": []}), ("find_articles", {"query": "신고", "n": 0})):
            self.assertIn("BAD_INPUT", self.call(app, name, **args))


if __name__ == "__main__":
    unittest.main()
