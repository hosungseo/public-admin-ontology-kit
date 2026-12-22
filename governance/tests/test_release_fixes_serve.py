#!/usr/bin/env python3
"""검색 서버 결함 수정의 회귀 시험. 법령·사업·회신·조례는 모두 가상이며 runs/ 없이 돈다."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import certify, serve  # noqa: E402
from governance.tests.test_autorag_4tier import _promote_tag_batch  # noqa: E402

MERGED = "전남광주통합특별시"


def _unit(uk: str, name: str, article: str, text: str, level: str = "법률", org: str = "") -> dict:
    row = {
        "eid": uk, "kind": "law_article", "src_type": uk.split(":")[0], "doc_id": uk.split(":")[1].split("/")[0],
        "unit_key": uk, "human_key": f"{name}/{article}", "doc": uk.split("/")[0], "law_name": name, "law_level": level,
        "article": article, "title": "", "unit": "본문", "effective": "2026-01-01", "url": "", "sha": "0" * 16, "text": text,
    }
    return row | {"org": org} if org else row


def _tag(tag_id: str, uk: str, state: str, cite: str, source: str, category: str = "inquiry", **extra) -> dict:
    return {
        "tag_id": tag_id, "identity": f"{category}::{uk}::{tag_id}", "category": category, "unit_key": uk, "state": state,
        "certified": state == "certified_g", "mech": "pass", "fields": {}, "cite": cite,
        "agency_cite": cite if state == "certified_g" else "", "source_cite": "", "source": source, "why": [], **extra,
    }


# (unit key, agency, service name)
LOCAL_SERVICES = [
    ("BOKJI:L:W01/card", f"{MERGED} 여수시", "별빛 산책 지원"),
    ("BOKJI:L:W02/card", f"{MERGED} 광산구", "별빛 산책 지원"),
    ("BOKJI:L:W03/card", f"{MERGED}", "전라남도 별빛 산책 지원"),
    ("BOKJI:L:W04/card", "경기도 수원시", "별빛 산책 지원"),
    ("BOKJI:L:W05/card", "서울특별시 강남구", "별빛 산책 지원"),
    ("BOKJI:L:W06/card", "서울특별시 중구", "별빛 산책 지원"),
    ("BOKJI:L:W07/card", "경상북도 포항시", "별빛 산책 지원"),
]

FORM_UK = "LAW:990101/제12조"
REPLY_UK = "LAW:990102/제3조"
DISEASE_UK = "LAW:990103/제11조"
FINE_UK = "LAW:990104/제80조"
FESTIVAL_UK = "ORDIN:9900009/제5조"
LEDGER = [
    _unit(FORM_UK, "모래채취 가상법 시행규칙", "제12조", "신청서에는 이름, 생년월일, 전화번호, 주소를 적고 첨부 서류를 붙여 제출한다."),
    _unit(REPLY_UK, "하늘길 통신법", "제3조", "하늘길통신사업을 하려는 자는 신고하여야 한다."),
    _unit(DISEASE_UK, "초록열매병의 예방 및 관리에 관한 법률", "제11조", "초록열매병을 진단한 의사는 관할 보건소장에게 신고하여야 한다."),
    _unit(FINE_UK, "구름집 건축법", "제80조", "허가권자는 시정명령을 따르지 않은 자에게 300만원 이하의 과태료를 30일 이내에 부과한다."),
    _unit(FESTIVAL_UK, "태백시 달맞이 축제 지원 조례", "제5조", "시장은 달맞이 축제 지원 대상을 정한다.", "조례", "강원특별자치도 태백시"),
]
VIEW = [
    _tag("INQ-9901", REPLY_UK, "certified_g", "ref: INQ-9901 | 하늘길통신사업 신고 의무는 신청 전에 지켜야 하며 신고서를 제출합니다.", "소관부처 회신 INQ-9901 (가상부)"),
    _tag("INQ-9902", FESTIVAL_UK, "certified_g", "ref: INQ-9902 | 달맞이 축제 지원 대상은 시민입니다.", "소관부처 회신 INQ-9902 (가상시)"),
]


def _index(root: Path) -> serve.FTSIndex:
    build, versions, canon = root / "build", root / "versions", root / "canonical"
    build.mkdir()
    canon.mkdir()
    for name, rows in (("ledger", LEDGER), ("view", VIEW), ("certifications", []), ("inquiries", [])):
        (build / f"{name}.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    certify.promote(build, versions)
    ledger, view = [], []
    for n, (uk, org, name) in enumerate(LOCAL_SERVICES, 1):
        text = f"[서비스명] {name} [소관기관명] {org} [신청방법] 방문 신청"
        ledger.append(_unit(uk, name, "card", text, "복지로", org))
        view.append(_tag(f"apply_duty#{n}", uk, "checked", text, f"{name} ({org})", "apply_duty", scope="local"))
    _promote_tag_batch(canon, "bokjiro_local", ledger_rows=ledger, view_rows=view)
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps({"batches": {
        "bokjiro_local": {"batch": "bokjiro_local", "kind": "tags"},
        "law_not_here": {"batch": "law_not_here", "kind": "tags"},
    }}), encoding="utf-8")
    return serve.FTSIndex(versions_dir=versions, canonical_root=canon, canonical_manifest=manifest)


class ServeFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.idx = _index(cls.root)
        cls.app = serve.MCPApp(cls.idx)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.idx.close()
        cls._tmp.cleanup()

    def keys(self, query: str, **kw) -> set[str]:
        return {c.get("unit_key") for c in self.idx.search_4tier(query, k=16, max_tokens=4000, **kw)["results"]}


class RegionTest(ServeFixture):
    """serve_a-01·04·07"""

    def local(self, region: str) -> set[str]:
        return {k[8:11] for k in self.keys("별빛 산책 지원 신청", region=region) if k and k.startswith("BOKJI:L:")}

    def test_merged_city_label_follows_the_municipality(self) -> None:
        for region in ("전라남도 여수시", f"{MERGED} 여수시", "여수시"):
            self.assertIn("W01", self.local(region), region)
            self.assertNotIn("W02", self.local(region), region)
        for region in ("광주광역시", "광주광역시 광산구", f"{MERGED} 광산구"):
            self.assertEqual(self.local(region), {"W02"}, region)
        self.assertEqual(self.local("전라남도"), {"W01", "W03"})
        self.assertEqual(self.local(MERGED), {"W01", "W02", "W03"})

    def test_merged_city_region_match(self) -> None:
        match = serve.region_matches
        self.assertFalse(match("광주광역시", f"{MERGED} 순천시"))
        self.assertFalse(match(f"{MERGED} 여수시", "광주광역시"))
        self.assertTrue(match("전라남도 순천시", f"{MERGED} 순천시"))
        self.assertTrue(match(f"{MERGED} 순천시", "전라남도"))
        self.assertTrue(match("광주광역시 북구", f"{MERGED} 북구"))
        self.assertTrue(match("광주광역시", MERGED))
        self.assertFalse(match("전라남도 북구", f"{MERGED} 북구"))

    def test_district_or_neighbourhood_keeps_its_city(self) -> None:
        for region in ("경기도 수원시", "경기도 수원시 영통구", "수원시 영통구 매탄동"):
            self.assertEqual(self.local(region), {"W04"}, region)
        self.assertEqual(self.local("서울특별시 강남구 역삼동"), {"W05"})
        for region in ("경상북도 포항시 남구", "포항시 남구"):
            self.assertEqual(self.local(region), {"W07"}, region)

    def test_narrowing_does_not_open_other_places(self) -> None:
        self.assertFalse(serve.region_matches("경기도 수원시 영통구", "경기도 수원시 장안구"))
        self.assertFalse(serve.region_matches("경상북도 포항시 남구", "경상북도 포항시 북구"))
        for region in ("서울특별시 역삼동", "경기도 수원시 분당구", "경북 없는시", "경기도 수원시 없는동네"):
            self.assertFalse(serve.is_valid_region_combo(region), region)
        for region in ("경상북도 안동시", "충청북도 영동군", "경기도 구리시", "전북 정읍"):
            self.assertTrue(serve.is_valid_region_combo(region), region)

    def test_homonym_without_province_asks_which_one(self) -> None:
        payload = self.idx.search_4tier("별빛 산책 지원 신청", region="중구")
        self.assertFalse([c for c in payload["results"] if c.get("region")])
        self.assertTrue(payload["region_isolation"]["ambiguous_region"])
        text = serve.format_fact_cards_text(payload)
        self.assertIn("어느 시·도인지", text)
        self.assertNotIn("코퍼스 미수록", text)
        for region in ("서울특별시 중구", "수원시", "포항시 남구"):
            self.assertNotIn("ambiguous_region", self.idx.search_4tier("별빛 산책 지원", region=region)["region_isolation"], region)


class Tier1GateTest(ServeFixture):
    """serve_a-02·05·08, serve_b-07"""

    def states(self, query: str, **kw) -> dict[str, str]:
        return {c["unit_key"]: c["state"] for c in self.idx.search_4tier(query, max_tokens=4000, **kw)["results"] if c["tier"] == 1}

    def test_reply_needs_one_of_the_query_own_words(self) -> None:
        for query in ("잠수로봇 신청", "잠수로봇 신고 의무"):
            self.assertNotIn("certified_g", self.states(query).values(), query)
        self.assertEqual(self.states("하늘길통신사업 신고").get(REPLY_UK), "certified_g")

    def test_region_query_drops_form_text_whatever_the_field_names(self) -> None:
        for query in ("신청서 성명 주소 첨부 서류", "신청서 이름 주소 첨부 서류", "신청서 생년월일 전화번호 첨부 서류"):
            self.assertNotIn(FORM_UK, self.states(query, region="경기도 수원시"), query)
        self.assertIn(FORM_UK, self.states("모래채취 신청서 첨부 서류", region="경기도 수원시"))

    def test_region_query_keeps_the_national_reply(self) -> None:
        for region in ("경기도 수원시", "전라남도 여수시"):
            self.assertEqual(self.states("하늘길통신사업 신고", region=region).get(REPLY_UK), "certified_g", region)

    def test_prevention_act_is_a_law_name(self) -> None:
        self.assertEqual(serve._query_law_anchors("초록열매병예방법 신고"), ["초록열매병예방법"])
        for query in ("신청방법 안내", "여권 신청 방법", "식중독 예방법 신고"):
            self.assertEqual(serve._query_law_anchors(query), [], query)
        # The short name also finds the full title, and only that law
        self.assertEqual(set(self.states("초록열매병예방법 신고")), {DISEASE_UK})
        self.assertEqual(self.states("노랑열매병예방법 신고"), {})

    def test_answerable_uses_the_same_isolation_and_gate(self) -> None:
        check = self.idx.check_answerable
        self.assertEqual(check("하늘길통신사업 신고")["code"], "answerable_certified")
        self.assertEqual(check("신청 신고 의무")["code"], "unanswerable")
        self.assertEqual(check("잠수로봇 신고")["matched_tags"], [])
        self.assertEqual(check("달맞이 축제 지원")["code"], "region_required")
        self.assertEqual(check("달맞이 축제 지원", region="강원특별자치도 태백시")["code"], "answerable_certified")
        self.assertEqual(check("달맞이 축제 지원", region="경기도 수원시")["code"], "unanswerable")

    def test_legacy_search_shows_where_a_local_card_belongs(self) -> None:
        rows = self.app.call_tool("search", {"query": "달맞이 축제 지원"})["results"]
        self.assertEqual({r["region"] for r in rows if r["unit_key"] == FESTIVAL_UK}, {"강원특별자치도 태백시"})
        self.assertFalse([r for r in rows if r["unit_key"] != FESTIVAL_UK and "region" in r])


class MessageTest(ServeFixture):
    """serve_a-03·06·10, serve_b-01·04·05·12"""

    def text(self, query: str, **kw) -> str:
        return self.app.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "search_4tier", "arguments": {"query": query, **kw}}})["result"]["content"][0]["text"]

    @staticmethod
    def payload(mode: str = "full", dropped: int = 0, limited: bool = False, results: int = 1, **region) -> dict:
        return {
            "results": [{"tier": 2, "ref": f"e{i}", "unit_key": f"K{i}", "source": "구름집 건축법 제80조"} for i in range(results)],
            "limited_by_count": limited, "canonical_status": {"mode": mode}, "region_isolation": region,
            "token_budget": {"dropped_by_budget": dropped, "max_tokens": 200},
        }

    def test_missing_from_cards_is_never_called_missing_from_corpus(self) -> None:
        for kw in ({}, {"dropped": 2}, {"limited": True}, {"mode": "partial"}, {"mode": "fallback_base_only"}):
            text = serve.format_fact_cards_text(self.payload(**kw))
            self.assertNotIn("미수록", text, kw)
            self.assertIn("[매칭 범위] 상위 근거 1장", text)
            self.assertEqual("자료가 없다는 뜻은 아닙니다" in text, bool(kw), kw)
        self.assertIn("재검색하지 말고", serve.format_fact_cards_text(self.payload()))
        self.assertIn("설치되지 않았으므로", serve.format_fact_cards_text(self.payload(mode="partial")))

    def test_count_limit_is_reported(self) -> None:
        few = self.idx.search_4tier("별빛 산책 지원 신청", region=MERGED, tier2_k=1, k=1, max_tokens=4000)
        allc = self.idx.search_4tier("별빛 산책 지원 신청", region=MERGED, tier2_k=20, k=20, max_tokens=4000)
        self.assertTrue(few["limited_by_count"])
        self.assertFalse(allc["limited_by_count"])

    def test_empty_and_over_budget_results_are_told_apart(self) -> None:
        none = self.text("쀍뷁뛟")
        self.assertIn("[결과 없음]", none)
        self.assertIn("정본모드=partial", none.split("[결과 없음]")[1])
        cut = serve.format_fact_cards_text(self.payload(results=0, dropped=3))
        self.assertIn("[예산 부족] 찾은 근거 3건", cut)
        for text in (none, cut):
            self.assertNotIn("카드로 답이 되면", text)

    def test_repeat_signal_stays_inside_one_session(self) -> None:
        query = "하늘길통신사업 신고"
        self.assertNotIn("[완결]", self.text(query, session_id="a"))
        self.assertNotIn("[완결]", self.text(query, session_id="b"))
        again = self.text(query, session_id="a")
        self.assertIn("새로 나온 카드가 없습니다", again)
        self.assertNotIn("더 찾을 근거가 없", again)
        partly = serve.format_fact_cards_text(self.payload(), repeat_overlap=0.6)
        self.assertIn("새로 나온 카드도 있으니", partly)

    def test_unknown_and_missing_batches_are_named(self) -> None:
        text = self.text("하늘길통신사업 신고", batches=["bokjiro_loca", "law_not_here", "bokjiro_local"])
        self.assertIn("등록되지 않은 배치라 조회하지 못했습니다: bokjiro_loca\n", text)
        self.assertIn("설치되지 않아 조회하지 못했습니다: law_not_here\n", text)


class CitationTest(ServeFixture):
    """serve_b-02·08·09"""

    FACT = "허가권자는 시정명령을 따르지 않은 자에게 {} 이하의 과태료를 {} 이내에 부과한다"

    def check(self, sentence: str) -> dict:
        out = self.idx.search_4tier("구름집 건축법 과태료", max_tokens=4000, registry=self.app.registry, session_id="cite")
        ref = next(c["ref"] for c in out["results"] if c["unit_key"] == FINE_UK)
        return self.app.call_tool("check_citations", {"answer": f"{sentence} [{ref}].", "session_id": "cite", "query_id": out["query_id"]})["report"][0]

    def test_changed_number_article_or_law_fails(self) -> None:
        good = self.FACT.format("300만원", "30일")
        for sentence in (good, self.FACT.format("3백만원", "30일"), f"구름집 건축법 제80조에 따라 {good}", f"동법 제80조에 따라 {good}"):
            self.assertTrue(self.check(sentence)["ok"], sentence)
        for sentence in (self.FACT.format("5,000만원", "30일"), self.FACT.format("300만원", "3개월"),
                         f"구름집 건축법 제999조에 따라 {good}", f"도로교통법 제80조에 따라 {good}", "예"):
            self.assertFalse(self.check(sentence)["ok"], sentence)

    def test_amounts_compare_by_value(self) -> None:
        same = serve._amounts
        self.assertEqual(set(same("3천5백만원")), set(same("35,000,000원")))
        self.assertEqual(set(same("1억 5천만원")), set(same("1억5,000만원")))
        self.assertEqual(set(same("100분의 50")), set(same("50%")))
        self.assertEqual(set(same("제80조 300만원")), set(same("300만원")))
        self.assertEqual(same("2026년 1월 1일부터"), {})

    def test_flipped_meaning_gets_a_warning(self) -> None:
        issued = {"e1": {"kind": "tag", "state": "checked", "source": "구름집 건축법 제80조", "cite": "허가권자는 과태료를 부과한다."}}
        self.assertTrue(serve.check_citations("허가권자는 과태료를 부과하지 아니한다 [e1].", issued)[0]["warnings"])
        self.assertNotIn("warnings", serve.check_citations("허가권자는 과태료를 부과한다 [e1].", issued)[0])

    def test_interpretation_ref_is_named_as_non_normative(self) -> None:
        row = serve.check_citations("법제처는 볼 수 없다고 해석했다. [i1]", {})[0]
        self.assertFalse(row["ok"])
        self.assertNotIn("근거 ID 없음", row["issues"])
        self.assertIn("비규범", row["issues"][0])

    def test_card_cut_by_budget_cannot_be_cited(self) -> None:
        out = self.idx.search_4tier("별빛 산책 지원 신청", region=MERGED, max_tokens=200, registry=self.app.registry, session_id="cut")
        self.assertGreater(out["token_budget"]["dropped_by_budget"], 0)
        self.assertEqual(set(self.app.registry.resolve("cut")), {c["ref"] for c in out["results"]})
        self.assertEqual(set(self.app.registry.resolve("cut", out["query_id"])), {c["ref"] for c in out["results"]})


class BridgeCardTest(unittest.TestCase):
    """serve_b-06"""

    def test_quote_is_the_stored_rule_text(self) -> None:
        import sqlite3
        import threading

        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE admrul_nodes (mst TEXT, art1_snip TEXT)")
        con.execute("INSERT INTO admrul_nodes VALUES ('M1', '1. 목적 이 기준은 구름집 건축법 제80조에 따른다.')")
        hit = {"mst": "M1", "name": "구름집 과태료 기준", "kind": "고시", "ministry": "가상부", "law_name": "구름집 건축법",
               "art": "제80조", "article_key": FINE_UK}
        store = type("Store", (), {"available": True, "_lock": threading.RLock(), "open": lambda self: con,
                                   "search_admrul_by_query": lambda self, *a, **k: [hit]})()
        item = serve.FTSIndex._standalone_admrul_bridge_item(type("Idx", (), {"_bridges": store})(), "구름집 건축법 과태료 기준 고시", [])
        self.assertEqual(item["cite"], "1. 목적 이 기준은 구름집 건축법 제80조에 따른다.")
        self.assertEqual(item["fields"]["규칙"], "구름집 과태료 기준")


BAD_LINES = [
    b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}',
    b'{"jsonrpc":"2.0","id":' + b"9" * 5000 + b',"method":"ping"}',
    b"[" * 200_000,
    b'{"jsonrpc":"2.0","id":"\xff"}',
]


class RobustnessTest(ServeFixture):
    """serve_b-03·10·11·13·16"""

    @staticmethod
    def rpc(args: list[str], lines: list[bytes]) -> list[dict]:
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")} | {"LC_ALL": "en_US.UTF-8"}
        run = subprocess.run([sys.executable, *args], input=b"\n".join(lines) + b"\n", capture_output=True, cwd=ROOT, env=env, timeout=120)
        assert run.returncode == 0, run.stderr[-500:]
        return [json.loads(line) for line in run.stdout.splitlines()]

    def test_one_bad_line_does_not_stop_the_server(self) -> None:
        ping = b'{"jsonrpc":"2.0","id":7,"method":"ping"}'
        servers = [["-m", "governance.serve", "mcp", "--versions", str(self.root / "versions")]]
        if (ROOT / "data" / "confirmed" / "manifest.json").is_file():
            servers.append(["mcp/server.py"])
        for args in servers:
            out = self.rpc(args, [*BAD_LINES, ping])
            self.assertEqual(len(out), len(BAD_LINES) + 1, args)
            self.assertEqual(out[-1], {"jsonrpc": "2.0", "id": 7, "result": {}}, args)

    @unittest.skipUnless((ROOT / "data" / "confirmed" / "manifest.json").is_file(), "tag data pack (data/confirmed) is not installed")
    def test_legacy_server_rejects_wrong_types(self) -> None:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        found = self.rpc(["mcp/server.py"], [json.dumps(call | {"params": {"name": "search", "arguments": {"query": "신청"}}}).encode()])
        item = json.loads(found[0]["result"]["content"][0]["text"])["items"][0]["id"]
        out = self.rpc(["mcp/server.py"], [
            json.dumps(call | {"params": {"name": ["x"]}}).encode(),
            json.dumps(call | {"params": {"name": "node", "arguments": {"id": item, "rel_kinds": 5}}}).encode(),
        ])
        self.assertEqual([r["error"]["code"] for r in out], [-32602, -32603])

    def test_null_tier4_k_uses_the_default(self) -> None:
        self.assertIn("results", self.app.call_tool("search_4tier", {"query": "하늘길통신사업 신고", "tier4_k": None}))

    def test_broken_active_pointer_keeps_the_last_good_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            versions = Path(td) / "versions"
            shutil.copytree(self.root / "versions", versions)
            idx = serve.FTSIndex(versions_dir=versions)
            try:
                good = (versions / "ACTIVE").read_text(encoding="utf-8")
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    for broken in ("20990101_000000", ""):
                        (versions / "ACTIVE").write_text(broken, encoding="utf-8")
                        self.assertTrue(idx.search("하늘길통신사업 신고")[0], broken)
                        idx.search("하늘길통신사업 신고")
                self.assertIn("이전 버전", err.getvalue())
                self.assertLessEqual(err.getvalue().count("경고"), 2)
                (versions / "ACTIVE").write_text(good, encoding="utf-8")
                self.assertTrue(idx.search("하늘길통신사업 신고")[0])
            finally:
                idx.close()
            (versions / "ACTIVE").unlink()
            with self.assertRaises(FileNotFoundError):
                serve.FTSIndex(versions_dir=versions)

    def test_json_output_with_answer_is_one_document(self) -> None:
        run = subprocess.run(
            [sys.executable, "-m", "governance.serve", "query", "하늘길통신사업 신고", "--versions", str(self.root / "versions"),
             "--answer", "하늘길통신사업은 신고한다 [e1]."],
            cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(run.stdout)["citation_report"][0]["refs"], ["e1"])


if __name__ == "__main__":
    unittest.main()
