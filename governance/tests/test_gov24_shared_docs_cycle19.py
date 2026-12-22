"""Cycle 19 tests: gov24_shared_docs 11th canonical batch + law_penalty tail normalization.

Zero external API calls ($0, Jev=0), clean-clone portable (synthetic tests require no runs/).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import canonical, certify, citation_guard as cg, serve  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_base_governance(root: Path) -> Path:
    build = root / "base_build"
    versions = root / "base_versions"
    build.mkdir(parents=True, exist_ok=True)
    ledger = [
        {
            "eid": "e1",
            "kind": "law_article",
            "src_type": "LAW",
            "doc_id": "009199",
            "unit_key": "LAW:009199/제36조/제1항",
            "human_key": "전자정부법/제36조/제1항",
            "doc": "LAW:009199",
            "law_name": "전자정부법",
            "law_level": "법률",
            "article": "제36조",
            "title": "행정정보의 효율적 관리 및 이용",
            "unit": "제1항",
            "effective": "2026-01-01",
            "sha": "base9199",
            "text": "행정기관등은 행정정보의 공동이용을 통하여 확인할 수 있는 구비서류를 민원인에게 요구하여서는 아니 된다.",
        }
    ]
    view = [
        {
            "tag_id": "INQ-801~회신",
            "identity": "shared_docs::LAW:009199/제36조/제1항::S1",
            "category": "shared_docs",
            "unit_key": "LAW:009199/제36조/제1항",
            "state": "certified_g",
            "certified": True,
            "mech": "pass",
            "fields": {"doc": "주민등록표 초본", "sharing": "공동이용 확인 명시"},
            "cite": "ref: INQ-801 | 공동이용 가능 서류는 민원인에게 별도 제출을 요구하지 않습니다.",
            "agency_cite": "ref: INQ-801 | 공동이용 가능 서류는 민원인에게 별도 제출을 요구하지 않습니다.",
            "source_cite": "행정기관등은 행정정보의 공동이용을 통하여 확인할 수 있는 구비서류를 민원인에게 요구하여서는 아니 된다.",
            "source": "소관부처 회신 INQ-801 (가상부)",
            "why": [],
        }
    ]
    _write_jsonl(build / "ledger.jsonl", ledger)
    _write_jsonl(build / "view.jsonl", view)
    _write_jsonl(build / "certifications.jsonl", [])
    _write_jsonl(build / "inquiries.jsonl", [])
    certify.promote(build, versions)
    return versions


def _build_synthetic_b6_fixture(root: Path) -> tuple[Path, Path, Path]:
    """Build synthetic B-6 list-format manifest_ready_b6.json, flat gov24 JSONL, and pool."""
    b6_dir = root / "b6_mock"
    rows_dir = root / "rows_mock"
    b6_dir.mkdir(parents=True, exist_ok=True)
    rows_dir.mkdir(parents=True, exist_ok=True)

    pool_rows = [
        # National ministry with '4'-prefix org code (mirrors real 기후에너지환경부 edge case)
        {
            "id": "G24:999000000006",
            "law": "난방 에너지효율 개선 지원",
            "kind": "정부24",
            "art": "",
            "title": "",
            "text": (
                "[서비스명] 난방 에너지효율 개선 지원 [소관기관명] 기후에너지환경부 "
                "[구비서류] ○ 주민등록표 초본 [공무원확인구비서류] 주민등록표 초본 "
                "[법령] 전자정부법(제36조)"
            ),
        },
        # National public corp with 'B'-prefix and '장학재단' suffix (mirrors 한국장학재단 edge case)
        {
            "id": "G24:B55252900204",
            "law": "국가장학금 신청 지원",
            "kind": "정부24",
            "art": "",
            "title": "",
            "text": (
                "[서비스명] 국가장학금 신청 지원 [소관기관명] 한국장학재단 "
                "[구비서류] ○ 가족관계증명서 [공무원확인구비서류] 가족관계증명서 "
                "[법령] 전자정부법(제36조)"
            ),
        },
        # Local Seoul Jung-gu
        {
            "id": "G24:301000000101",
            "law": "소상공인 임차료 지원",
            "kind": "정부24",
            "art": "",
            "title": "",
            "text": (
                "[서비스명] 소상공인 임차료 지원 [소관기관명] 서울특별시 중구 "
                "[구비서류] ○ 사업자등록증명 [공무원확인구비서류] 사업자등록증명 "
                "[자치법규] 서울특별시 중구 소상공인 지원 조례(제5조)"
            ),
        },
        # Local Busan Jung-gu (same district name cross-contamination test)
        {
            "id": "G24:326000000101",
            "law": "소상공인 임차료 지원",
            "kind": "정부24",
            "art": "",
            "title": "",
            "text": (
                "[서비스명] 소상공인 임차료 지원 [소관기관명] 부산광역시 중구 "
                "[구비서류] ○ 사업자등록증명 [공무원확인구비서류] 사업자등록증명 "
                "[자치법규] 부산광역시 중구 소상공인 지원 조례(제5조)"
            ),
        },
        # Local O-prefix facility corporation (mirrors 중랑구시설관리공단)
        {
            "id": "G24:O99999999996",
            "law": "공영주차장 요금 감면",
            "kind": "정부24",
            "art": "",
            "title": "",
            "text": (
                "[서비스명] 공영주차장 요금 감면 [소관기관명] 중랑구시설관리공단 "
                "[구비서류] ○ 자동차등록증 사본 [공무원확인구비서류] 해당없음"
            ),
        },
    ]
    # Add 35 extra local rows with matching keywords to verify SQL pre-filter prevents national recall starvation
    for idx in range(35):
        pool_rows.append({
            "id": f"G24:44900000{idx:04d}",
            "law": f"주민등록표 초본 지역지원 {idx}",
            "kind": "정부24",
            "art": "",
            "title": "",
            "text": (
                f"[서비스명] 주민등록표 초본 지역지원 {idx} [소관기관명] 충청남도 천안시 "
                f"[구비서류] ○ 주민등록표 초본 [공무원확인구비서류] 주민등록표 초본"
            ),
        })

    pool_path = rows_dir / "gov24_benefit_pool.jsonl"
    _write_jsonl(pool_path, pool_rows)

    clean_items = [
        {
            "id": "SD:G24:999000000006#0",
            "subject_id": "G24:999000000006",
            "src_domain": "gov24_shared_docs",
            "service_name": "난방 에너지효율 개선 지원",
            "gov24_section": "공무원확인구비서류",
            "doc": "주민등록표 초본",
            "sharing": "공동이용 확인 명시",
            "procedure": "",
            "procedure_ctx": "난방지원 신청",
            "target": "국민·기업",
            "q": "[공무원확인구비서류] 주민등록표 초본",
        },
        {
            "id": "SD:G24:B55252900204#0",
            "subject_id": "G24:B55252900204",
            "src_domain": "gov24_shared_docs",
            "service_name": "국가장학금 신청 지원",
            "gov24_section": "공무원확인구비서류",
            "doc": "가족관계증명서",
            "sharing": "공동이용 확인 명시",
            "procedure": "",
            "procedure_ctx": "장학금 신청",
            "target": "국민·기업",
            "q": "[공무원확인구비서류] 가족관계증명서",
        },
        {
            "id": "SD:G24:301000000101#0",
            "subject_id": "G24:301000000101",
            "src_domain": "gov24_shared_docs",
            "service_name": "소상공인 임차료 지원",
            "gov24_section": "공무원확인구비서류",
            "doc": "사업자등록증명",
            "sharing": "공동이용 확인 명시",
            "procedure": "",
            "procedure_ctx": "임차료 지원 신청",
            "target": "국민·기업",
            "q": "[공무원확인구비서류] 사업자등록증명",
        },
        {
            "id": "SD:G24:326000000101#0",
            "subject_id": "G24:326000000101",
            "src_domain": "gov24_shared_docs",
            "service_name": "소상공인 임차료 지원",
            "gov24_section": "공무원확인구비서류",
            "doc": "사업자등록증명",
            "sharing": "공동이용 확인 명시",
            "procedure": "",
            "procedure_ctx": "임차료 지원 신청",
            "target": "국민·기업",
            "q": "[공무원확인구비서류] 사업자등록증명",
        },
        {
            "id": "SD:G24:O99999999996#0",
            "subject_id": "G24:O99999999996",
            "src_domain": "gov24_shared_docs",
            "service_name": "공영주차장 요금 감면",
            "gov24_section": "구비서류",
            "doc": "자동차등록증 사본",
            "sharing": "본인만 낼 수 있음",
            "procedure": "",
            "procedure_ctx": "주차 감면 신청",
            "target": "국민·기업",
            "q": "○ 자동차등록증 사본",
        },
    ]
    for idx in range(35):
        clean_items.append({
            "id": f"SD:G24:44900000{idx:04d}#0",
            "subject_id": f"G24:44900000{idx:04d}",
            "src_domain": "gov24_shared_docs",
            "service_name": f"주민등록표 초본 지역지원 {idx}",
            "gov24_section": "공무원확인구비서류",
            "doc": "주민등록표 초본",
            "sharing": "공동이용 확인 명시",
            "procedure": "",
            "procedure_ctx": "지역지원 신청",
            "target": "국민·기업",
            "q": "[공무원확인구비서류] 주민등록표 초본",
        })

    clean_path = b6_dir / "clean_gov24_shared_docs_g3.jsonl"
    _write_jsonl(clean_path, clean_items)

    hold_path = b6_dir / "clean_hold.jsonl"
    _write_jsonl(hold_path, [])

    manifest = {
        "manifest_version": "b6-synthetic",
        "batches": [
            {
                "batch": "gov24_shared_docs",
                "schema": "shared-docs@0.4",
                "status": "READY_FOR_CANONICAL",
                "frozen_file": clean_path.name,
                "clean_items": len(clean_items),
                "clean_subjects": len(pool_rows),
                "bytes": clean_path.stat().st_size,
                "sha256": _sha256_file(clean_path),
                "spans_ok": len(clean_items),
                "spans_ok_pct": 100.0,
                "field_support_ok": len(clean_items),
                "field_support_ok_pct": 100.0,
                "audit_history": {
                    "r1_g1": {"seed": 1, "n": 100, "true_H": 4, "true_H_rate": 0.04},
                    "r2_g2": {"seed": 2, "n": 90, "true_H": 3, "true_H_rate": 0.0333, "ok_spot_H": "0/15"},
                    "r3_g3": {
                        "seed": 3,
                        "n": 90,
                        "true_H": 3,
                        "true_H_rate": 0.0333,
                        "true_H_conservative_rate": 0.0444,
                        "wilson_95": [0.0114, 0.0934],
                        "ok_spot_H": "0/15",
                    },
                },
                "combined_r2_r3_post_g2": {"n": 180, "true_H": 6, "true_H_rate": 0.0333, "wilson_95": [0.0154, 0.0708]},
            },
            {
                "batch": "shared_docs_law_decree",
                "status": "HOLD_NEEDS_VNEXT_RETAG",
                "frozen_file": hold_path.name,
                "clean_items": 0,
                "bytes": hold_path.stat().st_size,
                "sha256": _sha256_file(hold_path),
                "spans_ok_pct": 100.0,
                "audit_history": {"r2_g2": {"seed": 2, "n": 90, "true_H": 25, "true_H_rate": 0.2778}},
            },
        ],
    }
    man_path = b6_dir / "manifest_ready_b6.json"
    man_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return man_path, pool_path, clean_path


class TestGov24SharedDocsCycle19(unittest.TestCase):
    def test_citation_guard_gov24_ledger_no_double_prefix(self) -> None:
        raw_rows = [
            {
                "id": "G24:161300000103",
                "law": "전세보증금반환보증 보증료 지원",
                "kind": "정부24",
                "text": "[서비스명] 전세보증금반환보증 보증료 지원 [소관기관명] 국토교통부 [구비서류] 주민등록등본",
            }
        ]
        led = cg.build_ledger(raw_rows)
        self.assertEqual(len(led), 1)
        row = led[0]
        self.assertEqual(row["unit_key"], "G24:161300000103/card")
        self.assertEqual(row["doc"], "G24:161300000103")
        self.assertEqual(row["org"], "국토교통부")
        self.assertEqual(row["source_row_id"], "G24:161300000103")
        self.assertIn("docs", row["section_shas"])

    def test_gov24_scope_and_region_classifier_edge_cases(self) -> None:
        cases = [
            ("G24:999000000006", "기후에너지환경부", "", "national", ""),
            ("G24:B55252900204", "한국장학재단", "", "national", ""),
            ("G24:B37003100018", "서울올림픽기념국민체육진흥공단", "", "national", ""),
            ("G24:SD0000003173", "한국주택금융공사", "", "national", ""),
            ("G24:300000000101", "서울특별시 종로구", "", "local", "서울특별시 종로구"),
            ("G24:701000000204", "서울특별시교육청", "", "local", "서울특별시"),
            ("G24:O99999999996", "중랑구시설관리공단", "", "local", "중랑구"),
            ("G24:O00007100002", "시흥도시공사", "", "local", "시흥"),
            ("G24:O00093000003", "전남신용보증재단", "", "local", "전라남도"),
            ("G24:O00004900001", "광주도시관리공사", "[자치법규] 광주시 주차장 조례(제5조)", "local", "광주"),
            ("G24:O00018400001", "광주환경공단", "[자치법규] 전남광주통합특별시 조례", "local", "광주광역시"),
            ("G24:O00094000002", "(재)녹색에너지연구원", "[자치법규] 전라남도 일자리 창출 지원에 관한 조례", "local", "전라남도"),
            ("G24:O00105300001", "(재)한국전통문화전당", "", "local", ""),
            ("G24:UNKNOWN999", "미상기관", "", "local", ""),
        ]
        for sid, org, txt, exp_scope, exp_reg in cases:
            sc, reg = serve.classify_gov24_scope(sid, org, txt)
            self.assertEqual(sc, exp_scope, msg=(sid, org, sc, reg))
            self.assertEqual(reg, exp_reg, msg=(sid, org, sc, reg))

        # Dynamic is_local_item without stamped scope
        self.assertFalse(serve.is_local_item({"unit_key": "G24:999000000006/card"}, {"org": "기후에너지환경부"}))
        self.assertTrue(serve.is_local_item({"unit_key": "G24:300000000101/card"}, {"org": "서울특별시 종로구"}))
        self.assertTrue(serve.is_local_item({"unit_key": "G24:O99999999996/card"}, {"org": "중랑구시설관리공단"}))

    def test_amend_tail_normalization_strict_raw_source_verification(self) -> None:
        raw_art = (
            "제360조(점유이탈물횡령)\n"
            "①유실물을 횡령한 자는 1년 이하의 징역이나 300만원 이하의 벌금 또는 과료에 처한다. <개정 1995.12.29>\n"
            "②매장물을 횡령한 자도 전항의 형과 같다."
        )
        # 1) Verifiable tail right after '<개정 ' in raw source -> normalized verbatim
        norm_q, changed = canonical._normalize_leading_amend_tail(
            "1995.12.29>\n②매장물을 횡령한 자도 전항의 형과 같다.",
            raw_art,
        )
        self.assertTrue(changed)
        self.assertEqual(norm_q, "②매장물을 횡령한 자도 전항의 형과 같다.")
        self.assertTrue(cg.spans_in_text(norm_q, raw_art)[0])

        # 2) One-character mismatch in remainder -> NOT stripped (honest hold)
        bad_rem = "1995.12.29>\n②매장물을 횡령한 자는 전항의 형과 같다."
        norm_bad, changed_bad = canonical._normalize_leading_amend_tail(bad_rem, raw_art)
        self.assertFalse(changed_bad)
        self.assertEqual(norm_bad, bad_rem)

        # 3) Date tail not backed by any <개정 ...> tag in raw source -> NOT stripped
        fake_tail = "1999.01.01>\n②매장물을 횡령한 자도 전항의 형과 같다."
        norm_fake, changed_fake = canonical._normalize_leading_amend_tail(fake_tail, raw_art)
        self.assertFalse(changed_fake)
        self.assertEqual(norm_fake, fake_tail)

    def test_b6_manifest_guards_promotion_graph_and_region_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            man_path, pool_path, clean_path = _build_synthetic_b6_fixture(root)
            canon_root = root / "runs_canonical"
            pub_man = root / "canonical_manifest.json"
            base_versions = _make_base_governance(root)

            # 1) Reject HOLD_NEEDS_VNEXT_RETAG batch
            with self.assertRaises(RuntimeError) as ctx_hold:
                canonical.build_manifest_batch(man_path, "shared_docs_law_decree", [pool_path], root / "b_hold")
            self.assertIn("HOLD_NEEDS_VNEXT_RETAG", str(ctx_hold.exception))

            # 2) Reject SHA-256 mismatch
            mdata = json.loads(man_path.read_text(encoding="utf-8"))
            mdata["batches"][0]["sha256"] = "f" * 64
            bad_sha = root / "bad_sha.json"
            bad_sha.write_text(json.dumps(mdata, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx_sha:
                canonical.build_manifest_batch(
                    bad_sha,
                    "gov24_shared_docs",
                    [pool_path],
                    root / "b_sha",
                    clean_jsonl_override=clean_path,
                )
            self.assertIn("SHA-256", str(ctx_sha.exception))

            # 3) Reject H > 5%
            mdata_h = json.loads(man_path.read_text(encoding="utf-8"))
            mdata_h["batches"][0]["audit_history"]["r3_g3"]["true_H_rate"] = 0.07
            bad_h = root / "bad_h.json"
            bad_h.write_text(json.dumps(mdata_h, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx_h:
                canonical.build_manifest_batch(
                    bad_h,
                    "gov24_shared_docs",
                    [pool_path],
                    root / "b_h",
                    clean_jsonl_override=clean_path,
                )
            self.assertTrue("오류율" in str(ctx_h.exception) or "gate_pass_le_5pct" in str(ctx_h.exception))

            # 4) Promote valid synthetic B-6 gov24_shared_docs batch
            bdir = root / "build_g24"
            stats, summary = canonical.build_manifest_batch(
                man_path,
                "gov24_shared_docs",
                [pool_path],
                bdir,
                filter_mode="all",
                gate_id="GATE3-SYN-G24",
            )
            dest = canonical.promote_build(bdir, canon_root / "gov24_shared_docs" / "versions", max_wrong=0.30, max_harmful=0.05)
            ver = canonical.verify_version(dest, query="주민등록표 초본 공동이용")
            canonical.write_manifest(
                canon_root,
                "gov24_shared_docs",
                {
                    "batch": "gov24_shared_docs",
                    "kind": "tags",
                    "schema_version": "shared-docs@0.4 (B-6 syn)",
                    "version": dest.name,
                    "gate_id": summary["gate_id"],
                    "build_stats": stats,
                    "runtime_check": ver,
                },
                pub_man,
            )

            self.assertEqual(stats["view_states"], {"checked": 40})
            self.assertEqual(stats["scope_distribution"], {"national": 2, "local": 38})
            self.assertEqual(stats["unique_services"], 40)
            self.assertGreaterEqual(ver["semantic_edges_by_rel"]["REQUIRES_DOC"], 40)
            self.assertGreaterEqual(ver["semantic_edges_by_rel"]["HANDLED_BY"], 40)

            # Verify G24 service nodes in graph_nodes
            con = sqlite3.connect(str(dest / "index.db"))
            try:
                g24_nodes = con.execute(
                    "SELECT COUNT(*) FROM graph_nodes WHERE kind='service' AND node_id LIKE 'G24:%/card'"
                ).fetchone()[0]
                self.assertEqual(g24_nodes, 40)
            finally:
                con.close()

            # 5) AutoRAG 2.0 Tier 2 region isolation + no recall starvation for national G24
            idx = serve.FTSIndex(
                versions_dir=base_versions,
                canonical_root=canon_root,
                canonical_manifest=pub_man,
            )
            try:
                self.assertEqual(idx.canonical_status()["loaded_count"], 1)

                # No region: national G24 MUST appear, ZERO local G24 (even among 35 matching local rows!)
                q_nat = idx.search_4tier("주민등록표 초본 공동이용", k=8, tier2_k=4, max_tokens=1200)
                t2_nat = [c for c in q_nat["results"] if c["tier"] == 2]
                self.assertTrue(any(c.get("unit_key") == "G24:999000000006/card" for c in t2_nat), msg=t2_nat)
                self.assertFalse(any(str(c.get("unit_key") or "").startswith(("G24:449", "G24:301", "G24:326", "G24:O")) for c in t2_nat))

                # Region = 서울 중구: only Seoul Jung-gu, never Busan Jung-gu
                q_sj = idx.search_4tier("소상공인 임차료 사업자등록증명 서류", region="서울 중구", k=8, tier2_k=4, max_tokens=1200)
                sj_uks = {c.get("unit_key") for c in q_sj["results"] if c["tier"] == 2}
                self.assertIn("G24:301000000101/card", sj_uks)
                self.assertNotIn("G24:326000000101/card", sj_uks)

                # Region = 부산 중구: only Busan Jung-gu, never Seoul Jung-gu
                q_bj = idx.search_4tier("소상공인 임차료 사업자등록증명 서류", region="부산 중구", k=8, tier2_k=4, max_tokens=1200)
                bj_uks = {c.get("unit_key") for c in q_bj["results"] if c["tier"] == 2}
                self.assertIn("G24:326000000101/card", bj_uks)
                self.assertNotIn("G24:301000000101/card", bj_uks)

                # check_citations accepts Tier 2 [eN] ref
                app = serve.MCPApp(idx)
                s4 = app.call_tool("search_4tier", {"query": "난방 에너지효율 주민등록표 초본", "session_id": "c19", "max_tokens": 1200})
                g_ref = next(c["ref"] for c in s4["results"] if c.get("unit_key") == "G24:999000000006/card")
                cit = app.call_tool(
                    "check_citations",
                    {
                        "answer": f"난방 에너지효율 개선 지원은 공무원 확인으로 주민등록표 초본을 확인합니다 [{g_ref}].",
                        "query_id": s4["query_id"],
                        "session_id": "c19",
                    },
                )
                self.assertTrue(cit["ok"], msg=cit)
            finally:
                idx.close()

            # 6) Clean-clone fallback when runs/canonical directory is absent
            idx_clean = serve.FTSIndex(
                versions_dir=base_versions,
                canonical_root=root / "absent_canonical_root",
                canonical_manifest=pub_man,
            )
            try:
                st_c = idx_clean.canonical_status()
                self.assertEqual(st_c["mode"], "fallback_base_only")
                self.assertEqual(st_c["loaded_count"], 0)
            finally:
                idx_clean.close()

    def test_live_11_canonical_corpora_smoke(self) -> None:
        live_versions = ROOT / "data" / "governance" / "versions"
        live_canon = ROOT / "runs" / "canonical"
        live_manifest = ROOT / "data" / "governance" / "canonical_manifest.json"
        if not (live_versions / "ACTIVE").is_file() or not (live_canon / "gov24_shared_docs").is_dir():
            self.skipTest("로컬 11대 정본 미존재 환경(클린 클론)")

        man = json.loads(live_manifest.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(man["batches"]), 11)  # later cycles add batches
        g24_man = man["batches"]["gov24_shared_docs"]
        self.assertEqual(g24_man["build_stats"]["view_states"], {"checked": 12659})
        self.assertEqual(g24_man["build_stats"]["unique_services"], 3368)
        self.assertEqual(g24_man["build_stats"]["sharing_distribution"]["공동이용 확인 명시"], 878)
        self.assertGreaterEqual(g24_man["runtime_check"]["semantic_edges_by_rel"]["REQUIRES_DOC"], 12659)

        pen_man = man["batches"]["law_penalty"]
        self.assertEqual(pen_man["build_stats"]["view_states"], {"checked": 18305})
        self.assertEqual(pen_man["build_stats"]["real_spans_fail"], 0)
        self.assertEqual(pen_man["build_stats"]["quote_normalized_count"], 2)

        idx = serve.FTSIndex(
            versions_dir=live_versions,
            canonical_root=live_canon,
            canonical_manifest=live_manifest,
        )
        try:
            st = idx.canonical_status()
            self.assertEqual(st["mode"], "full")
            self.assertEqual(st["loaded_count"], len(man["batches"]))

            # No region: only national gov24_shared_docs may surface (no local G24 leak)
            q_nat = idx.search_4tier("국가장학금 가족관계증명서 공동이용 서류", batches=["gov24_shared_docs"], k=8, tier2_k=5, max_tokens=1200)
            self.assertTrue(q_nat["token_budget"]["within_budget"])
            t2_nat = [c for c in q_nat["results"] if c["tier"] == 2 and c.get("batch") == "gov24_shared_docs"]
            self.assertGreaterEqual(len(t2_nat), 1)
            self.assertTrue(all(not c.get("region") and not str(c.get("unit_key") or "").startswith("G24:O") for c in t2_nat), msg=t2_nat)

            # Explicit region: matching local G24 service surfaces, cross-region blocked
            q_loc = idx.search_4tier("주민등록표 초본 서류 지원", region="충남 천안시", batches=["gov24_shared_docs"], k=8, tier2_k=5, max_tokens=1200)
            self.assertTrue(q_loc["token_budget"]["within_budget"])
            t2_loc = [c for c in q_loc["results"] if c["tier"] == 2 and c.get("batch") == "gov24_shared_docs"]
            self.assertTrue(any("천안" in str(c.get("region") or "") for c in t2_loc), msg=t2_loc)
            for c in t2_loc:
                if c.get("region"):
                    self.assertTrue(serve.region_matches("충남 천안시", c.get("region")), msg=c)

            # Integrated 11-corpus query within strict token budget
            q_all = idx.search_4tier("여권법 신청 서류 공동이용 벌칙", k=8, tier1_k=2, tier2_k=4, max_tokens=1200)
            self.assertTrue(q_all["token_budget"]["within_budget"])
            self.assertLessEqual(q_all["token_budget"]["used_tokens"], 1200)
        finally:
            idx.close()


if __name__ == "__main__":
    unittest.main()
