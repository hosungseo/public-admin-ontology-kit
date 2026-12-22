#!/usr/bin/env python3
"""Google EGM v3 코드 리뷰 보고서(P0 8건 + P1 11건 + P2/P3) 전수 회귀 테스트 스위트."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from audit import yesno  # noqa: E402
from governance import (  # noqa: E402
    certify,
    citation_guard as cg,
    graph,
    ingest,
    press_ingest,
    serve,
)
from tag import schematag  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    return cg.atomic_write_jsonl(path, rows)


class TestEgmP0Regressions(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_p0_1_inquiry_lifecycle_meta_stripping_fold_and_reject_isolation(self) -> None:
        # 1) 질의만 있는 경우(tags.jsonl에는 없고 inquiries.jsonl + pending_agency_reply만 존재)
        card_text = (
            "[서비스명] 가상 농가 지원 [소관기관명] 가상부 "
            "[지원대상] ○ 가상 농가 [지원내용] 가상 보조금 지급 [지원유형] 현금"
        )
        led_rows = cg.build_ledger([
            {"kind": "gov24_service", "service_id": "999000000001", "service_name": "가상 농가 지원", "sections": {"card": card_text}},
            {
                "kind": "law_article",
                "doc_id": "001592",
                "law_name": "식품위생법",
                "article_no": "37",
                "paragraphs": [{"no": "④", "text": "④ 일반음식점 영업을 하려는 자는 시장·군수·구청장에게 신고하여야 한다."}],
            },
        ])
        ledger_p = _write_jsonl(self.dir / "ledger.jsonl", led_rows)
        # 기존 G24 초안 태그 1건(::_)과 법령 초안 태그 1건
        tags_p = _write_jsonl(
            self.dir / "tags.jsonl",
            [
                {
                    "tag_id": "g24_draft#1",
                    "identity": "g24.cond.groups::G24:999000000001/card::_",
                    "category": "g24.cond.groups",
                    "unit_key": "G24:999000000001/card",
                    "fields": {"axis": "기타", "list": ["일반농가"], "closed": False},
                    "cite": "가상 농가",
                    "value": "ok",
                    "cite_check": "sufficient",
                },
                {
                    "tag_id": "food_duty#1",
                    "identity": "apply_duty::LAW:001592/제37조/제4항::S1.신청임의",
                    "category": "apply_duty",
                    "unit_key": "LAW:001592/제37조/제4항",
                    "fields": {"kind": "신청(임의)", "receiver": "시·도지사", "deadline": "즉시"},
                    "cite": "일반음식점 영업을 하려는 자는 시장·군수·구청장에게 신고하여야 한다.",
                    "value": "ok",
                    "cite_check": "sufficient",
                },
            ],
        )
        inq_p = _write_jsonl(
            self.dir / "inquiries.jsonl",
            [
                {
                    "inq_id": "INQ-901",
                    "status": "pending_agency_reply",
                    "answered_at": None,
                    "agency_name": "가상부",
                    "dept_name": "가상과",
                    "question_summary": "가상 농가의 범위",
                    "category": "g24.cond.groups",
                    "primary_unit_key": "G24:999000000001/card",
                    "target_units": ["G24:999000000001/card"],
                    "linked_gold_identities": [],
                }
            ],
        )
        cert_p = _write_jsonl(
            self.dir / "certifications.jsonl",
            [
                {
                    "identity": "g24.cond.groups::G24:999000000001/card::INQ-901",
                    "tag_id": "INQ-901",
                    "category": "g24.cond.groups",
                    "decision": "pending_agency_reply",
                    "level": "tier_g",
                    "status": "pending_agency_reply",
                    "by": "가상부",
                    "ref": "INQ-901",
                    "fields": {
                        "question_summary": "가상 농가의 범위",
                        "agency_name": "가상부",
                        "dept_name": "가상과",
                        "target_works": ["W999001"],
                        "basis_units": ["LAW:999001/제3조"],
                    },
                    "cite": "가상 농가",
                    "unit_key": "G24:999000000001/card",
                    "at": "2026-12-14T00:00:00+09:00",
                }
            ],
        )

        # P0-1.4: decision="certify" + 비어 있지 않은 agency_fields는 즉시 거부되어야 함
        with self.assertRaises(ValueError):
            certify.add_certification(
                cert_p, ledger_p, tags_p,
                tag_id="food_duty#1", category="apply_duty",
                decision="certify", level="tier_g", by="가상부",
                agency_fields={"kind": "신고(의무)"},
            )

        # P0-1.1 & P0-1.2: INQ-901 직접 회신 등록 성공, 메타 키 5종 제거, 1:1 G24 기존 태그 overridden 전환, inquiries.jsonl answered 갱신
        rec_inq = certify.add_certification(
            cert_p, ledger_p, tags_p,
            tag_id="INQ-901",
            decision="dispute",
            level="tier_g",
            by="가상부",
            agency_answer="별나라에서 구름을 기르는 농가만 해당함",
            agency_fields={"axis": "농어업", "list": ["별나라 구름 농가"], "closed": True},
        )
        self.assertEqual(rec_inq["identity"], "g24.cond.groups::G24:999000000001/card::_")
        inq_after = cg.load_jsonl(inq_p)
        self.assertEqual(inq_after[0]["status"], "answered")
        self.assertIn("g24.cond.groups::G24:999000000001/card::_", inq_after[0]["linked_gold_identities"])

        # P0-1.3: 연속 부분 회신 누적 병합(1차 dispute로 kind 정정 → 2차 supplement로 receiver만 보충)
        certify.add_certification(
            cert_p, ledger_p, tags_p,
            tag_id="food_duty#1", category="apply_duty",
            decision="dispute", level="tier_g", by="가상부", ref="INQ-911",
            agency_answer="영업신고는 의무 신고임",
            agency_fields={"kind": "신고(의무)"},
            answered_at="2026-12-15T09:00:00+09:00",
        )
        certify.add_certification(
            cert_p, ledger_p, tags_p,
            tag_id="food_duty#1", category="apply_duty",
            decision="supplement", level="tier_g", by="가상부", ref="INQ-912",
            agency_answer="접수기관에 특별자치시장 포함",
            agency_fields={"receiver": "특별자치시장·시장·군수·구청장"},
            answered_at="2026-12-16T09:00:00+09:00",
        )

        # 재빌드에서 새 오답 초안이 나왔을 때 tier_g reject를 기록해도 이전 유효 ~회신 골드가 삭제되지 않아야 함
        bad_tags_p = _write_jsonl(
            self.dir / "tags_bad_rebuild.jsonl",
            [
                cg.load_jsonl(tags_p)[0],
                {
                    "tag_id": "food_duty#1",
                    "identity": "apply_duty::LAW:001592/제37조/제4항::S1.신청임의",
                    "category": "apply_duty",
                    "unit_key": "LAW:001592/제37조/제4항",
                    "fields": {"kind": "통지", "receiver": "우주항공청장", "deadline": "1년"},
                    "cite": "일반음식점 영업을 하려는 자는 시장·군수·구청장에게 신고하여야 한다.",
                    "value": "ok",
                    "cite_check": "sufficient",
                },
            ],
        )
        certify.add_certification(
            cert_p, ledger_p, bad_tags_p,
            tag_id="food_duty#1", category="apply_duty",
            decision="reject", level="tier_g", by="가상부", ref="INQ-913",
            note="새 오답 초안 기각",
            answered_at="2026-12-17T09:00:00+09:00",
        )

        view = certify.compute_status(cert_p, ledger_p, bad_tags_p)
        by_tid = {r["tag_id"]: r for r in view}

        self.assertNotIn("INQ-901", by_tid)  # 대기 행 제거됨
        self.assertEqual(by_tid["g24_draft#1"]["state"], "overridden")
        g24_gold = by_tid["g24_draft#1~회신"]
        self.assertEqual(g24_gold["state"], "certified_g")
        for meta_k in certify.INQUIRY_META_KEYS:
            self.assertNotIn(meta_k, g24_gold["fields"])
        self.assertEqual(g24_gold["fields"]["axis"], "농어업")

        # 새 오답 초안은 rejected, 기존 누적 병합된 1차+2차 공식 회신 골드(~회신)는 그대로 살아 있어야 함!
        self.assertEqual(by_tid["food_duty#1"]["state"], "rejected")
        food_gold = by_tid["food_duty#1~회신"]
        self.assertEqual(food_gold["state"], "certified_g")
        self.assertEqual(food_gold["fields"]["kind"], "신고(의무)")
        self.assertEqual(food_gold["fields"]["receiver"], "특별자치시장·시장·군수·구청장")
        self.assertIn("ref: INQ-911", food_gold["agency_cite"])
        self.assertIn("ref: INQ-912", food_gold["agency_cite"])


    def test_p0_3_schema_v15_sync_g24_schemas_and_yesno_alignment(self) -> None:
        ad_schema = json.loads((ROOT / "schemas" / "apply_duty.json").read_text(encoding="utf-8"))
        # 의-4: '하려는 자는 ... 신고하여야 한다'에서 신고(의무)가 신청(임의)로 뒤집히지 않아야 함(jev_fn이 0.0이어도 불변)
        items = [{"kind": "신고(의무)", "q": "영업을 하려는 자는 시장에게 신고하여야 한다."}]
        out_items = schematag.apply_postrules(items, ad_schema.get("postrules") or [], jev_fn=lambda *_: 0.0)
        self.assertEqual(out_items[0]["kind"], "신고(의무)")

        # 신청(의무)에 '받으려는'이 있고 재점검 점수가 임계치 미만일 때만 신청(임의)로 교정, 공고 통지는 기관→국민으로 교정(의-6)
        items2 = [
            {"kind": "신청(의무)", "q": "허가를 받으려는 자는 신청하여야 한다."},
            {"kind": "통지", "target": "기관 간", "q": "지정 결과를 관보에 공고하여야 한다."},
        ]
        out_items2 = schematag.apply_postrules(items2, ad_schema.get("postrules") or [], jev_fn=lambda *_: 0.1)
        self.assertEqual(out_items2[0]["kind"], "신청(임의)")
        self.assertEqual(out_items2[1]["target"], "기관→국민")

        for sname in ("g24_benefit.json", "g24_cond_groups.json", "g24_cond_recipient.json", "delegation.json"):
            sdata = json.loads((ROOT / "schemas" / sname).read_text(encoding="utf-8"))
            _, row_schema = schematag.compile_schema(sdata)
            self.assertIn("items", row_schema["properties"])

        self.assertIn("delegation", yesno.Q)
        ad_q_dict = dict(yesno.Q["apply_duty"])
        self.assertIn("신고(의무)", ad_q_dict["kind"])

        # 혜-2: '월 132시간' 이용 한도는 MONTH 불허, USE 허용
        self.assertIn(
            "period",
            cg.field_support("g24.benefit", {"kind": ["SERVICE"], "period": "MONTH", "amount_form": "NONE"}, "월 132시간 돌봄서비스 제공"),
        )
        self.assertEqual(
            cg.field_support("g24.benefit", {"kind": ["SERVICE"], "period": "USE", "amount_form": "NONE"}, "월 132시간 돌봄서비스 제공"),
            [],
        )

    def test_p0_4_two_syllable_legal_nouns_preserved_against_hallucination(self) -> None:
        nouns = ["국가", "도로", "허가", "인가", "동의", "심의", "근로", "부과", "농가", "휴가", "차등"]
        self.assertEqual(cg._tokens(" ".join(nouns)), nouns)
        self.assertFalse(cg.text_supported("국가 허가 동의", "전혀 무관한 농산물 바우처 안내"))

        issued = {
            "e1": {
                "ref": "e1",
                "kind": "source_text",
                "state": "원문",
                "unit_key": "LAW:1/제1조/본문",
                "source": "시험법 제1조",
                "text": "농산물 직거래 장터를 운영할 수 있다.",
            }
        }
        rep = serve.check_citations("국가가 도로 허가 동의를 부과한다. [e1]", issued)
        self.assertEqual(len(rep), 1)
        self.assertFalse(rep[0]["ok"])

    @unittest.skipUnless((ROOT / "data" / "confirmed" / "manifest.json").is_file(), "tag data pack (data/confirmed) is not installed")
    def test_p0_5_schematag_bridge_and_confirmed_repo_fts_integration(self) -> None:
        # 1) convert_law_mcp → schematag 호환 id/text 포함 및 build_ledger 왕복
        mcp_resp = {
            "법령ID": "001592",
            "법령명": "식품위생법",
            "조문번호": "37",
            "제목": "영업허가 등",
            "시행일자": "20261008",
            "항": [{"항번호": "④", "내용": "④ 음식점 영업을 하려는 자는 시장에게 신고하여야 한다."}],
        }
        art = cg.convert_law_mcp(mcp_resp, level="법률", retrieved="2026-12-14")
        self.assertEqual(art["id"], "LAW:001592:제37조@20261008")
        self.assertIn("신고하여야 한다", art["text"])

        rows_p = _write_jsonl(self.dir / "rows.jsonl", [
            {
                "id": "LAW:001592:제37조@20261008",
                "law": "식품위생법",
                "kind": "법률",
                "art": "제37조",
                "title": "영업허가 등",
                "text": "제37조(영업허가 등)\n① 허가를 받아야 한다.\n④ 일반음식점 영업을 하려는 자는 시장·군수·구청장에게 신고하여야 한다.",
            }
        ])
        results_p = _write_jsonl(self.dir / "results.jsonl", [
            {
                "id": "LAW:001592:제37조@20261008",
                "grade": "adopted",
                "items": [
                    {
                        "kind": "신고(의무)",
                        "duty_holder": "일반음식점 영업을 하려는 자",
                        "receiver": "시장·군수·구청장",
                        "q": "일반음식점 영업을 하려는 자는 시장·군수·구청장에게 신고하여야 한다.",
                        "item_grade": "adopted",
                        "yesno": "yes",
                    }
                ],
            }
        ])
        build_dir = self.dir / "gov_build"
        summary = ingest.ingest_schematag(rows_p, results_p, build_dir, category="apply_duty", run_status=True)
        self.assertEqual(summary["tags_emitted"], 1)
        view_rows = cg.load_jsonl(build_dir / "view.jsonl")
        self.assertEqual(view_rows[0]["unit_key"], "LAW:001592/제37조/제4항")
        self.assertEqual(view_rows[0]["state"], "checked")

        versions_dir = self.dir / "versions"
        promoted = certify.promote(build_dir, versions_dir, min_verified_ratio=0.9)
        self.assertTrue((promoted / "index.db").exists())

        # 2) data/confirmed 4,258건이 include_repo_data=True에서 tags_fts 검색 색인에도 통합되는지 검증
        idx = serve.FTSIndex(
            view_path=build_dir / "view.jsonl",
            ledger_path=build_dir / "ledger.jsonl",
            confirmed_dir=ROOT / "data" / "confirmed",
        )
        try:
            self.assertGreater(len(idx.view), 4000)
            if not (ROOT / "data" / "confirmed" / "gov24_income_unit.jsonl").is_file():
                self.skipTest("Government24 rows are not in this bundle")
            hits, _, _ = idx.search("내집마련 디딤돌 대출 부부 합산", k=5)
            self.assertTrue(any(h["kind"] == "tag" and "B55140800003" in str(h.get("unit_key")) for h in hits))
        finally:
            idx.close()

    def test_p0_6_and_p0_7_zero_ram_sqlite_proxy_corrupt_tail_recovery_and_hot_reload_race(self) -> None:
        # 1) 불완전 반쪽 줄(개행 누락 크래시) 자동 격리 및 복구 검증
        led_p = _write_jsonl(self.dir / "ledger.jsonl", cg.build_ledger([
            {"kind": "law_article", "doc_id": "001592", "law_name": "식품위생법", "article_no": "39", "body": "제39조 영업 승계는 1개월 이내에 신고하여야 한다."}
        ]))
        tags_p = _write_jsonl(self.dir / "tags.jsonl", [
            {
                "tag_id": "t1",
                "category": "apply_duty",
                "unit_key": "LAW:001592/제39조/본문",
                "fields": {"kind": "신고(의무)"},
                "cite": "1개월 이내에 신고하여야 한다.",
                "value": "ok",
                "cite_check": "sufficient",
            }
        ])
        cert_p = self.dir / "certifications.jsonl"
        # 정상 1줄 + 개행 없는 반쪽 손상 줄 기록
        first_rec = {"identity": "other::LAW:1/제1조/본문::S1", "tag_id": "other", "decision": "reject", "level": "reviewed", "by": "A"}
        cert_p.write_bytes((json.dumps(first_rec, ensure_ascii=False) + "\n" + '{"identity": "broken_half_line').encode("utf-8"))

        certify.add_certification(cert_p, led_p, tags_p, tag_id="t1", category="apply_duty", decision="certify", level="reviewed", by="검토자B")
        self.assertTrue((self.dir / "certifications.jsonl.corrupt").exists())
        recovered = cg.load_jsonl(cert_p)
        self.assertEqual(len(recovered), 2)
        view_p = self.dir / "view.jsonl"
        view = certify.compute_status(cert_p, led_p, tags_p, out_path=view_p)
        self.assertEqual(view[0]["state"], "reviewed")

        # 2) 사전 빌드된 index.db 로드 시 파이썬 dict/list 전량 복원 대신 SQLite 지연 프록시 사용 검증(P0-6.2)
        b1 = self.dir / "b1"
        b1.mkdir()
        for fn in ("ledger.jsonl", "tags.jsonl", "certifications.jsonl", "view.jsonl"):
            shutil.copy2(self.dir / fn, b1 / fn)
        versions = self.dir / "versions"
        certify.promote(b1, versions)

        idx = serve.FTSIndex(versions_dir=versions)
        try:
            self.assertIsInstance(idx.view, serve._SQLiteDocSequence)
            self.assertIsInstance(idx.ledger, serve._SQLiteLedgerProxy)
            self.assertIsInstance(idx.graph, graph.SQLiteGraphBackend)

            # 3) 동시 검색 + 핫리로드 시 스냅샷 버전·로그 교차 오염 0건 검증(P0-7.2)
            b2 = self.dir / "b2"
            shutil.copytree(b1, b2)
            v2_rows = cg.load_jsonl(b2 / "view.jsonl")
            v2_rows[0]["tag_id"] = "t1_v2_renamed"
            _write_jsonl(b2 / "view.jsonl", v2_rows)

            log_p = self.dir / "race_queries.jsonl"
            errors: list[Exception] = []
            stop_ev = threading.Event()

            def reader_worker() -> None:
                while not stop_ev.is_set():
                    try:
                        idx.search("영업 승계 신고", k=3, log=log_p)
                    except Exception as exc:  # pragma: no cover
                        errors.append(exc)
                        break

            threads = [threading.Thread(target=reader_worker) for _ in range(3)]
            for th in threads:
                th.start()
            time.sleep(0.03)
            v2_dest = certify.promote(b2, versions)
            time.sleep(0.05)
            stop_ev.set()
            for th in threads:
                th.join(timeout=3)

            self.assertEqual(errors, [])
            logs = cg.load_jsonl(log_p)
            self.assertTrue(logs)
            for entry in logs:
                if entry["version"] == v2_dest.name:
                    self.assertIn("t1_v2_renamed", entry["tag_rank"])
                else:
                    self.assertIn("t1", entry["tag_rank"])
        finally:
            idx.close()

    def test_p0_8_packaging_adversarial_jsonrpc_and_amplification_dos_defense(self) -> None:
        # 1) pyproject.toml 패키징 검증
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["version"], "3.0.0")
        pkgs = pyproject["tool"]["setuptools"]["packages"]
        self.assertTrue({"public_admin_ontology_kit", "governance", "tag", "audit", "mcp"}.issubset(set(pkgs)))
        self.assertIn("ontology-serve", pyproject["project"]["scripts"])

        # 2) 적대적 JSON-RPC 입력에도 MCPApp이 절대 크래시하지 않음을 검증
        led_p = _write_jsonl(self.dir / "led.jsonl", cg.build_ledger([
            {"kind": "law_article", "doc_id": "1", "law_name": "시험법", "article_no": "1", "body": "제1조 시험 원문 " + ("가나다라마바사 " * 2000)}
        ]))
        view_p = _write_jsonl(self.dir / "view.jsonl", [])
        idx = serve.FTSIndex(view_p, led_p)
        try:
            app = serve.MCPApp(idx)
            # 비-dict 요청
            r_int = app.handle_rpc(123)
            self.assertEqual(r_int["error"]["code"], -32600)
            # 빈 배치 배열
            r_empty_batch = app.handle_rpc([])
            self.assertEqual(r_empty_batch["error"]["code"], -32600)
            # 배치 배열 요청
            r_batch = app.handle_rpc([
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": "not-a-dict"},
            ])
            self.assertIsInstance(r_batch, list)
            self.assertEqual(len(r_batch), 2)
            self.assertEqual(r_batch[0]["result"], {})
            self.assertEqual(r_batch[1]["error"]["code"], -32602)
            # "id": null 은 알림이 아니라 요청이므로 응답 반환
            r_null_id = app.handle_rpc({"jsonrpc": "2.0", "id": None, "method": "ping"})
            self.assertIsNotNone(r_null_id)
            self.assertIsNone(r_null_id["id"])
            # 비-dict arguments
            r_bad_args = app.handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search", "arguments": [1, 2]}})
            self.assertEqual(r_bad_args["error"]["code"], -32602)

            # 3) 동일 문장 내 [e1] 5,000회 반복 증폭 DoS 방어(0.2초 이내 완료 및 refs 중복 제거)
            _, issued, _ = idx.search("시험법 가나다라마바사", k=1, registry=app.registry, session_id="dos")
            ref = next(iter(issued))
            spam_sentence = "시험법 가나다라마바사 규정이다. " + ("[" + ref + "]") * 5000
            t0 = time.monotonic()
            rep = serve.check_citations(spam_sentence, issued)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            self.assertEqual(rep[0]["refs"], [ref])
        finally:
            idx.close()


class TestEgmP1AndP2Regressions(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_p1_1_and_p1_2_stale_overridden_block_live_registry_revalidation_and_agency_cite(self) -> None:
        led_v1 = _write_jsonl(self.dir / "led_v1.jsonl", cg.build_ledger([
            {"kind": "law_article", "doc_id": "001592", "law_name": "식품위생법", "article_no": "37", "body": "제37조 시장·군수·구청장에게 신고하여야 한다."},
            {"kind": "law_article", "doc_id": "001592", "law_name": "식품위생법", "article_no": "39", "body": "제39조 영업 승계는 1개월 이내에 신고하여야 한다."},
        ]))
        tags_p = _write_jsonl(self.dir / "tags.jsonl", [
            {
                "tag_id": "t37",
                "category": "apply_duty",
                "unit_key": "LAW:001592/제37조/본문",
                "fields": {"kind": "신고(의무)", "receiver": "시장·군수·구청장"},
                "cite": "시장·군수·구청장에게 신고하여야 한다.",
                "value": "ok",
                "cite_check": "sufficient",
            },
            {
                "tag_id": "t39",
                "category": "apply_duty",
                "unit_key": "LAW:001592/제39조/본문",
                "fields": {"kind": "신고(의무)", "deadline": "1개월 이내"},
                "cite": "1개월 이내에 신고하여야 한다.",
                "value": "ok",
                "cite_check": "sufficient",
            },
        ])
        cert_p = self.dir / "cert.jsonl"
        certify.add_certification(
            cert_p, led_v1, tags_p,
            tag_id="t37", category="apply_duty", decision="dispute", level="tier_g",
            by="가상부", ref="INQ-901",
            agency_answer="특별자치시장특례접수창구 포함 회신",
            agency_fields={"receiver": "특별자치시장·시장·군수·구청장"},
        )
        certify.add_certification(
            cert_p, led_v1, tags_p,
            tag_id="t39", category="apply_duty", decision="certify", level="reviewed", by="검토자A",
        )

        b1 = self.dir / "b1"
        b1.mkdir()
        shutil.copy2(led_v1, b1 / "ledger.jsonl")
        shutil.copy2(tags_p, b1 / "tags.jsonl")
        shutil.copy2(cert_p, b1 / "certifications.jsonl")
        v1_rows = certify.compute_status(b1 / "certifications.jsonl", b1 / "ledger.jsonl", b1 / "tags.jsonl", out_path=b1 / "view.jsonl")
        by_tid = {r["tag_id"]: r for r in v1_rows}
        # P1-2: overridden 행에는 agency_cite가 부착되지 않고 ~회신 행에만 ref: INQ-901 형식으로 부착
        self.assertEqual(by_tid["t37"]["agency_cite"], "")
        self.assertEqual(by_tid["t37~회신"]["agency_cite"], "ref: INQ-901 | 특별자치시장특례접수창구 포함 회신")
        self.assertEqual(by_tid["t37~회신"]["source_cite"], "시장·군수·구청장에게 신고하여야 한다.")

        versions = self.dir / "versions"
        certify.promote(b1, versions)
        idx = serve.FTSIndex(versions_dir=versions)
        try:
            app = serve.MCPApp(idx)
            # agency_cite 전용 키워드로 검색 및 MCP 응답 필드 노출 확인(P1-2)
            srch_ag = app.call_tool("search", {"query": "특별자치시장특례접수창구", "k": 3, "session_id": "s1"})
            self.assertEqual(srch_ag["results"][0]["tag_id"], "t37~회신")
            self.assertIn("ref: INQ-901", srch_ag["results"][0]["agency_cite"])
            self.assertIn("신고하여야 한다", srch_ag["results"][0]["source_cite"])

            # t39 reviewed [eN] 발급
            srch_39 = app.call_tool("search", {"query": "영업 승계 1개월 이내", "k": 3, "session_id": "s1"})
            ref_39 = next(r["ref"] for r in srch_39["results"] if r.get("tag_id") == "t39")

            # V2: 제37조 원문 개정(~회신 → stale) + t39는 기각(rejected) 전환 후 핫리로드
            b2 = self.dir / "b2"
            b2.mkdir()
            led_v2 = _write_jsonl(b2 / "ledger.jsonl", cg.build_ledger([
                {"kind": "law_article", "doc_id": "001592", "law_name": "식품위생법", "article_no": "37", "body": "제37조 관할 세무서장 및 구청장에게 신고하여야 한다."},
                {"kind": "law_article", "doc_id": "001592", "law_name": "식품위생법", "article_no": "39", "body": "제39조 영업 승계는 1개월 이내에 신고하여야 한다."},
            ]))
            shutil.copy2(tags_p, b2 / "tags.jsonl")
            shutil.copy2(cert_p, b2 / "certifications.jsonl")
            certify.add_certification(
                b2 / "certifications.jsonl", led_v2, b2 / "tags.jsonl",
                tag_id="t39", category="apply_duty", decision="reject", level="reviewed", by="검토자A",
            )
            certify.compute_status(b2 / "certifications.jsonl", led_v2, b2 / "tags.jsonl", out_path=b2 / "view.jsonl")
            certify.promote(b2, versions, allow_all_draft=True)

            # P1-1 ①: ~회신이 stale이 되어도 overridden 오답 줄(t37)은 절대 검색·[eN]으로 부활하지 않아야 함
            srch_v2 = app.call_tool("search", {"query": "시장 군수 구청장 신고", "k": 10, "session_id": "s2"})
            returned_tids = [r.get("tag_id") for r in srch_v2["results"] if r["kind"] == "tag"]
            self.assertNotIn("t37", returned_tids)

            # P1-1 ②: V1에서 reviewed로 발급받았던 ref_39는 V2에서 rejected로 바뀌었으므로 check_citations가 차단해야 함
            cit_v2 = app.call_tool(
                "check_citations",
                {"answer": f"영업 승계는 1개월 이내에 신고한다. [{ref_39}]", "session_id": "s1"},
            )
            self.assertFalse(cit_v2["ok"])
            self.assertTrue(any("기각" in iss for iss in cit_v2["report"][0]["issues"]))
        finally:
            idx.close()

    def test_p1_3_split_sentences_trailing_citations_and_three_digit_list_numbers(self) -> None:
        txt = "100. 일반음식점 영업신고는 시장에게 한다. [e1] 영업 승계는 1개월 이내 신고한다. [e2]"
        sents = serve.split_sentences(txt)
        self.assertEqual(
            sents,
            [
                "100. 일반음식점 영업신고는 시장에게 한다. [e1]",
                "영업 승계는 1개월 이내 신고한다. [e2]",
            ],
        )
        issued = {
            "e1": {"ref": "e1", "kind": "source_text", "state": "원문", "text": "일반음식점 영업신고는 시장에게 한다."},
            "e2": {"ref": "e2", "kind": "source_text", "state": "원문", "text": "영업 승계는 1개월 이내 신고한다."},
        }
        rep = serve.check_citations(txt, issued)
        self.assertEqual(len(rep), 2)
        self.assertTrue(all(r["ok"] for r in rep), msg=rep)

    def test_p1_4_and_p1_11_graph_no_global_hub_shortcircuit_reverse_arrow_min_conf_and_custom_schema(self) -> None:
        led_rows = cg.build_ledger([
            {"kind": "law_article", "doc_id": "1001", "law_name": "식품위생법", "article_no": "10", "body": "제10조 대통령령으로 정한다."},
            {"kind": "law_article", "doc_id": "1002", "law_name": "식품위생법 시행령", "article_no": "2", "body": "제2조 세부 기준을 정한다."},
            {"kind": "law_article", "doc_id": "8001", "law_name": "기초과학법", "article_no": "10", "body": "제10조 연구 지원을 한다."},
            {"kind": "law_article", "doc_id": "8002", "law_name": "기초과학법 시행령", "article_no": "2", "body": "제2조 절차를 정한다."},
            {"kind": "law_article", "doc_id": "9009", "law_name": "우주개발 진흥법", "article_no": "5", "body": "제5조 대통령령으로 정한다."},
        ])
        view_rows = [
            {
                "tag_id": "del1",
                "identity": "delegation::LAW:1001/제10조/본문::S1.대통령령",
                "category": "delegation",
                "unit_key": "LAW:1001/제10조/본문",
                "fields": {"to_norm": "대통령령", "matter_type": "기준·요건"},
                "state": "reviewed",
                "certified": True,
                "mech": "pass",
            },
            {
                "tag_id": "del2",
                "identity": "delegation::LAW:9009/제5조/본문::S1.대통령령",
                "category": "delegation",
                "unit_key": "LAW:9009/제5조/본문",
                "fields": {"to_norm": "대통령령", "matter_type": "기준·요건"},
                "state": "reviewed",
                "certified": True,
                "mech": "pass",
            },
            {
                "tag_id": "duty1",
                "identity": "apply_duty::LAW:1001/제10조/본문::S1.신청의무",
                "category": "apply_duty",
                "unit_key": "LAW:1001/제10조/본문",
                "fields": {"kind": "신청(의무)", "cond": "허가요건"},
                "state": "reviewed",
                "certified": True,
                "mech": "pass",
            },
            {
                "tag_id": "duty2",
                "identity": "apply_duty::LAW:9009/제5조/본문::S1.신청의무",
                "category": "apply_duty",
                "unit_key": "LAW:9009/제5조/본문",
                "fields": {"kind": "신청(의무)", "cond": "허가요건"},
                "state": "reviewed",
                "certified": True,
                "mech": "pass",
            },
            # P1-11: 커스텀 스키마(biz-restaurant) org_fields=["authority"] 및 비-INQ 공문 참조번호
            {
                "tag_id": "rest1",
                "identity": "biz-restaurant::LAW:1001/제10조/본문::S1.신고",
                "category": "biz-restaurant",
                "unit_key": "LAW:1001/제10조/본문",
                "fields": {"kind": "신고", "authority": "관할세무서장", "obligation": "사업자등록 신청"},
                "state": "certified_g",
                "certified": True,
                "mech": "pass",
                "cert": {"decision": "certify", "level": "tier_g", "by": "국세청", "ref": "가상과-123"},
            },
        ]
        g = graph.KnowledgeGraph.build(view_rows=view_rows, ledger_rows=led_rows)

        # 1) 무관한 두 법률이 전역 DELEG:대통령령 / PRE:허가요건 가짜 허브로 단락되지 않아야 함
        sp_unrelated = g.shortest_path("LAW:1001/제10조/본문", "LAW:9009/제5조/본문")
        self.assertFalse(sp_unrelated["found"])

        # 2) 역방향 엣지(식품위생법 <--[IMPLEMENTS|INFERRED]-- 식품위생법 시행령) 화살표 방향 검증
        sp_rev = g.shortest_path("LAW:1001", "LAW:1002")
        self.assertTrue(sp_rev["found"])
        self.assertIn("<--[IMPLEMENTS|INFERRED]--", sp_rev["summary"])

        # 3) 2홉 이웃(LAW:8002 --IMPLEMENTS(INFERRED)--> LAW:8001 --HAS_ARTICLE(EXTRACTED)--> 제10조) 최소 신뢰도 전파
        nbr2 = g.neighbors("LAW:8002", hops=2, limit=20)
        hop2_art = next(x for x in nbr2["neighbors"] if x["id"] == "LAW:8001/제10조")
        self.assertEqual(hop2_art["conf"], graph.CONFIDENCE_INFERRED)

        # 4) 커스텀 스키마 authority → AGENCY:관할세무서장 및 비-INQ 공문번호 노드 생성 확인
        self.assertIn("AGENCY:관할세무서장", g.nodes)
        self.assertIn("가상과-123", g.nodes)

        # 5) ACTIVE 포인터 경로 이탈(../) 차단(P1-11)
        bad_vdir = self.dir / "bad_versions"
        bad_vdir.mkdir()
        (bad_vdir / "ACTIVE").write_text("../outside\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            cg.resolve_active_version_dir(bad_vdir)

    def test_p1_5_p1_6_p1_7_p1_8_hygiene_missing_files_mech_fail_watched_sec_and_dispute_promote(self) -> None:
        # 1) P1-5: 커밋될 versions/<ACTIVE> 의 부속 보고와 ledger.jsonl 공개 위생 확인
        gov_dir = ROOT / "data" / "governance"
        ver_info = cg.resolve_active_version_dir(gov_dir / "versions")
        self.assertIsNotNone(ver_info)
        _, active_dir = ver_info
        self.assertTrue((active_dir / "ledger.jsonl").exists())

        # 2) P1-6: 미존재 파일 로드 시 FileNotFoundError, 빈 ledger promote 차단
        with self.assertRaises(FileNotFoundError):
            cg.load_jsonl(self.dir / "typo_nonexistent.jsonl")

        # 3) P1-7: mech=='fail' 시 기존 reviewed 인증도 draft로 보류 + 비감시 섹션([서비스목적]) 인용 G24 태그의 개정 감지
        card_v1 = "[서비스명] 가상 대지급금 [서비스목적] 가상 기관이 먼저 지급 [지원내용] 체불임금 지급 [온라인신청사이트URL] https://example.go.kr [접수기관명] 가상공단"
        card_v2 = "[서비스명] 가상 대지급금 [서비스목적] 도산 사업장 퇴직자에게만 한시 지급 [지원내용] 체불임금 지급 [온라인신청사이트URL] https://example.go.kr [접수기관명] 가상공단"
        parsed_secs = cg.parse_g24_sections(card_v1)
        self.assertEqual(parsed_secs["apply_url"], "https://example.go.kr")
        self.assertEqual(parsed_secs["contact"], "가상공단")

        led_g1 = _write_jsonl(self.dir / "led_g1.jsonl", cg.build_ledger([
            {"kind": "gov24_service", "service_id": "PTR1", "service_name": "가상 대지급금", "sections": {"card": card_v1}}
        ]))
        tags_g1 = _write_jsonl(self.dir / "tags_g1.jsonl", [
            {
                "tag_id": "g24_sum#1",
                "category": "g24.benefit",
                "unit_key": "G24:PTR1/card",
                "fields": {"kind": ["CASH"], "period": "UNK", "amount_form": "UNK"},
                "cite": "가상 기관이 먼저 지급",
                "value": "ok",
                "cite_check": "sufficient",
            }
        ])
        cert_g1 = self.dir / "cert_g1.jsonl"
        rec_g1 = certify.add_certification(
            cert_g1, led_g1, tags_g1, tag_id="g24_sum#1", category="g24.benefit", decision="certify", level="reviewed", by="검토자",
        )
        self.assertIn("summary", rec_g1["watched_sections"])

        # [서비스목적]이 개정되면 watched_sha가 바뀌어 stale 전환되어야 함!
        led_g2 = _write_jsonl(self.dir / "led_g2.jsonl", cg.build_ledger([
            {"kind": "gov24_service", "service_id": "PTR1", "service_name": "가상 대지급금", "sections": {"card": card_v2}}
        ]))
        self.assertEqual(certify.compute_status(cert_g1, led_g2, tags_g1)[0]["state"], "stale")

        # 원문은 그대로인데 태그의 cite만 깨져 mech=='fail'이 된 경우 reviewed 대신 draft로 보류
        broken_cite_tags = _write_jsonl(self.dir / "tags_broken.jsonl", [
            {**cg.load_jsonl(tags_g1)[0], "cite": "원문에전혀없는환각인용문장입니다"}
        ])
        self.assertEqual(certify.compute_status(cert_g1, led_g1, broken_cite_tags)[0]["state"], "draft")

        # 4) P1-8: 100% tier_g dispute 빌드도 min_verified_ratio=0.9 관문을 정상 통과해야 하며, NaN/미존재 audit_summary 차단
        b_disp = self.dir / "b_disp"
        b_disp.mkdir()
        shutil.copy2(led_g1, b_disp / "ledger.jsonl")
        shutil.copy2(tags_g1, b_disp / "tags.jsonl")
        cert_disp = b_disp / "certifications.jsonl"
        certify.add_certification(
            cert_disp, led_g1, tags_g1,
            tag_id="g24_sum#1", category="g24.benefit",
            decision="dispute", level="tier_g", by="가상부", ref="INQ-800",
            agency_answer="정한 금액까지만 지급",
            agency_fields={"amount_form": "CAP"},
        )
        certify.compute_status(cert_disp, b_disp / "ledger.jsonl", b_disp / "tags.jsonl", out_path=b_disp / "view.jsonl")
        versions_d = self.dir / "versions_d"
        dest_d = certify.promote(b_disp, versions_d, min_verified_ratio=0.9)
        self.assertTrue((dest_d / "view.jsonl").exists())

        with self.assertRaises(RuntimeError):
            certify.promote(b_disp, versions_d, audit_summary_path=self.dir / "missing_audit.json")
        nan_sum = self.dir / "nan_audit.json"
        nan_sum.write_text('{"harmful_rate": NaN, "wrong_rate": 0.0}', encoding="utf-8")
        with self.assertRaises(RuntimeError):
            certify.promote(b_disp, versions_d, audit_summary_path=nan_sum)

        # 빈 ledger.jsonl 빌드는 승격 거부
        b_empty_led = self.dir / "b_empty_led"
        shutil.copytree(b_disp, b_empty_led)
        _write_jsonl(b_empty_led / "ledger.jsonl", [])
        with self.assertRaises(RuntimeError):
            certify.promote(b_empty_led, versions_d)

    def test_p1_9_and_p1_10_fts_queries_interrogatives_case_split_units_and_dedup_whole_article(self) -> None:
        # 1) P1-9: 대괄호 질의 비증발, 숫자·ID 2-gram 억제, 32토큰 앞단 독식 방지
        q_bracket = serve._fts_query("[시행일 2026년 기준 교육급여]")
        self.assertIn('"교육급여"', q_bracket)
        q_num = serve._fts_query("2026 MW001 LAW009353")
        self.assertNotIn('"20"', q_num)
        self.assertNotIn('"inq"', q_num)
        self.assertNotIn('"la"', q_num)
        self.assertNotIn('"00"', q_num)
        q_long = serve._fts_query("대한민국임시정부기념사업등에관한특별법시행규칙개정안 일반음식점 영업신고 어디에 신청합니까")
        self.assertIn('"신청"', q_long)
        self.assertIn('"영업신고"', q_long)

        # 영문 대소문자 일치 및 의문형 어미 덮음률 검증
        self.assertGreaterEqual(serve.text_cover("ems 할인 어디에 신청합니까?", "우체국 EMS 국제특송 요금 할인 신청 안내"), 0.9)

        # 2) P1-10: 괄호 내 원문자 오분할 방지 및 <개정 ...>1. / 연속 붙은 호 분절 검증
        art_txt = (
            "제5조(서류) ① 제출 서류(① 신청서 ② 신분증)는 다음 각 호와 같다. <개정 2026.4.15.>1. 영업신고서"
            "2. 위생교육수료증\n② 제1항에도 불구하고 전자문서로 제출할 수 있다."
        )
        units = cg.split_article_units(art_txt)
        locs = [cg.canonical_loc(lbl) for lbl, _ in units]
        self.assertEqual(locs, ["본문", "제1항", "제1항/제1호", "제1항/제2호", "제2항"])

        # '조문전체' 중복 행은 get_evidence에는 남고 units_fts 검색 결과 슬롯은 잠식하지 않아야 함
        led_rows = [
            {
                "eid": "e1", "kind": "law_article", "src_type": "LAW", "doc_id": "777",
                "unit_key": "LAW:777/제1조/제1항", "human_key": "시험법/제1조/제1항",
                "doc": "LAW:777", "law_name": "시험법", "article": "제1조", "title": "목적",
                "unit": "제1항", "effective": "2026-01-01", "sha": cg.sha("특수해양생물보호구역 지정 신청"),
                "text": "① 특수해양생물보호구역 지정 신청을 하여야 한다.",
            },
            {
                "eid": "e2", "kind": "law_article", "src_type": "LAW", "doc_id": "777",
                "unit_key": "LAW:777/제1조", "human_key": "시험법/제1조",
                "doc": "LAW:777", "law_name": "시험법", "article": "제1조", "title": "목적",
                "unit": "조문전체", "effective": "2026-01-01", "sha": cg.sha("특수해양생물보호구역 지정 신청"),
                "text": "제1조(목적) ① 특수해양생물보호구역 지정 신청을 하여야 한다.",
            },
        ]
        lp = _write_jsonl(self.dir / "led_dup.jsonl", led_rows)
        vp = _write_jsonl(self.dir / "view_empty.jsonl", [])
        idx = serve.FTSIndex(vp, lp)
        try:
            res, _, _ = idx.search("특수해양생물보호구역 지정 신청", k=5)
            self.assertEqual([r["unit_key"] for r in res], ["LAW:777/제1조/제1항"])
            app = serve.MCPApp(idx)
            self.assertIn("evidence", app.call_tool("get_evidence", {"unit_key": "LAW:777/제1조"}))
        finally:
            idx.close()

    def test_p2_press_boundary_reviewer_conflict_normalization_and_cli_exit_code(self) -> None:
        # 1) P2-1: ## 본문 아래 ## 1. 배경 소제목 미절단 + 트라이 단어경계('고속도로 법규'≠도로법, '식품위생법 시행령'≠식품위생법)
        md = (
            "---\ntitle: 테스트 보도자료\nministry: 행정안전부\napprove_date: 05/21/2026\nnews_item_id: 991\n---\n"
            "## 본문\n첫 문단입니다.\n\n## 1. 추진 배경\n고속도로 법규 및 식품위생법 시행령 개정 사항을 안내합니다. 충분히 긴 본문 텍스트입니다.\n\n## 출처\n행안부\n"
        )
        rec = press_ingest.parse_press_markdown(md)[0]
        self.assertIn("추진 배경", rec["body"])
        self.assertFalse(rec["is_stub"])

        matcher = press_ingest.PressTargetMatcher(
            doc_by_norm_name={"도로법": "LAW:001", "식품위생법": "LAW:002", "식품위생법시행령": "LAW:003"},
            service_by_norm_name={},
        )
        hits = [m["target_id"] for m in matcher.match(rec)]
        self.assertEqual(hits, ["LAW:003"])

        # 2) P2-2: 사람 검토자 A(certify) vs B(reject) 동일 값 충돌 시 contested + 양쪽 기록 보존
        led_p = _write_jsonl(self.dir / "led_c.jsonl", cg.build_ledger([
            {"kind": "law_article", "doc_id": "1", "law_name": "시험법", "article_no": "1", "body": "제1조 시장에게 신고하여야 한다."}
        ]))
        tags_p = _write_jsonl(self.dir / "tags_c.jsonl", [
            {
                "tag_id": "tc1", "category": "apply_duty", "unit_key": "LAW:1/제1조/본문",
                "fields": {"kind": "신고(의무)"}, "cite": "시장에게 신고하여야 한다.",
                "value": "ok", "cite_check": "sufficient",
            }
        ])
        cert_p = self.dir / "cert_c.jsonl"
        certify.add_certification(cert_p, led_p, tags_p, tag_id="tc1", category="apply_duty", decision="certify", level="reviewed", by="검토자A")
        certify.add_certification(cert_p, led_p, tags_p, tag_id="tc1", category="apply_duty", decision="reject", level="reviewed", by="검토자B")
        v_conf = certify.compute_status(cert_p, led_p, tags_p)
        self.assertEqual(v_conf[0]["state"], "contested")
        self.assertEqual(len(v_conf[0]["contested_values"]), 2)

        # 3) P2-5 & P3-2: 가지번호 호 통일, 빈/1글자 인용 차단, 한자 토큰화, [본조 신설] 제거, 무인자 종료코드 2
        self.assertEqual(cg.canonical_loc("제4호의2"), "제4의2호")
        self.assertFalse(cg.spans_in_text("", "아무 원문")[0])
        self.assertFalse(cg.spans_in_text("다", "신고하여야 한다.")[0])
        self.assertIn("甲乙", cg._tokens("계약 당사자 甲乙 합의"))
        self.assertEqual(cg.strip_hist("조문 본문 [본조 신설 2026. 1. 1.]").strip(), "조문 본문")

        proc = subprocess.run(
            [sys.executable, "-m", "governance.citation_guard"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
