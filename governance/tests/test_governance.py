#!/usr/bin/env python3
"""공공행정온톨로지키트 거버넌스·검증·서빙 계층(v3) 종합 단위/통합 테스트.

치명 결함 6건 수정 및 회-1 우선 서빙을 모두 검증한다.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import DISCLAIMER, certify, citation_guard as cg, graph, press_ingest, serve  # noqa: E402

BANNED_TAG = "AI " + "\ud310\uc815"


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def _sample_articles() -> list[dict]:
    return [
        {
            "kind": "law_article",
            "law_name": "식품위생법",
            "law_level": "법률",
            "article_no": "37",
            "branch": "",
            "title": "영업허가 등",
            "effective_date": "20261008",
            "source_url": "https://www.law.go.kr/법령/식품위생법/제37조",
            "retrieved": "2026-12-14",
            "body": "제37조(영업허가 등) 영업 허가 및 신고 절차는 다음과 같다.",
            "paragraphs": [
                {
                    "no": "①",
                    "text": "① 제36조에 따른 영업을 하려는 자는 대통령령으로 정하는 바에 따라 식품의약품안전처장 또는 특별자치시장․특별자치도지사·시장·군수·구청장의 허가를 받아야 한다. <개정 2024. 1. 2.>",
                },
                {
                    "no": "④",
                    "text": "④ 제36조에 따른 영업 중 대통령령으로 정하는 영업을 하려는 자는 총리령으로 정하는 바에 따라 영업 종류별 또는 영업소별로 시장·군수·구청장에게 신고하여야 한다. [전문개정 2023. 5. 1.]",
                    "items": [
                        {
                            "no": "1",
                            "text": "1. 일반음식점 영업을 하려는 경우",
                            "subitems": [
                                {"no": "가", "text": "가. 영업장 면적이 100제곱미터 이상인 경우"},
                            ],
                        }
                    ],
                },
            ],
        },
        {
            "kind": "law_article",
            "law_name": "식품위생법",
            "law_level": "법률",
            "article_no": "39",
            "branch": "",
            "title": "영업 승계",
            "effective_date": "20261008",
            "source_url": "https://www.law.go.kr/법령/식품위생법/제39조",
            "retrieved": "2026-12-14",
            "body": "제39조(영업 승계) 영업자의 지위를 승계한 자는 1개월 이내에 그 사실을 신고하여야 한다.",
            "items": [
                {
                    "no": "1",
                    "text": "1. 영업을 양수한 자",
                    "subitems": [{"no": "가", "text": "가. 양도·양수 계약서를 갖춘 자"}],
                }
            ],
            "paragraphs": [],
        },
    ]


class TestBug1StandaloneAndCitationGuardV3(unittest.TestCase):
    """결함 1 수정 검증: ../law 누락 의존성 제거 + 근-1~4 기계 근거 대조 + from_mcp 파서 보강."""

    def test_standalone_cli_self_test_without_parent_law(self):
        with tempfile.TemporaryDirectory() as td:
            res = subprocess.run(
                [sys.executable, str(ROOT / "governance" / "citation_guard.py"), "--self-test"],
                cwd=td,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            self.assertIn("9/9", res.stdout)

    def test_from_mcp_preserves_top_items_subitems_and_body(self):
        mcp_resp = {
            "법령명": "건축법",
            "조문번호": "2",
            "제목": "정의",
            "시행일자": "20260101",
            "본문": "제2조(정의) 이 법에서 사용하는 용어의 뜻은 다음과 같다.",
            "호": [
                {
                    "호번호": "1",
                    "내용": "1. 대지란 공간정보의 구축 및 관리 등에 관한 법률에 따라 각 필지로 나눈 토지를 말한다.",
                    "목": [{"목번호": "가", "내용": "가. 둘 이상의 필지를 하나의 대지로 하는 토지"}],
                }
            ],
            "항": [
                {
                    "항번호": "②",
                    "내용": "② 제1항 외의 사항은 대통령령으로 정한다.",
                    "호": [
                        {
                            "호번호": "1",
                            "내용": "1. 건축물의 용도 분류",
                            "목": [{"목번호": "가", "내용": "가. 단독주택"}],
                        }
                    ],
                }
            ],
        }
        art = cg.convert_law_mcp(mcp_resp, level="법률", retrieved="2026-12-14")
        rows = cg.build_ledger([art])
        keys = {r["unit_key"] for r in rows}
        self.assertIn("건축법/제2조/본문", keys)
        self.assertIn("건축법/제2조/본문1호", keys)
        self.assertIn("건축법/제2조/본문1호가목", keys)
        self.assertIn("건축법/제2조/②", keys)
        self.assertIn("건축법/제2조/②1호", keys)
        self.assertIn("건축법/제2조/②1호가목", keys)

    def test_mech_rules_geun_1_to_4_and_edge_cases(self):
        led = cg.EvidenceLedger(cg.build_ledger(_sample_articles()))

        # 정상 통과: 개정 이력(<개정 ...>), U+2024(․), ⟦...⟧ 사이 공백 모두 허용
        r_pass = cg.check_record(
            led,
            {
                "tag_id": "식품위생법/제37조/①/1",
                "category": "apply_duty",
                "cite": "⟦영업을 하려는 자는⟧  ⟦특별자치시장·특별자치도지사·시장·군수·구청장의 허가를 받아야 한다.⟧",
            },
        )
        self.assertEqual(r_pass["mech"], "pass")
        self.assertFalse(r_pass["skip_llm_audit"])

        # 근-1: 장부에 없는 단위 → fail
        r_g1 = cg.check_record(
            led,
            {"tag_id": "식품위생법/제99조/①/1", "category": "apply_duty", "cite": "영업을 하려는 자는"},
        )
        self.assertEqual(r_g1["mech"], "fail")
        self.assertTrue(r_g1["skip_llm_audit"])
        self.assertTrue(any(i.startswith("근-1") for i in r_g1["issues"]))

        # 근-2: 원문에 없는 지어낸 인용 → fail
        r_g2 = cg.check_record(
            led,
            {"tag_id": "식품위생법/제37조/①/2", "category": "apply_duty", "cite": "행정안전부장관의 사전 승인을 받아야 한다"},
        )
        self.assertEqual(r_g2["mech"], "fail")
        self.assertTrue(any(i.startswith("근-2") for i in r_g2["issues"]))

        # 근-2: 무의미 짧은 생략(⟦영 … 다⟧) 차단 → fail
        r_short = cg.check_record(
            led,
            {"tag_id": "식품위생법/제37조/①/3", "category": "apply_duty", "cite": "영 … 다"},
        )
        self.assertEqual(r_short["mech"], "fail")

        # 근-3: 같은 조문의 다른 항에만 있음 → warn
        r_g3 = cg.check_record(
            led,
            {"tag_id": "식품위생법/제37조/④/1", "category": "apply_duty", "cite": "식품의약품안전처장 또는 특별자치시장"},
        )
        self.assertEqual(r_g3["mech"], "warn")
        self.assertTrue(any(i.startswith("근-3") for i in r_g3["issues"]))

        # 근-4: 다른 조문에만 있음 → warn
        r_g4 = cg.check_record(
            led,
            {"tag_id": "식품위생법/제37조/①/4", "category": "apply_duty", "cite": "영업자의 지위를 승계한 자는 1개월 이내에"},
        )
        self.assertEqual(r_g4["mech"], "warn")
        self.assertTrue(any(i.startswith("근-4") for i in r_g4["issues"]))

    def test_gov24_units_and_v2_guard_compatibility(self):
        svc = {
            "kind": "gov24_service",
            "service_id": "999000000112",
            "service_name": "아동수당 지급",
            "snapshot": "2026-12-09",
            "url": "https://www.gov.kr/portal/rcvfvrSvc/dtlEx/999000000112",
            "sections": {"지원내용": "만 8세 미만 아동에게 매월 10만원 현금 지급"},
        }
        led = cg.EvidenceLedger(cg.build_ledger([svc]))
        self.assertIn("G24:999000000112/지원내용", led.by_key)

        flags = cg.guard(
            "g24.benefit",
            {"kind": ["CASH"], "period": "MONTH", "amount_form": "FIXED", "desc": "매월 10만원 지급"},
            "매월 10만원 현금 지급",
            "만 8세 미만 아동에게 매월 10만원 현금 지급",
        )
        self.assertEqual(flags, [])

    def test_ledger_indexed_locate_performance(self):
        # 2,000개 단위에 대해 근-2 미매칭 200건 조회가 O(N) 정규식 반복 없이 0.5초 내 완료되는지 확인
        arts = [
            {
                "kind": "law_article",
                "law_name": f"시험법{i // 20}",
                "article_no": str((i % 20) + 1),
                "title": "규정",
                "body": f"제{(i % 20) + 1}조(규정) 항목 {i}에 따른 절차 신고 기한은 30일 이내로 한다.",
                "paragraphs": [],
            }
            for i in range(2000)
        ]
        led = cg.EvidenceLedger(cg.build_ledger(arts))
        u0 = led.rows[0]
        t0 = time.monotonic()
        for k in range(200):
            where, keys = led.locate(f"존재하지않는문구패턴{k}특수규정", u0)
            self.assertEqual(where, "missing")
            self.assertEqual(keys, [])
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.5, f"locate took too long: {elapsed:.3f}s")


class TestBugs2And3CertifyAndPromote(unittest.TestCase):
    """결함 2(조문 삭제 시 stale 누락) & 결함 3(tier_g certify 골드 증발) 및 운영 결함 수정 검증."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)
        self.ledger_path = _write_jsonl(self.dir / "ledger.jsonl", cg.build_ledger(_sample_articles()))
        self.cert_path = self.dir / "certifications.jsonl"
        self.tags_path = _write_jsonl(
            self.dir / "tags.jsonl",
            [
                {
                    "tag_id": "식품위생법/제37조/④/1",
                    "category": "apply_duty",
                    "fields": {"kind": "신고(의무)", "receiver": "시장·군수·구청장"},
                    "cite": "시장·군수·구청장에게 신고하여야 한다.",
                    "source": "식품위생법 제37조 ④",
                    "value": "ok",
                    "cite_check": "sufficient",
                },
                {
                    "tag_id": "식품위생법/제39조/본문/1",
                    "category": "apply_duty",
                    "fields": {"kind": "신고(의무)", "deadline": "1개월 이내"},
                    "cite": "영업자의 지위를 승계한 자는 1개월 이내에 그 사실을 신고하여야 한다.",
                    "source": "식품위생법 제39조 본문",
                    "value": "ok",
                    "cite_check": "sufficient",
                },
            ],
        )

    def tearDown(self):
        self.td.cleanup()

    def test_bug2_deleted_article_marks_reviewed_and_agency_rows_stale(self):
        # 1) 제37조 ④에 대해 tier_g dispute(회신 우선), 제39조 본문에 대해 reviewed 인증
        certify.add_certification(
            self.cert_path,
            self.ledger_path,
            self.tags_path,
            tag_id="식품위생법/제37조/④/1",
            category="apply_duty",
            decision="dispute",
            level="tier_g",
            by="가상부",
            ref="INQ-911",
            agency_answer="식품위생법 제37조 제4항 영업신고 접수기관은 특별자치시장 포함",
            agency_fields={"receiver": "특별자치시장·시장·군수·구청장"},
        )
        certify.add_certification(
            self.cert_path,
            self.ledger_path,
            self.tags_path,
            tag_id="식품위생법/제39조/본문/1",
            category="apply_duty",
            decision="certify",
            level="reviewed",
            by="검토자A",
        )

        # 삭제 전 상태 확인
        view_before = certify.compute_status(self.cert_path, self.ledger_path, self.tags_path)
        by_id_before = {r["tag_id"]: r for r in view_before}
        self.assertEqual(by_id_before["식품위생법/제37조/④/1"]["state"], "overridden")
        self.assertEqual(by_id_before["식품위생법/제37조/④/1~회신"]["state"], "certified_g")
        self.assertTrue(by_id_before["식품위생법/제37조/④/1~회신"]["certified"])
        self.assertEqual(by_id_before["식품위생법/제39조/본문/1"]["state"], "reviewed")
        self.assertTrue(by_id_before["식품위생법/제39조/본문/1"]["certified"])

        # 2) 두 조문이 모두 삭제된 새 장부(빈 장부)로 status 재계산
        deleted_ledger = _write_jsonl(self.dir / "ledger_deleted.jsonl", [])
        view_after = certify.compute_status(self.cert_path, deleted_ledger, self.tags_path)
        by_id_after = {r["tag_id"]: r for r in view_after}

        # 핵심 검증: 삭제된 조문에서 reviewed 줄과 ~회신 골드 줄은 stale(certified=False)로 강등되고,
        # 이미 기관 dispute로 부정된 원문 줄(overridden)은 stale로 역승격되지 않고 overridden 차단을 유지해야 한다(P0-1).
        self.assertEqual(by_id_after["식품위생법/제39조/본문/1"]["state"], "stale")
        self.assertFalse(by_id_after["식품위생법/제39조/본문/1"]["certified"])
        self.assertTrue(any("삭제" in w for w in by_id_after["식품위생법/제39조/본문/1"]["why"]))

        self.assertEqual(by_id_after["식품위생법/제37조/④/1"]["state"], "overridden")
        self.assertFalse(by_id_after["식품위생법/제37조/④/1"]["certified"])

        self.assertEqual(by_id_after["식품위생법/제37조/④/1~회신"]["state"], "stale")
        self.assertFalse(by_id_after["식품위생법/제37조/④/1~회신"]["certified"])

    def test_bug3_tier_g_certify_preserves_gold_on_rebuild_value_change_or_drop(self):
        # 1) 소관부처가 현재 값(시장·군수·구청장)을 tier_g + certify로 확정
        certify.add_certification(
            self.cert_path,
            self.ledger_path,
            self.tags_path,
            tag_id="식품위생법/제37조/④/1",
            category="apply_duty",
            decision="certify",
            level="tier_g",
            by="가상부",
            ref="INQ-922",
            agency_answer="영업신고는 시장·군수·구청장에게 제출",
        )

        # 2) 재빌드에서 원문은 그대로인데 LLM이 다른 값(시·도지사)을 뽑은 경우
        rebuilt_tags = _write_jsonl(
            self.dir / "tags_rebuilt.jsonl",
            [
                {
                    "tag_id": "식품위생법/제37조/④/1",
                    "category": "apply_duty",
                    "fields": {"kind": "신고(의무)", "receiver": "시·도지사"},
                    "cite": "시장·군수·구청장에게 신고하여야 한다.",
                    "source": "식품위생법 제37조 ④",
                    "value": "ok",
                    "cite_check": "sufficient",
                }
            ],
        )
        view = certify.compute_status(self.cert_path, self.ledger_path, rebuilt_tags)
        by_id = {r["tag_id"]: r for r in view}

        # 원래 줄은 overridden으로 밀리고, ~회신 골드 줄이 자동 생성되어 골드 값이 증발하지 않아야 한다!
        self.assertEqual(by_id["식품위생법/제37조/④/1"]["state"], "overridden")
        self.assertFalse(by_id["식품위생법/제37조/④/1"]["certified"])
        self.assertIn("식품위생법/제37조/④/1~회신", by_id)
        gold = by_id["식품위생법/제37조/④/1~회신"]
        self.assertEqual(gold["state"], "certified_g")
        self.assertTrue(gold["certified"])
        self.assertEqual(gold["fields"]["receiver"], "시장·군수·구청장")

        # 3) 재빌드에서 태그 자체가 누락되어도 ~회신 골드 줄로 복원
        empty_tags = _write_jsonl(self.dir / "tags_empty.jsonl", [])
        view_drop = certify.compute_status(self.cert_path, self.ledger_path, empty_tags)
        self.assertEqual(len(view_drop), 1)
        self.assertEqual(view_drop[0]["tag_id"], "식품위생법/제37조/④/1~회신")
        self.assertEqual(view_drop[0]["state"], "certified_g")
        self.assertEqual(view_drop[0]["fields"]["receiver"], "시장·군수·구청장")

    def test_human_conflict_contested_and_rejected_stays_rejected(self):
        # 서로 다른 사람 판정자가 다른 값을 certify → contested 보존
        certify.add_certification(
            self.cert_path, self.ledger_path, self.tags_path,
            tag_id="식품위생법/제39조/본문/1", category="apply_duty",
            decision="certify", level="reviewed", by="판정자A",
        )
        tags_v2 = _write_jsonl(
            self.dir / "tags_v2.jsonl",
            [
                {
                    "tag_id": "식품위생법/제39조/본문/1",
                    "category": "apply_duty",
                    "fields": {"kind": "신고(의무)", "deadline": "30일 이내"},
                    "cite": "영업자의 지위를 승계한 자는 1개월 이내에 그 사실을 신고하여야 한다.",
                    "source": "식품위생법 제39조 본문",
                    "value": "ok",
                    "cite_check": "sufficient",
                }
            ],
        )
        certify.add_certification(
            self.cert_path, self.ledger_path, tags_v2,
            tag_id="식품위생법/제39조/본문/1", category="apply_duty",
            decision="certify", level="reviewed", by="판정자B",
        )
        view_c = certify.compute_status(self.cert_path, self.ledger_path, tags_v2)
        self.assertEqual(view_c[0]["state"], "contested")

        # rejected는 원문이 개정돼도 stale로 승격되지 않고 rejected 유지
        cert2 = self.dir / "cert2.jsonl"
        certify.add_certification(
            cert2, self.ledger_path, self.tags_path,
            tag_id="식품위생법/제39조/본문/1", category="apply_duty",
            decision="reject", level="reviewed", by="검토자A",
        )
        amended_arts = _sample_articles()
        amended_arts[1]["body"] = "제39조(영업 승계) 영업자의 지위를 승계한 자는 14일 이내에 그 사실을 신고하여야 한다."
        amended_ledger = _write_jsonl(self.dir / "ledger_amended.jsonl", cg.build_ledger(amended_arts))
        view_r = certify.compute_status(cert2, amended_ledger, self.tags_path)
        by_id = {r["tag_id"]: r for r in view_r}
        self.assertEqual(by_id["식품위생법/제39조/본문/1"]["state"], "rejected")

    def test_category_disambiguation_and_agency_fields_validation(self):
        dup_tags = _write_jsonl(
            self.dir / "dup_tags.jsonl",
            [
                {"tag_id": "식품위생법/제39조/본문/1", "category": "apply_duty", "fields": {"k": "a"}, "cite": "승계"},
                {"tag_id": "식품위생법/제39조/본문/1", "category": "penalty", "fields": {"k": "b"}, "cite": "승계"},
            ],
        )
        with self.assertRaises(ValueError):
            certify.add_certification(
                self.cert_path, self.ledger_path, dup_tags,
                tag_id="식품위생법/제39조/본문/1", decision="certify", level="reviewed", by="검토자",
            )
        with self.assertRaises(ValueError):
            certify.add_certification(
                self.cert_path, self.ledger_path, self.tags_path,
                tag_id="식품위생법/제39조/본문/1", category="apply_duty",
                decision="dispute", level="tier_g", by="기관", agency_fields='["not-a-dict"]',
            )

    def test_promote_gates_and_atomic_active_switch(self):
        versions = self.dir / "versions"

        # 1) 100% draft 빌드는 승격 거부
        b_draft = self.dir / "build_draft"
        b_draft.mkdir()
        _write_jsonl(
            b_draft / "view.jsonl",
            [{"tag_id": "t1", "mech": "pass", "state": "draft", "certified": False}],
        )
        with self.assertRaises(RuntimeError):
            certify.promote(b_draft, versions)

        # 2) 기계 대조 실패율 초과 시 승격 거부
        b_fail = self.dir / "build_fail"
        b_fail.mkdir()
        _write_jsonl(
            b_fail / "view.jsonl",
            [
                {"tag_id": "t1", "mech": "pass", "state": "checked", "certified": False},
                {"tag_id": "t2", "mech": "fail", "state": "draft", "certified": False},
            ],
        )
        with self.assertRaises(RuntimeError):
            certify.promote(b_fail, versions, max_fail=0.05)

        # 3) audit_summary 해악 비율 초과 시 승격 거부
        b_harm = self.dir / "build_harm"
        b_harm.mkdir()
        _write_jsonl(
            b_harm / "view.jsonl",
            [{"tag_id": "t1", "mech": "pass", "state": "checked", "certified": False}],
        )
        (b_harm / "audit_summary.json").write_text(json.dumps({"harmful_rate": 0.12, "wrong_rate": 0.15}), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            certify.promote(b_harm, versions)

        # 3) 정상 빌드는 같은 초 안에 연속 2회 승격해도 충돌 없이 원자적 전환 성공
        b_ok = self.dir / "build_ok"
        b_ok.mkdir()
        _write_jsonl(b_ok / "ledger.jsonl", cg.build_ledger(_sample_articles()))
        _write_jsonl(
            b_ok / "view.jsonl",
            [{"tag_id": "t1", "mech": "pass", "state": "checked", "certified": False}],
        )
        d1 = certify.promote(b_ok, versions)
        d2 = certify.promote(b_ok, versions)
        self.assertNotEqual(d1.name, d2.name)
        self.assertNotIn(" ", d1.name)
        self.assertEqual((versions / "ACTIVE").read_text(encoding="utf-8").strip(), d2.name)


class TestBugs4And5And6ServeFTS5AndMCP(unittest.TestCase):
    """결함 4(MCP 전역 issued 오염), 결함 5(rejected 노출 차단), 결함 6(SQLite FTS5 + 회-1 우선 + check_answerable)."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)
        self.ledger_rows = cg.build_ledger(_sample_articles())
        self.ledger_path = _write_jsonl(self.dir / "ledger.jsonl", self.ledger_rows)
        self.cert_path = self.dir / "certifications.jsonl"
        self.tags_path = _write_jsonl(
            self.dir / "tags.jsonl",
            [
                {
                    "tag_id": "식품위생법/제37조/④/1",
                    "category": "apply_duty",
                    "fields": {"kind": "신고(의무)", "receiver": "시장·군수·구청장", "target": "일반음식점 영업신고"},
                    "cite": "영업 종류별 또는 영업소별로 시장·군수·구청장에게 신고하여야 한다.",
                    "source": "식품위생법 제37조 ④",
                    "value": "ok",
                    "cite_check": "sufficient",
                },
                {
                    "tag_id": "식품위생법/제39조/본문/1",
                    "category": "apply_duty",
                    "fields": {"kind": "신고(의무)", "deadline": "1개월 이내", "target": "영업 승계 신고"},
                    "cite": "영업자의 지위를 승계한 자는 1개월 이내에 그 사실을 신고하여야 한다.",
                    "source": "식품위생법 제39조 본문",
                    "value": "ok",
                    "cite_check": "sufficient",
                },
                {
                    "tag_id": "식품위생법/제37조/①/9",
                    "category": "apply_duty",
                    "fields": {"kind": "허가(오류)", "receiver": "우주청장", "target": "비밀허가금지항목"},
                    "cite": "영업을 하려는 자는 허가를 받아야 한다.",
                    "source": "식품위생법 제37조 ①",
                    "value": "ok",
                    "cite_check": "sufficient",
                },
            ],
        )

        # 회-1: 제37조 ④에 대해 소관부처 회신(tier_g dispute) 기록
        certify.add_certification(
            self.cert_path, self.ledger_path, self.tags_path,
            tag_id="식품위생법/제37조/④/1", category="apply_duty",
            decision="dispute", level="tier_g", by="가상부", ref="INQ-900",
            agency_answer="일반음식점 영업신고는 특별자치시장 또는 시장·군수·구청장에게 온라인·방문 신고 가능",
            agency_fields={"receiver": "특별자치시장·시장·군수·구청장"},
        )
        # 기각(rejected): 비밀허가금지항목
        certify.add_certification(
            self.cert_path, self.ledger_path, self.tags_path,
            tag_id="식품위생법/제37조/①/9", category="apply_duty",
            decision="reject", level="reviewed", by="검토자A", note="잘못된 기관 추출",
        )
        self.view_path = self.dir / "view.jsonl"
        certify.compute_status(self.cert_path, self.ledger_path, self.tags_path, out_path=self.view_path)

    def tearDown(self):
        self.td.cleanup()

    def test_bug5_rejected_blocked_from_index_search_answerable_and_citations(self):
        idx = serve.FTSIndex(self.view_path, self.ledger_path)
        try:
            # 1) 색인 자체에 rejected가 없어야 함
            self.assertTrue(all(r["state"] != "rejected" for r in idx.view))
            # 2) rejected 고유 키워드로 검색해도 노출되지 않음
            res, _, _ = idx.search("비밀허가금지항목 우주청장", k=10)
            self.assertFalse(any(r.get("tag_id") == "식품위생법/제37조/①/9" for r in res))
            self.assertFalse(any(r.get("state") == "rejected" for r in res))
            # 3) check_answerable도 rejected를 근거로 삼지 않음
            ans = idx.check_answerable("비밀허가금지항목 우주청장")
            self.assertEqual(ans["code"], "unanswerable")
            # 4) check_citations에 rejected 근거가 직접 들어가도 ok=False 차단
            rep = serve.check_citations(
                "우주청장 허가가 필요하다 [e1].",
                {"e1": {"state": "rejected", "cite": "우주청장 허가", "fields": {"receiver": "우주청장"}}},
            )
            self.assertFalse(rep[0]["ok"])
            self.assertTrue(any("기각" in iss for iss in rep[0]["issues"]))
        finally:
            idx.close()

    def test_bug6_sqlite_fts5_hoi1_priority_and_check_answerable(self):
        idx = serve.FTSIndex(self.view_path, self.ledger_path)
        try:
            # SQLite FTS5 가상 테이블 실제 생성 검증
            cur = idx.conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name LIKE '%_fts'")
            tables = {row[0]: row[1] for row in cur.fetchall()}
            self.assertIn("tags_fts", tables)
            self.assertIn("units_fts", tables)
            self.assertIn("fts5", tables["tags_fts"].lower())

            # 회-1 우선 서빙 검증: 일반음식점 영업신고 질의 시 ~회신(certified_g)이 overridden보다 먼저 반환
            res, issued, _ = idx.search("일반음식점 영업신고 시장 군수 구청장", k=8)
            tag_res = [r for r in res if r["kind"] == "tag"]
            self.assertTrue(tag_res)
            self.assertEqual(tag_res[0]["tag_id"], "식품위생법/제37조/④/1~회신")
            self.assertEqual(tag_res[0]["state"], "certified_g")
            self.assertTrue(tag_res[0]["certified"])

            # overridden보다 certified_g가 앞 순위인지 확인
            idx_gold = next(i for i, r in enumerate(res) if r.get("tag_id") == "식품위생법/제37조/④/1~회신")
            ov_indices = [i for i, r in enumerate(res) if r.get("tag_id") == "식품위생법/제37조/④/1"]
            if ov_indices:
                self.assertLess(idx_gold, ov_indices[0])

            # check_answerable 검증
            ca_cert = idx.check_answerable("일반음식점 영업신고 시장 군수 구청장")
            self.assertEqual(ca_cert["code"], "answerable_certified")
            self.assertEqual(ca_cert["best_state"], "certified_g")

            ca_checked = idx.check_answerable("영업 승계 신고 1개월 이내")
            self.assertEqual(ca_checked["code"], "answerable_checked")
            self.assertEqual(ca_checked["best_state"], "checked")

            ca_none = idx.check_answerable("우주선 발사 면허 수수료")
            self.assertEqual(ca_none["code"], "unanswerable")

            # 회-1 인용 검사: ~회신 인용은 통과, overridden 인용은 오류
            gold_ref = res[idx_gold]["ref"]
            rep_gold = serve.check_citations(
                f"2026. 10. 8. 기준 1. 일반음식점 영업신고는 특별자치시장 또는 시장·군수·구청장에게 신고한다 [{gold_ref}].",
                issued,
            )
            self.assertEqual(len(rep_gold), 1)  # 날짜/번호 마침표로 쪼개지지 않아야 함!
            self.assertTrue(rep_gold[0]["ok"], msg=rep_gold)

            if ov_indices:
                ov_ref = res[ov_indices[0]]["ref"]
                rep_ov = serve.check_citations(
                    f"일반음식점 영업신고는 시장·군수·구청장에게 신고한다 [{ov_ref}].",
                    issued,
                )
                self.assertFalse(rep_ov[0]["ok"])
                self.assertTrue(any("회-1" in iss for iss in rep_ov[0]["issues"]))
        finally:
            idx.close()

    def test_bug4_mcp_session_and_multi_search_issued_isolation(self):
        log_path = self.dir / "mcp_queries.jsonl"
        idx = serve.FTSIndex(self.view_path, self.ledger_path)
        try:
            app = serve.MCPApp(idx, log_path=log_path)

            # 세션 A: 1차 검색(영업신고) → e1..eN, 2차 검색(영업 승계) → 단조 증가 e(N+1)..eM
            s1 = app.call_tool("search", {"query": "일반음식점 영업신고", "k": 3, "session_id": "sess-A"})
            s2 = app.call_tool("search", {"query": "영업 승계 1개월", "k": 3, "session_id": "sess-A"})
            self.assertNotEqual(s1["query_id"], s2["query_id"])
            ref1 = s1["results"][0]["ref"]
            ref2 = s2["results"][0]["ref"]
            self.assertNotEqual(ref1, ref2)

            # 핵심 검증 1: 2차 검색 뒤에도 세션 A에서 1차 검색의 [e1] 인용이 무효화되지 않음!
            c_both = app.call_tool(
                "check_citations",
                {
                    "answer": f"일반음식점 영업신고는 특별자치시장 또는 시장·군수·구청장에게 한다 [{ref1}]. 영업 승계는 1개월 이내 신고한다 [{ref2}].",
                    "session_id": "sess-A",
                },
            )
            self.assertTrue(c_both["ok"], msg=c_both)

            # 핵심 검증 2: query_id를 지정하면 해당 질의 발급분만 엄격 인정
            c_strict = app.call_tool(
                "check_citations",
                {
                    "answer": f"영업 승계는 1개월 이내 신고한다 [{ref2}].",
                    "session_id": "sess-A",
                    "query_id": s1["query_id"],
                },
            )
            self.assertFalse(c_strict["ok"])
            self.assertTrue(any("발급되지 않은 ID" in iss for iss in c_strict["report"][0]["issues"]))

            # 핵심 검증 3: 다른 세션(sess-B)의 검색이 sess-A를 오염시키지 않으며 교차 인용 불가
            s_other = app.call_tool("search", {"query": "영업 승계", "k": 2, "session_id": "sess-B"})
            self.assertEqual(s_other["results"][0]["ref"], "e1")  # sess-B는 독립 카운터
            c_cross = app.call_tool(
                "check_citations",
                {
                    "answer": f"영업 승계는 1개월 이내 신고한다 [{ref2}].",
                    "session_id": "sess-B",
                },
            )
            self.assertFalse(c_cross["ok"])

            # MCP 모드 --log 기록 확인
            log_lines = cg.load_jsonl(log_path)
            self.assertEqual(len(log_lines), 3)
            self.assertEqual(log_lines[0]["session_id"], "sess-A")
            self.assertEqual(log_lines[2]["session_id"], "sess-B")
        finally:
            idx.close()

    def test_active_hot_reload_and_stdio_mcp_roundtrip(self):
        versions = self.dir / "versions"
        b1 = self.dir / "b1"
        b1.mkdir()
        _write_jsonl(b1 / "ledger.jsonl", self.ledger_rows)
        _write_jsonl(b1 / "view.jsonl", cg.load_jsonl(self.view_path))
        certify.promote(b1, versions)

        idx = serve.FTSIndex(versions_dir=versions)
        try:
            r1, _, _ = idx.search("양자컴퓨터지원특례", k=5)
            self.assertEqual(r1, [])

            # v2 승격 → 핫리로드로 새 항목 즉시 검색됨
            b2 = self.dir / "b2"
            b2.mkdir()
            _write_jsonl(b2 / "ledger.jsonl", self.ledger_rows)
            v2_rows = cg.load_jsonl(self.view_path) + [
                {
                    "tag_id": "식품위생법/제39조/본문/2",
                    "identity": "apply_duty::식품위생법/제39조/본문/2",
                    "category": "apply_duty",
                    "fields": {"target": "양자컴퓨터지원특례"},
                    "cite": "영업자의 지위를 승계한 자는 1개월 이내에 그 사실을 신고하여야 한다.",
                    "source": "식품위생법 제39조 본문",
                    "mech": "pass",
                    "state": "checked",
                    "certified": False,
                    "why": [],
                    "unit_key": "식품위생법/제39조/본문",
                }
            ]
            _write_jsonl(b2 / "view.jsonl", v2_rows)
            certify.promote(b2, versions)

            r2, _, _ = idx.search("양자컴퓨터지원특례", k=5)
            self.assertTrue(r2)
            self.assertEqual(r2[0].get("tag_id"), "식품위생법/제39조/본문/2")
        finally:
            idx.close()

        # 실제 stdio JSON-RPC MCP 서버 왕복 시험
        log_file = self.dir / "stdio_queries.jsonl"
        proc = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "governance" / "serve.py"),
                "mcp",
                "--versions",
                str(versions),
                "--log",
                str(log_file),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            def rpc(mid: int, method: str, params: dict) -> dict:
                assert proc.stdin and proc.stdout
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            init = rpc(1, "initialize", {"protocolVersion": "2025-03-26"})
            self.assertTrue(init["result"]["instructions"].startswith(DISCLAIMER))
            tools = rpc(2, "tools/list", {})["result"]["tools"]
            self.assertEqual(
                {t["name"] for t in tools},
                {
                    "search",
                    "check_answerable",
                    "get_evidence",
                    "check_citations",
                    "graph_neighbors",
                    "graph_shortest_path",
                    "graph_god_nodes",
                    "search_press_context",
                    "get_press_context",
                    "search_digests",
                    "get_digest",
                    "find_articles",
                    "grep_articles",
                    "read_articles",
                    "search_replies",
                    "search_4tier",
                    "search_interp",
                    "lookup_interp_by_law",
                    "canonical_status",
                },
            )

            call = rpc(3, "tools/call", {"name": "search", "arguments": {"query": "일반음식점 영업신고", "k": 500}})
            payload = json.loads(call["result"]["content"][0]["text"])
            self.assertEqual(payload["disclaimer"], DISCLAIMER)
            self.assertNotIn(BANNED_TAG, json.dumps(payload, ensure_ascii=False))
            self.assertLessEqual(len(payload["results"]), serve.MAX_K)
            self.assertEqual(payload["results"][0]["state"], "certified_g")
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            proc.wait(timeout=5)
        self.assertTrue(log_file.exists())


class TestV15KeySchemaAndPendingAgencyReply(unittest.TestCase):
    """판정 기준 v1.5 동결, Key Schema v1.0 3계층 불변 키, pending_agency_reply 및 실데이터 FTS5 검증."""

    def test_key_schema_v1_canonical_keys_and_v15_cues(self):
        self.assertEqual(cg.canonical_loc("③"), "제3항")
        self.assertEqual(cg.canonical_loc("⑫ 1호"), "제12항/제1호")
        self.assertEqual(cg.canonical_loc("본문 1호 가목"), "제1호/가목")
        self.assertEqual(cg.make_unit_key("LAW", "001592", "제37조", "③"), "LAW:001592/제37조/제3항")
        self.assertEqual(cg.make_unit_key("ORDIN", "2242480", "제6조", "①"), "ORDIN:2242480/제6조/제1항")
        self.assertEqual(cg.make_unit_key("G24", "999000000001", loc="card"), "G24:999000000001/card")

        # v1.5 확정 규칙: 의-5(공고·고시·열람=통지), 혜-4(OTHER_CYCLE)
        self.assertEqual(cg.field_support("apply_duty", {"kind": "통지"}, "관보에 공고하고 주민 열람에 부쳐야 한다."), [])
        self.assertEqual(cg.field_support("g24.benefit", {"period": "OTHER_CYCLE"}, "격년제로 일시금 지급"), [])

        # doc_id 부여 시 불변 unit_key + human_key 동시 생성 및 양쪽 조회 지원
        art = dict(_sample_articles()[0], doc_id="001592", src_type="LAW", mst="289579")
        led = cg.EvidenceLedger(cg.build_ledger([art]))
        self.assertIn("LAW:001592/제37조/제4항", led.by_key)
        self.assertIsNotNone(led.unit_for_tag("", unit_key="식품위생법/제37조/제4항"))

    def test_pending_agency_reply_lifecycle_and_serving(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            art = dict(_sample_articles()[0], doc_id="001592", src_type="LAW")
            ledger_path = _write_jsonl(d / "ledger.jsonl", cg.build_ledger([art]))
            tags_path = _write_jsonl(
                d / "tags.jsonl",
                [
                    {
                        "tag_id": "gold#1",
                        "identity": "apply_duty::LAW:001592/제37조/제4항::S1.신고의무",
                        "category": "apply_duty",
                        "unit_key": "LAW:001592/제37조/제4항",
                        "fields": {"kind": "신고(의무)", "receiver": "시장·군수·구청장"},
                        "cite": "시장·군수·구청장에게 신고하여야 한다.",
                        "source": "식품위생법 제37조 제4항",
                        "value": "ok",
                        "cite_check": "sufficient",
                    }
                ],
            )
            cert_path = d / "certifications.jsonl"
            # 1) 골드 reviewed 인증
            certify.add_certification(
                cert_path, ledger_path, tags_path,
                tag_id="gold#1", category="apply_duty", decision="certify", level="reviewed", by="검토자",
            )
            led_rows = cg.load_jsonl(ledger_path)
            sha_p1 = next(r["sha"] for r in led_rows if r["unit_key"] == "LAW:001592/제37조/제1항")
            # 2) 태그 없는 민원 1건을 pending_agency_reply로 등록
            certify.append_cert_record(
                cert_path,
                {
                    "identity": "apply_duty::LAW:001592/제37조/제1항::INQ-777",
                    "tag_id": "INQ-777",
                    "category": "apply_duty",
                    "decision": "pending_agency_reply",
                    "level": "tier_g",
                    "status": "pending_agency_reply",
                    "by": "가상부",
                    "ref": "INQ-777",
                    "fields": {"question_summary": "대통령령 위임 식품 영업허가 예외 기준 확인"},
                    "cite": "영업을 하려는 자는 대통령령으로 정하는 바에 따라 영업 종류별 허가를 받아야 한다.",
                    "unit_key": "LAW:001592/제37조/제1항",
                    "unit_sha": sha_p1,
                    "at": "2026-12-14T00:00:00+09:00",
                },
            )
            view_path = d / "view.jsonl"
            view = certify.compute_status(cert_path, ledger_path, tags_path, out_path=view_path)
            by_tid = {r["tag_id"]: r for r in view}

            # pending_agency_reply는 절대 certified_g(~회신)로 오승격되지 않아야 함
            self.assertEqual(by_tid["gold#1"]["state"], "reviewed")
            self.assertEqual(by_tid["INQ-777"]["state"], "pending_agency_reply")
            self.assertFalse(by_tid["INQ-777"]["certified"])
            self.assertNotIn("INQ-777~회신", by_tid)

            # FTS5 서빙 및 check_answerable 검증
            idx = serve.FTSIndex(view_path, ledger_path)
            try:
                ca_pend = idx.check_answerable("영업허가 예외 기준 확인")
                self.assertEqual(ca_pend["code"], "pending_agency_reply")
                res, issued, _ = idx.search("영업허가 예외 기준 확인", k=5)
                pref = next(r["ref"] for r in res if r.get("tag_id") == "INQ-777")
                cit = serve.check_citations(f"영업허가 예외 기준은 회신 대기 중입니다 [{pref}].", issued)
                self.assertFalse(cit[0]["ok"])
                self.assertTrue(any("인증·검증 전" in iss for iss in cit[0]["issues"]))
            finally:
                idx.close()

            # 3) 회신(tier_g dispute)이 도착하면 pending 줄 대신 ~회신(certified_g)으로 전환
            certify.append_cert_record(
                cert_path,
                {
                    "identity": "apply_duty::LAW:001592/제37조/제1항::INQ-777",
                    "tag_id": "INQ-777",
                    "category": "apply_duty",
                    "decision": "dispute",
                    "level": "tier_g",
                    "by": "가상부",
                    "ref": "INQ-777",
                    "fields": {"question_summary": "대통령령 위임 식품 영업허가 예외 기준 확인"},
                    "agency_fields": {"exception": "소규모 즉석판매제조업 예외"},
                    "agency_answer": "소규모 즉석판매제조업은 신고 대상임(INQ-777)",
                    "cite": "영업을 하려는 자는 대통령령으로 정하는 바에 따라 영업 종류별 허가를 받아야 한다.",
                    "unit_key": "LAW:001592/제37조/제1항",
                    "unit_sha": sha_p1,
                    "at": "2026-12-20T10:00:00+09:00",
                },
            )
            view2 = certify.compute_status(cert_path, ledger_path, tags_path, out_path=view_path)
            by_tid2 = {r["tag_id"]: r for r in view2}
            self.assertIn("INQ-777~회신", by_tid2)
            self.assertEqual(by_tid2["INQ-777~회신"]["state"], "certified_g")
            self.assertTrue(by_tid2["INQ-777~회신"]["certified"])
            self.assertNotIn("INQ-777", by_tid2)


class TestAuditReportP0AndP1Regressions(unittest.TestCase):
    """감사 보고서(governance_v3_audit_report.md) P0 4건 + P1 6건 재현 회귀 테스트."""

    def test_p0_1_stale_not_reverse_promoted_and_overridden_never_resurrected(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            arts = [
                dict(_sample_articles()[0], src_type="LAW", doc_id="001592"),
                dict(_sample_articles()[1], src_type="LAW", doc_id="001592"),
            ]
            ledger_path = _write_jsonl(d / "ledger.jsonl", cg.build_ledger(arts))
            tags_path = _write_jsonl(
                d / "tags.jsonl",
                [
                    {
                        "tag_id": "t_disp",
                        "identity": "apply_duty::LAW:001592/제37조/제4항::S1.신고의무",
                        "category": "apply_duty",
                        "unit_key": "LAW:001592/제37조/제4항",
                        "fields": {"kind": "신고(의무)", "receiver": "오답시장단독"},
                        "cite": "시장·군수·구청장에게 신고하여야 한다.",
                        "source": "식품위생법 제37조 제4항",
                        "value": "ok",
                        "cite_check": "sufficient",
                    },
                    {
                        "tag_id": "t_cert",
                        "identity": "apply_duty::LAW:001592/제39조/본문::S1.신고의무",
                        "category": "apply_duty",
                        "unit_key": "LAW:001592/제39조/본문",
                        "fields": {"kind": "신고(의무)", "deadline": "1개월 이내"},
                        "cite": "영업자의 지위를 승계한 자는 1개월 이내에 그 사실을 신고하여야 한다.",
                        "source": "식품위생법 제39조 본문",
                        "value": "ok",
                        "cite_check": "sufficient",
                    },
                    {
                        "tag_id": "t_rej",
                        "identity": "apply_duty::LAW:001592/제37조/제1항::S1.신청임의",
                        "category": "apply_duty",
                        "unit_key": "LAW:001592/제37조/제1항",
                        "fields": {"kind": "신청(임의)", "receiver": "기각기관"},
                        "cite": "허가를 받아야 한다.",
                        "source": "식품위생법 제37조 제1항",
                        "value": "ok",
                        "cite_check": "sufficient",
                    },
                ],
            )
            cert_path = d / "certifications.jsonl"
            certify.add_certification(
                cert_path, ledger_path, tags_path,
                tag_id="t_disp", category="apply_duty", decision="dispute", level="tier_g",
                by="가상부", ref="INQ-911", agency_answer="정답은 특별자치시장 포함",
                agency_fields={"receiver": "특별자치시장·시장·군수·구청장"},
            )
            certify.add_certification(
                cert_path, ledger_path, tags_path,
                tag_id="t_cert", category="apply_duty", decision="certify", level="tier_g",
                by="가상부", ref="INQ-912", agency_answer="1개월 이내 맞음",
            )
            certify.add_certification(
                cert_path, ledger_path, tags_path,
                tag_id="t_rej", category="apply_duty", decision="reject", level="tier_g",
                by="가상부", ref="INQ-913", agency_answer="기각",
            )
            inq_path = _write_jsonl(
                d / "inquiries.jsonl",
                [
                    {"inq_id": "INQ-911", "status": "answered", "agency_name": "가상부", "primary_unit_key": "LAW:001592/제37조/제4항", "target_units": ["LAW:001592/제37조/제4항"]},
                    {"inq_id": "INQ-912", "status": "answered", "agency_name": "가상부", "primary_unit_key": "LAW:001592/제39조/본문", "target_units": ["LAW:001592/제39조/본문"]},
                    {"inq_id": "INQ-913", "status": "answered", "agency_name": "가상부", "primary_unit_key": "LAW:001592/제37조/제1항", "target_units": ["LAW:001592/제37조/제1항"]},
                ],
            )

            # 제37조 제4항은 원문 개정(sha 변경), 제39조는 장부에서 완전 삭제!
            amended_art0 = dict(arts[0])
            amended_art0["paragraphs"] = [
                arts[0]["paragraphs"][0],
                {
                    "no": "④",
                    "text": "④ 제36조에 따른 영업은 도지사에게 사전 등록하여야 한다.",
                    "items": [],
                },
            ]
            new_ledger_path = _write_jsonl(d / "ledger_v2.jsonl", cg.build_ledger([amended_art0]))
            view_v2_path = d / "view_v2.jsonl"
            view_v2 = certify.compute_status(cert_path, new_ledger_path, tags_path, out_path=view_v2_path)
            by_tid = {r["tag_id"]: r for r in view_v2}

            # 1) dispute로 밀린 오답 원문 줄은 개정 뒤에도 overridden 유지(~회신만 stale 강등)
            self.assertEqual(by_tid["t_disp"]["state"], "overridden")
            self.assertFalse(by_tid["t_disp"]["certified"])
            self.assertEqual(by_tid["t_disp~회신"]["state"], "stale")
            self.assertFalse(by_tid["t_disp~회신"]["certified"])
            self.assertEqual(by_tid["t_cert"]["state"], "stale")
            self.assertEqual(by_tid["t_rej"]["state"], "rejected")

            # 2) 그래프 구축 시: 오답 기관(오답시장단독) 미부활, 삭제 단위(제39조/본문) 미부활, stale/reject 민원 CERTIFIED 역승격 차단
            g = graph.KnowledgeGraph.from_governance_dir(
                view_path=view_v2_path,
                ledger_path=new_ledger_path,
                cert_path=cert_path,
                inquiries_path=inq_path,
            )
            self.assertNotIn("AGENCY:오답시장단독", g.nodes)
            self.assertNotIn("LAW:001592/제39조/본문", g.nodes)
            self.assertNotIn("INQ-913", g.nodes)
            for e in g.edges.values():
                self.assertNotEqual(e["confidence"], graph.CONFIDENCE_CERTIFIED, msg=f"stale edge promoted: {e}")

            # 3) tier_g reject 이후 새 값으로 재추출된 태그는 개정 원문에서도 stale이 아니라 신규 평가(checked)되며 그래프에도 적재됨
            rebuilt_tags = _write_jsonl(
                d / "tags_v3.jsonl",
                [
                    {
                        "tag_id": "t_rej",
                        "identity": "apply_duty::LAW:001592/제37조/제1항::S1.신청임의",
                        "category": "apply_duty",
                        "unit_key": "LAW:001592/제37조/제1항",
                        "fields": {"kind": "신청(임의)", "receiver": "식품의약품안전처장"},
                        "cite": "식품의약품안전처장",
                        "source": "식품위생법 제37조 제1항",
                        "value": "ok",
                        "cite_check": "sufficient",
                    }
                ],
            )
            amended_art0_p1 = dict(amended_art0)
            amended_art0_p1["paragraphs"] = [
                {"no": "①", "text": "① 영업을 하려는 자는 식품의약품안전처장의 허가를 받아야 한다."},
                amended_art0["paragraphs"][1],
            ]
            led_v3 = _write_jsonl(d / "ledger_v3.jsonl", cg.build_ledger([amended_art0_p1]))
            view_v3_path = d / "view_v3.jsonl"
            view_v3 = certify.compute_status(cert_path, led_v3, rebuilt_tags, out_path=view_v3_path)
            self.assertEqual(view_v3[0]["state"], "checked")
            g3 = graph.KnowledgeGraph.from_governance_dir(view_path=view_v3_path, ledger_path=led_v3, cert_path=cert_path)
            self.assertIn("apply_duty::LAW:001592/제37조/제1항::S1.신청임의", g3.nodes)

    def test_p0_2_dispute_and_supplement_require_agency_fields(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ledger_path = _write_jsonl(d / "ledger.jsonl", cg.build_ledger(_sample_articles()))
            tags_path = _write_jsonl(
                d / "tags.jsonl",
                [
                    {
                        "tag_id": "식품위생법/제37조/④/1",
                        "category": "apply_duty",
                        "fields": {"kind": "신고(의무)", "receiver": "부정된오답기관"},
                        "cite": "시장·군수·구청장에게 신고하여야 한다.",
                        "source": "식품위생법 제37조 ④",
                        "value": "ok",
                        "cite_check": "sufficient",
                    }
                ],
            )
            cert_path = d / "certifications.jsonl"
            for dec in ("dispute", "supplement"):
                with self.assertRaises(ValueError):
                    certify.add_certification(
                        cert_path, ledger_path, tags_path,
                        tag_id="식품위생법/제37조/④/1", category="apply_duty",
                        decision=dec, level="tier_g", by="가상부", agency_fields=None,
                    )
                with self.assertRaises(ValueError):
                    certify.add_certification(
                        cert_path, ledger_path, tags_path,
                        tag_id="식품위생법/제37조/④/1", category="apply_duty",
                        decision=dec, level="tier_g", by="가상부", agency_fields={},
                    )

            # 레거시/수동 입력으로 agency_fields가 비어 있는 dispute가 들어와도 오답 fields 복사 및 certified_g 승격 차단
            led = cg.EvidenceLedger(cg.load_jsonl(ledger_path))
            u = led.unit_for_tag("식품위생법/제37조/④/1")
            _write_jsonl(
                cert_path,
                [
                    {
                        "identity": "apply_duty::식품위생법/제37조/④/1",
                        "tag_id": "식품위생법/제37조/④/1",
                        "category": "apply_duty",
                        "decision": "dispute",
                        "level": "tier_g",
                        "by": "가상부",
                        "ref": "INQ-888",
                        "agency_answer": "기관이 기존 값을 부정함",
                        "agency_fields": None,
                        "fields": {"kind": "신고(의무)", "receiver": "부정된오답기관"},
                        "value_hash": certify.value_hash({"kind": "신고(의무)", "receiver": "부정된오답기관"}),
                        "unit_key": u["unit_key"],
                        "unit_sha": u["sha"],
                        "at": "2026-12-14T00:00:00+09:00",
                    }
                ],
            )
            view = certify.compute_status(cert_path, ledger_path, tags_path)
            by_tid = {r["tag_id"]: r for r in view}
            self.assertEqual(by_tid["식품위생법/제37조/④/1"]["state"], "overridden")
            reply_row = by_tid["식품위생법/제37조/④/1~회신"]
            self.assertEqual(reply_row["state"], "contested")
            self.assertFalse(reply_row["certified"])
            self.assertEqual(reply_row["fields"], {})

    def test_p0_3_split_article_units_proviso_amendment_and_ledger_integrity(self):
        raw = (
            "제8조(시설) ① 다음 각 호의 요건을 모두 갖추어야 한다. <개정 2024. 1. 2.>\n"
            "1. 방지시설을 설치할 것. 다만, 제7조에 따른 시설은 제외한다.\n"
            "2. 공사 완료 공고를 한 날. 다만, 2020. 12. 31. 이전에 공고한 경우는 그러하지 아니하다.\n"
            "3. 허가 신청 전. 다만, 교육감이 인정한 경우에는 착공 전으로 한다.\n"
            "4. 인가를 받은 자. 다만, 취소된 자는 제외한다.\n"
            "가. 법인인 자. 다만, 비영리법인은 별도 기준을 따른다.\n"
            "나. 개인사업자\n"
            "105. 제105호 특례 사항\n"
            "㉛ 제31항 보충 규정\n"
            "㊿ 제50항 최종 규정 <개정 201"
        )
        units = cg.split_article_units(raw)
        locs = [cg.canonical_loc(lbl) for lbl, _ in units]
        self.assertEqual(
            locs,
            [
                "본문",
                "제1항",
                "제1항/제1호",
                "제1항/제2호",
                "제1항/제3호",
                "제1항/제4호",
                "제1항/제4호/가목",
                "제1항/제4호/나목",
                "제1항/제105호",
                "제31항",
                "제50항",
            ],
        )
        by_loc = {cg.canonical_loc(lbl): txt for lbl, txt in units}
        self.assertIn("<개정 2024. 1. 2.>", by_loc["제1항"])
        self.assertIn("다만, 제7조에 따른", by_loc["제1항/제1호"])
        self.assertIn("다만, 2020. 12. 31.", by_loc["제1항/제2호"])
        self.assertIn("다만, 교육감이 인정한", by_loc["제1항/제3호"])
        self.assertIn("다만, 취소된 자는", by_loc["제1항/제4호"])
        self.assertIn("다만, 비영리법인은", by_loc["제1항/제4호/가목"])

        # 실제 커밋된 data/governance/ledger.jsonl에 가짜 목(것목·날목·전목) 및 '<개정 201' 절단 0건 확인
        gov_ledger = ROOT / "data" / "governance" / "ledger.jsonl"
        if gov_ledger.exists():
            valid_subs = set(cg.SUBITEM_CHARS)
            for r in cg.iter_jsonl(gov_ledger):
                uk = r["unit_key"]
                if uk.endswith("목"):
                    last_seg = uk.rsplit("/", 1)[-1]
                    ch = last_seg[:-1].split("의", 1)[0]
                    self.assertIn(ch, valid_subs, msg=f"Invalid subitem unit_key in ledger.jsonl: {uk}")
                if uk == "LAW:004190/제2조/제7항":
                    self.assertFalse(r["text"].endswith("<개정 201"), msg=r["text"])

    def test_p0_4_rejects_two_syllable_prefix_hallucinations(self):
        issued = {
            "e1": {
                "kind": "source_text",
                "state": "원문",
                "unit_key": "LAW:001592/제37조/제4항",
                "source": "식품위생법 제37조 제4항",
                "text": "영업신고는 시장에게 하여야 한다.",
            },
            "e2": {
                "kind": "source_text",
                "state": "원문",
                "unit_key": "LAW:001234/제1조/제1항",
                "source": "국민건강보험법 제1조",
                "text": "국민건강보험 가입자에게 요양급여를 실시한다.",
            },
        }
        # 환각 문장: 앞 2음절('영업', '시장', '국민')만 겹치는 오답은 반드시 차단되어야 함
        rep_halluc_1 = serve.check_citations("영업허가는 시장청장에게 신청한다 [e1].", issued)
        self.assertFalse(rep_halluc_1[0]["ok"], msg=rep_halluc_1)
        self.assertEqual(serve.text_cover("영업허가 시장청장 신청", "영업신고는 시장에게 하여야 한다."), 0.0)

        rep_halluc_2 = serve.check_citations("국민연금 수급권자에게 노령연금을 지급한다 [e2].", issued)
        self.assertFalse(rep_halluc_2[0]["ok"], msg=rep_halluc_2)
        self.assertEqual(serve.text_cover("국민연금", "국민건강보험"), 0.0)

        # 정상 활용형('신고합니다')은 어간 정규화로 정상 통과
        rep_valid = serve.check_citations("영업신고는 시장에게 신고합니다 [e1].", issued)
        self.assertTrue(rep_valid[0]["ok"], msg=rep_valid)

    def test_p1_1_and_p1_2_promote_empty_evaluable_watched_sha_and_answered_at(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            versions = d / "versions"

            # 1) P1-1: 전부 pending_agency_reply(mech=None → evaluable=[])인 빌드 승격 차단
            b_pending = d / "build_pending_only"
            b_pending.mkdir()
            _write_jsonl(
                b_pending / "view.jsonl",
                [{"tag_id": "INQ-901", "mech": None, "state": "pending_agency_reply", "certified": False}],
            )
            with self.assertRaises(RuntimeError):
                certify.promote(b_pending, versions)

            # 2) P1-2: G24 watched_sha(문의처 변경 시 비-stale, 지원내용 변경 시 stale) + unit_sha=None 삭제 시 stale
            card_v1 = "[서비스명] 아동수당 [지원내용] 매월 10만원 현금 지급 [문의처] 아동복지과/02-111-2222"
            card_v2_contact = "[서비스명] 아동수당 [지원내용] 매월 10만원 현금 지급 [문의처] 통합콜센터/02-999-8888"
            card_v3_benefit = "[서비스명] 아동수당 [지원내용] 매월 20만원 바우처 지급 [문의처] 통합콜센터/02-999-8888"

            led_v1 = _write_jsonl(
                d / "led_g24_v1.jsonl",
                cg.build_ledger([{"kind": "gov24_service", "service_id": "S100", "service_name": "아동수당", "sections": {"card": card_v1}}]),
            )
            tags_g24 = _write_jsonl(
                d / "tags_g24.jsonl",
                [
                    {
                        "tag_id": "g24#1",
                        "identity": "g24.benefit::G24:S100/card::_",
                        "category": "g24.benefit",
                        "unit_key": "G24:S100/card",
                        "fields": {"kind": ["CASH"], "period": "MONTH", "amount_form": "FIXED"},
                        "cite": "매월 10만원 현금 지급",
                        "source": "아동수당",
                        "value": "ok",
                        "cite_check": "sufficient",
                    }
                ],
            )
            cert_g24 = d / "cert_g24.jsonl"
            rec = certify.add_certification(
                cert_g24, led_v1, tags_g24,
                tag_id="g24#1", category="g24.benefit", decision="certify", level="reviewed", by="검토자A",
            )
            self.assertIsNotNone(rec["watched_sha"])

            # 문의처만 변경 → 전체 sha는 바뀌지만 watched_sha가 같아 reviewed 유지
            led_v2 = _write_jsonl(
                d / "led_g24_v2.jsonl",
                cg.build_ledger([{"kind": "gov24_service", "service_id": "S100", "service_name": "아동수당", "sections": {"card": card_v2_contact}}]),
            )
            self.assertEqual(certify.compute_status(cert_g24, led_v2, tags_g24)[0]["state"], "reviewed")

            # 지원내용(감시 섹션) 변경 → stale 강등
            led_v3 = _write_jsonl(
                d / "led_g24_v3.jsonl",
                cg.build_ledger([{"kind": "gov24_service", "service_id": "S100", "service_name": "아동수당", "sections": {"card": card_v3_benefit}}]),
            )
            self.assertEqual(certify.compute_status(cert_g24, led_v3, tags_g24)[0]["state"], "stale")

            # 현행 원문(v3)에 대해 검토자B가 새 값을 인증하면 과거 stale 검토자A와 충돌(contested)하지 않고 reviewed 확정
            tags_g24_v3 = _write_jsonl(
                d / "tags_g24_v3.jsonl",
                [
                    {
                        "tag_id": "g24#1",
                        "identity": "g24.benefit::G24:S100/card::_",
                        "category": "g24.benefit",
                        "unit_key": "G24:S100/card",
                        "fields": {"kind": ["VOUCHER"], "period": "MONTH", "amount_form": "FIXED"},
                        "cite": "매월 20만원 바우처 지급",
                        "source": "아동수당",
                        "value": "ok",
                        "cite_check": "sufficient",
                    }
                ],
            )
            certify.add_certification(
                cert_g24, led_v3, tags_g24_v3,
                tag_id="g24#1", category="g24.benefit", decision="certify", level="reviewed", by="검토자B",
            )
            self.assertEqual(certify.compute_status(cert_g24, led_v3, tags_g24_v3)[0]["state"], "reviewed")

            # unit_sha=None이던 인증도 단위가 삭제되면(빈 장부) 반드시 stale 판정
            is_st, _ = certify._check_staleness({"unit_key": "G24:S100/card", "unit_sha": None}, None)
            self.assertTrue(is_st)

            # 복수 tier_g 회신: 파일에 늦게 추가됐더라도 answered_at이 더 최신인 회신이 승리
            cert_order = d / "cert_order.jsonl"
            certify.add_certification(
                cert_order, led_v3, tags_g24_v3,
                tag_id="g24#1", category="g24.benefit", decision="dispute", level="tier_g",
                by="가상부", ref="INQ-NEW", agency_fields={"period": "YEAR"},
                answered_at="2026-12-25T10:00:00+09:00",
            )
            certify.add_certification(
                cert_order, led_v3, tags_g24_v3,
                tag_id="g24#1", category="g24.benefit", decision="dispute", level="tier_g",
                by="가상부", ref="INQ-OLD", agency_fields={"period": "QUARTER"},
                answered_at="2026-12-18T09:00:00+09:00",
            )
            view_ord = certify.compute_status(cert_order, led_v3, tags_g24_v3)
            gold_row = next(r for r in view_ord if r["tag_id"] == "g24#1~회신")
            self.assertEqual(gold_row["fields"]["period"], "YEAR")
            self.assertEqual(gold_row["cert"]["ref"], "INQ-NEW")

    def test_p1_3_p1_4_p1_5_p1_6_scaling_solar_tokens_and_public_hygiene(self):
        # 1) P1-3 ①: save_press_sqlite 중복 키 입력 시 press_fts 고아 행 0건 검증
        import sqlite3
        con = sqlite3.connect(":memory:")
        try:
            p1 = {"news_item_id": "7001", "title": "초판 제목 태양광배터리", "ministry": "교육부", "approve_date": "2026-05-01", "body": "본문 초판 태양광배터리 설명입니다. 첨부 의존이 아닌 충분히 긴 일반 보도자료 본문 문장입니다."}
            p2 = {"news_item_id": "7001", "title": "개정 제목 해양풍력터빈", "ministry": "교육부", "approve_date": "2026-05-02", "body": "본문 개정판 해양풍력터빈 설명입니다. 첨부 의존이 아닌 충분히 긴 일반 보도자료 본문 문장입니다.", "matched_targets": ["LAW:001600/제12조"]}
            cnt = press_ingest.save_press_sqlite(con, [p1, p2])
            self.assertEqual(cnt, 1)
            fts_cnt = con.execute("SELECT COUNT(*) FROM press_fts").fetchone()[0]
            self.assertEqual(fts_cnt, 1)
            self.assertEqual(press_ingest.search_press_sqlite(con, "태양광배터리"), [])
            self.assertEqual(len(press_ingest.list_press_by_target_sqlite(con, "LAW:001600")), 1)
        finally:
            con.close()

        # 2) P1-4 & P1-5: 실데이터 서빙 시 _gram_index 미구축, 사전 빌드 index.db 로드, Solar 저토큰 MCP 응답 검증
        gov_dir = ROOT / "data" / "governance"
        versions_dir = gov_dir / "versions"
        if (versions_dir / "ACTIVE").exists():
            idx = serve.FTSIndex(versions_dir=versions_dir)
            try:
                self.assertFalse(idx.ledger._gram_index_built)
                self.assertEqual(len(idx.ledger._gram_index), 0)
                app = serve.MCPApp(idx)

                # TOOLS 설명에 DISCLAIMER 중복 반복 제거 확인
                tools_text = json.dumps(serve.TOOLS, ensure_ascii=False)
                self.assertNotIn(DISCLAIMER, tools_text)

                # 기본 MCP search(k=5, compact=True, max_snippet_chars=280) 저토큰 응답 확인
                srch = app.call_tool("search", {"query": "출산 육아 지원금 신청"})
                raw_json = json.dumps(srch, ensure_ascii=False)
                self.assertLessEqual(len(srch["results"]), 5)
                self.assertLess(len(raw_json), 3500, msg=f"MCP search payload too large: {len(raw_json)} chars")
                for item in srch["results"]:
                    self.assertNotIn("identity", item)
                    self.assertNotIn("why", item)
                    self.assertNotIn("unit_sha", item)
                    if item["kind"] == "source_text":
                        self.assertLessEqual(len(item["text"]), 285)

                # get_evidence human_key 폴백 조회 지원 확인
                any_hk = next((r.get("human_key") for r in idx.ledger.rows if r.get("human_key")), None)
                if any_hk:
                    ev_hk = app.call_tool("get_evidence", {"unit_key": any_hk})
                    self.assertIn("evidence", ev_hk)
            finally:
                idx.close()


if __name__ == "__main__":
    unittest.main()
