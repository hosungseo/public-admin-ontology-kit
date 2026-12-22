"""Cycle 18 tests: 3 large law canonical batches (law_shared_docs, law_penalty, law_apply_duty).

Zero external API calls ($0, Jev=0), clean-clone portable (synthetic tests require no runs/).
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import canonical, certify, citation_guard as cg, graph, serve  # noqa: E402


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
            "doc_id": "000006",
            "unit_key": "LAW:000006/제16조/제1항",
            "human_key": "여권법/제16조/제1항",
            "doc": "LAW:000006",
            "law_name": "여권법",
            "law_level": "법률",
            "article": "제16조",
            "title": "여권 등의 부정 발급 등 금지",
            "unit": "제1항",
            "effective": "2026-08-28",
            "sha": "base0006",
            "text": "누구든지 여권 등의 발급이나 재발급을 받기 위하여 제출한 서류에 거짓된 사실을 적어서는 아니 된다.",
        }
    ]
    view = [
        {
            "tag_id": "INQ-901~회신",
            "identity": "apply_duty::LAW:000006/제16조/제1항::S1",
            "category": "apply_duty",
            "unit_key": "LAW:000006/제16조/제1항",
            "state": "certified_g",
            "certified": True,
            "mech": "pass",
            "fields": {"rule": "거짓 서류 제출 금지"},
            "cite": "ref: INQ-901 | 여권 발급 제출 서류에 거짓된 사실을 적는 행위는 금지됩니다.",
            "agency_cite": "ref: INQ-901 | 여권 발급 제출 서류에 거짓된 사실을 적는 행위는 금지됩니다.",
            "source_cite": "여권 등의 발급이나 재발급을 받기 위하여 제출한 서류에 거짓된 사실을 적어서는 아니 된다.",
            "source": "소관부처 회신 INQ-901 (가상부)",
            "why": [],
        }
    ]
    _write_jsonl(build / "ledger.jsonl", ledger)
    _write_jsonl(build / "view.jsonl", view)
    _write_jsonl(build / "certifications.jsonl", [])
    _write_jsonl(build / "inquiries.jsonl", [])
    certify.promote(build, versions)
    return versions


def _build_synthetic_manifest_fixture(root: Path) -> tuple[Path, Path, Path, dict[str, Path]]:
    """Build synthetic B-5 style manifest_ready.json, clean JSONLs, and source row pools."""
    src_dir = root / "b5_mock"
    rows_dir = root / "rows_mock"
    src_dir.mkdir(parents=True, exist_ok=True)
    rows_dir.mkdir(parents=True, exist_ok=True)

    sd_rows = [
        {
            "id": "LAW:005770:제63조@20261012",
            "law": "민사소송규칙",
            "kind": "대법원규칙",
            "art": "제63조",
            "title": "소장의 첨부서류",
            "text": (
                "제63조(소장의 첨부서류)\n"
                "① 부동산에 관한 사건은 다음 각 호의 서류를 소장에 붙여야 한다.\n"
                "1. 그 부동산의 등기사항증명서\n"
                "2. 가족관계기록사항에 관한 증명서"
            ),
        },
        {
            "id": "LAW:000006:제9조@20260828",
            "law": "여권법 시행규칙",
            "kind": "외교부령",
            "art": "제9조",
            "title": "여권 발급 신청서류",
            "text": (
                "제9조(여권 발급 신청서류) 여권 발급 신청 시 담당 공무원은 행정정보 공동이용을 통하여 "
                "주민등록표 초본을 확인하여야 한다. 신청인은 사진 1매를 제출하여야 한다."
            ),
        },
    ]
    pen_rows = [
        {
            "id": "LAW:000006:제24조@20260828",
            "law": "여권법",
            "kind": "법률",
            "art": "제24조",
            "title": "벌칙",
            "text": (
                "제24조(벌칙) 다음 각 호의 어느 하나에 해당하는 사람은 3년 이하의 징역 또는 3천만원 이하의 벌금에 처한다.\n"
                "1. 제16조제1호를 위반하여 여권 등의 발급이나 재발급을 받기 위하여 제출한 서류에 거짓된 사실을 적은 사람\n"
                "2. 제17조제1항을 위반하여 방문이 금지된 국가를 방문한 사람"
            ),
        },
        {
            "id": "LAW:001692:제360조@20261002",
            "law": "형법",
            "kind": "법률",
            "art": "제360조",
            "title": "점유이탈물횡령",
            "text": (
                "제360조(점유이탈물횡령)\n"
                "①유실물을 횡령한 자는 1년 이하의 징역이나 300만원 이하의 벌금 또는 과료에 처한다. <개정 1995.12.29>\n"
                "②매장물을 횡령한 자도 전항의 형과 같다."
            ),
        },
    ]
    ad_rows = [
        {
            "id": "LAW:000006:제11조@20260828",
            "law": "여권법",
            "kind": "법률",
            "art": "제11조",
            "title": "여권 발급 신청 및 변경신고",
            "text": (
                "제11조(여권 발급 신청 및 변경신고) 여권 발급을 받으려는 사람은 30일 이내에 외교부장관에게 신청서를 제출하고, "
                "기재사항이 변경되면 변경된 날부터 14일 이내에 변경신고를 하여야 한다."
            ),
        },
        {
            "id": "LAW:009001:제5조@20260101",
            "law": "테스트특별법",
            "kind": "기후에너지환경부령",
            "art": "제5조",
            "title": "시설 등록",
            "text": "제5조(시설 등록) 시설을 설치한 자는 60일 이내에 환경부장관에게 등록 신청하여야 한다.",
        },
    ]

    _write_jsonl(rows_dir / "sd_pool.jsonl", sd_rows)
    _write_jsonl(rows_dir / "pen_pool.jsonl", pen_rows)
    _write_jsonl(rows_dir / "ad_pool.jsonl", ad_rows)

    sd_clean = [
        {
            "id": "SD:LAW:005770:제63조@20261012#0",
            "task": "shared_docs",
            "subject_id": "LAW:005770:제63조@20261012",
            "subject_name": "민사소송규칙 제63조",
            "value": {
                "doc": "등기사항증명서",
                "sharing": "대체 가능 후보",
                "procedure": "부동산 사건 소장 첨부",
                "target": "국민·기업",
            },
            # Intentionally spans two subparagraphs to exercise /조문전체 fallback.
            "q": "1. 그 부동산의 등기사항증명서\n2. 가족관계기록사항에 관한 증명서",
            "src": {"kind": "law", "law_id": "005770", "law": "민사소송규칙", "art": "제63조", "effective": "2026-10-12"},
            "span_ok": True,
        },
        {
            "id": "SD:LAW:000006:제9조@20260828#0",
            "task": "shared_docs",
            "subject_id": "LAW:000006:제9조@20260828",
            "subject_name": "여권법 시행규칙 제9조",
            "value": {
                "doc": "주민등록표 초본",
                "sharing": "공동이용 확인 명시",
                "procedure": "여권 발급 신청",
                "target": "국민·기업",
            },
            "q": "담당 공무원은 행정정보 공동이용을 통하여 주민등록표 초본을 확인하여야 한다.",
            "src": {"kind": "law", "law_id": "000006", "law": "여권법 시행규칙", "art": "제9조", "effective": "2026-08-28"},
            "span_ok": True,
        },
    ]
    pen_clean = [
        {
            "id": "PEN:LAW:000006:제24조@20260828#0",
            "task": "penalty",
            "subject_id": "LAW:000006:제24조@20260828",
            "subject_name": "여권법 제24조",
            "value": {
                "sanction": "징역 또는 벌금",
                "max_amount": "3년 이하의 징역 또는 3천만원 이하의 벌금",
                "act": "거짓 서류 등 부정한 방법으로 여권 등 발급·재발급",
                "cited_article": "제16조제1호",
            },
            "q": "1. 제16조제1호를 위반하여 여권 등의 발급이나 재발급을 받기 위하여 제출한 서류에 거짓된 사실을 적은 사람",
            "src": {"kind": "law", "law_kind": "법률", "law_id": "000006", "law": "여권법", "art": "제24조", "title": "벌칙", "effective": "2026-08-28"},
            "span_ok": True,
        },
        {
            # Real malformed-quote artifact mirroring B-5 g_clean tuple bug (<개정 1995.12.29> tail).
            "id": "PEN:LAW:001692:제360조@20261002#1",
            "task": "penalty",
            "subject_id": "LAW:001692:제360조@20261002",
            "subject_name": "형법 제360조",
            "value": {
                "sanction": "기타",
                "max_amount": "전항의 형과 같다",
                "act": "매장물을 횡령한 자",
                "cited_article": "전항",
            },
            "q": "1995.12.29>\n②매장물을 횡령한 자도 전항의 형과 같다.",
            "src": {"kind": "law", "law_kind": "법률", "law_id": "001692", "law": "형법", "art": "제360조", "title": "점유이탈물횡령", "effective": "2026-10-02"},
            "span_ok": True,
        },
        {
            # Unverified bogus tail NOT matching any <개정 ...> tag in raw source must stay draft.
            "id": "PEN:LAW:001692:제360조@20261002#2",
            "task": "penalty",
            "subject_id": "LAW:001692:제360조@20261002",
            "subject_name": "형법 제360조",
            "value": {
                "sanction": "기타",
                "max_amount": "전항의 형과 같다",
                "act": "위조 꼬리 확인용",
                "cited_article": "전항",
            },
            "q": "9999.12.31>\n②존재하지 않는 위조 문장이다.",
            "src": {"kind": "law", "law_kind": "법률", "law_id": "001692", "law": "형법", "art": "제360조", "title": "점유이탈물횡령", "effective": "2026-10-02"},
            "span_ok": True,
        },
        *[
            {
                "id": f"PEN:LAW:000006:제24조@20260828#{idx}",
                "task": "penalty",
                "subject_id": "LAW:000006:제24조@20260828",
                "subject_name": "여권법 제24조",
                "value": {
                    "sanction": "징역 또는 벌금",
                    "max_amount": "3년 이하의 징역 또는 3천만원 이하의 벌금",
                    "act": f"방문 금지 국가 방문 위반 {idx}",
                    "cited_article": "제17조제1항",
                },
                "q": "2. 제17조제1항을 위반하여 방문이 금지된 국가를 방문한 사람",
                "src": {"kind": "law", "law_kind": "법률", "law_id": "000006", "law": "여권법", "art": "제24조", "title": "벌칙", "effective": "2026-08-28"},
                "span_ok": True,
            }
            for idx in range(1, 20)
        ],
    ]
    ad_clean = [
        {
            "id": "AD:LAW:000006:제11조@20260828#0",
            "task": "apply_duty",
            "subject_id": "LAW:000006:제11조@20260828",
            "subject_name": "여권법 제11조",
            "value": {
                "kind": "신고(의무)",
                "duty_holder": "여권 발급을 받으려는 사람",
                "receiver": "외교부장관",
                "trigger": "기재사항이 변경되면",
                "deadline": "변경된 날부터 14일 이내",
                "target": "국민·기업",
            },
            "q": "여권 발급을 받으려는 사람은 30일 이내에 외교부장관에게 신청서를 제출하고, 기재사항이 변경되면 변경된 날부터 14일 이내에 변경신고를 하여야 한다.",
            "src": {"kind": "law", "law_kind": "법률", "law_id": "000006", "law": "여권법", "art": "제11조", "title": "여권 발급 신청 및 변경신고", "effective": "2026-08-28"},
            "span_ok": True,
        },
        {
            "id": "AD:LAW:009001:제5조@20260101#0",
            "task": "apply_duty",
            "subject_id": "LAW:009001:제5조@20260101",
            "subject_name": "테스트특별법 제5조",
            "value": {
                "kind": "신청(의무)",
                "duty_holder": "시설을 설치한 자",
                "receiver": "환경부장관",
                "trigger": "시설을 설치한 경우",
                "deadline": "60일 이내",
                "target": "국민·기업",
            },
            "q": "시설을 설치한 자는 60일 이내에 환경부장관에게 등록 신청하여야 한다.",
            "src": {"kind": "law", "law_kind": "기후에너지환경부령", "law_id": "009001", "law": "테스트특별법", "art": "제5조", "title": "시설 등록", "effective": "2026-01-01"},
            "span_ok": True,
        },
    ]

    p_sd = src_dir / "clean_gov24_shared_docs.jsonl"
    p_pen = src_dir / "clean_penalty.jsonl"
    p_ad = src_dir / "clean_apply_duty.jsonl"
    _write_jsonl(p_sd, sd_clean)
    _write_jsonl(p_pen, pen_clean)
    _write_jsonl(p_ad, ad_clean)

    manifest = {
        "manifest_version": "synthetic-gate3-cycle18",
        "batches": {
            "shared_docs": {
                "gate_id": "GATE3-SYN-SD",
                "clean_file": p_sd.name,
                "stats": {
                    "bytes": p_sd.stat().st_size,
                    "sha256": _sha256_file(p_sd),
                    "items": len(sd_clean),
                    "spans_ok_rate": 1.0,
                },
                "audit_result": {
                    "round": "r1",
                    "sample_n": 100,
                    "true_H": 0,
                    "true_L": 2,
                    "true_H_rate": 0.0,
                    "true_H_wilson95": [0.0, 0.037],
                    "gate_pass_le_5pct": True,
                },
            },
            "penalty": {
                "gate_id": "GATE3-SYN-PEN",
                "clean_file": p_pen.name,
                "stats": {
                    "bytes": p_pen.stat().st_size,
                    "sha256": _sha256_file(p_pen),
                    "items": len(pen_clean),
                    "spans_ok_rate": 1.0,
                },
                "audit_result": {
                    "round": "r1",
                    "sample_n": 100,
                    "true_H": 2,
                    "true_L": 2,
                    "true_H_rate": 0.02,
                    "true_H_wilson95": [0.0055, 0.07],
                    "gate_pass_le_5pct": True,
                },
            },
            "apply_duty": {
                "gate_id": "GATE3-SYN-AD",
                "clean_file": p_ad.name,
                "stats": {
                    "bytes": p_ad.stat().st_size,
                    "sha256": _sha256_file(p_ad),
                    "items": len(ad_clean),
                    "spans_ok_rate": 1.0,
                },
                "audit_history": [
                    {"round": "r1", "sample_n": 100, "true_H": 4, "true_L": 6, "true_H_rate": 0.04, "gate_pass_le_5pct": True},
                    {
                        "round": "r2",
                        "sample_n": 100,
                        "true_H": 2,
                        "true_L": 6,
                        "true_H_rate": 0.02,
                        "true_H_wilson95": [0.0055, 0.07],
                        "gate_pass_le_5pct": True,
                    },
                ],
            },
        },
    }
    man_path = src_dir / "manifest_ready.json"
    man_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    pools = {
        "shared_docs": rows_dir / "sd_pool.jsonl",
        "penalty": rows_dir / "pen_pool.jsonl",
        "apply_duty": rows_dir / "ad_pool.jsonl",
    }
    return src_dir, man_path, rows_dir, pools


class TestLawCanonicalCycle18(unittest.TestCase):
    def test_citation_guard_supports_ministry_ordinances_and_state_rules(self) -> None:
        raw_rows = [
            {"id": "LAW:1001:제1조@20260101", "law": "테스트규칙", "kind": "대법원규칙", "art": "제1조", "text": "제1조 총칙"},
            {"id": "LAW:1002:제1조@20260101", "law": "테스트부령", "kind": "기후에너지환경부령", "art": "제1조", "text": "제1조 목적"},
            {"id": "LAW:1003:제1조@20260101", "law": "긴급명령", "kind": "대통령긴급명령", "art": "제1조", "text": "제1조 범위"},
            {"id": "ORDIN:2001:제1조@20260101", "law": "시행규칙조례", "kind": "규칙", "art": "제1조", "text": "제1조 자치규칙"},
            {"id": "LAW:9999:제1조@20260101", "law": "비법령", "kind": "보도자료메모", "art": "제1조", "text": "제1조 제외"},
        ]
        led = cg.build_ledger(raw_rows)
        by_doc = {r["doc"]: r for r in led}
        self.assertEqual(by_doc["LAW:1001"]["kind"], "law_article")
        self.assertEqual(by_doc["LAW:1001"]["law_level"], "대법원규칙")
        self.assertEqual(by_doc["LAW:1002"]["kind"], "law_article")
        self.assertEqual(by_doc["LAW:1002"]["law_level"], "기후에너지환경부령")
        self.assertEqual(by_doc["LAW:1003"]["kind"], "law_article")
        self.assertEqual(by_doc["ORDIN:2001"]["kind"], "ordin_article")
        self.assertNotIn("LAW:9999", by_doc)

    def test_manifest_batch_validation_guards_and_full_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, man_path, _, pools = _build_synthetic_manifest_fixture(root)
            canon_root = root / "runs_canonical"
            pub_man = root / "canonical_manifest.json"
            base_versions = _make_base_governance(root)

            # 1) Reject SHA-256 mismatch
            bad_sha_man = root / "bad_sha.json"
            mdata = json.loads(man_path.read_text(encoding="utf-8"))
            mdata["batches"]["shared_docs"]["stats"]["sha256"] = "0" * 64
            bad_sha_man.write_text(json.dumps(mdata, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx:
                canonical.build_manifest_batch(
                    bad_sha_man,
                    "shared_docs",
                    [pools["shared_docs"]],
                    root / "b_fail_sha",
                    clean_jsonl_override=man_path.parent / "clean_gov24_shared_docs.jsonl",
                )
            self.assertIn("SHA-256", str(ctx.exception))

            # 2) Reject H > 5%
            bad_h_man = root / "bad_h.json"
            mdata_h = json.loads(man_path.read_text(encoding="utf-8"))
            mdata_h["batches"]["penalty"]["audit_result"]["true_H_rate"] = 0.08
            bad_h_man.write_text(json.dumps(mdata_h, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx_h:
                canonical.build_manifest_batch(
                    bad_h_man,
                    "penalty",
                    [pools["penalty"]],
                    root / "b_fail_h",
                    clean_jsonl_override=man_path.parent / "clean_penalty.jsonl",
                )
            self.assertIn("오류율", str(ctx_h.exception))

            # 3) Reject spans_ok_rate < 1.0
            bad_sp_man = root / "bad_sp.json"
            mdata_s = json.loads(man_path.read_text(encoding="utf-8"))
            mdata_s["batches"]["apply_duty"]["audit_history"][-1]["gate_pass_le_5pct"] = True
            mdata_s["batches"]["apply_duty"]["stats"]["spans_ok_rate"] = 0.99
            bad_sp_man.write_text(json.dumps(mdata_s, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx_s:
                canonical.build_manifest_batch(
                    bad_sp_man,
                    "apply_duty",
                    [pools["apply_duty"]],
                    root / "b_fail_sp",
                    clean_jsonl_override=man_path.parent / "clean_apply_duty.jsonl",
                )
            self.assertIn("spans_ok_rate", str(ctx_s.exception))

            # 4) Promote all 3 synthetic law batches & verify graph edges + Tier 2 serve
            for bname, mkey in (
                ("law_shared_docs", "shared_docs"),
                ("law_penalty", "penalty"),
                ("law_apply_duty", "apply_duty"),
            ):
                bdir = root / f"build_{bname}"
                stats, summary = canonical.build_manifest_batch(
                    man_path,
                    mkey,
                    [pools[mkey]],
                    bdir,
                    filter_mode="all",
                )
                dest = canonical.promote_build(bdir, canon_root / bname / "versions", max_wrong=0.30, max_harmful=0.05)
                ver = canonical.verify_version(dest, query="여권법")
                entry = {
                    "batch": bname,
                    "kind": "tags",
                    "schema_version": mkey,
                    "version": dest.name,
                    "gate_id": summary["gate_id"],
                    "build_stats": stats,
                    "runtime_check": ver,
                }
                canonical.write_manifest(canon_root, bname, entry, pub_man)

                if bname == "law_shared_docs":
                    self.assertEqual(stats["view_states"], {"checked": 2})
                    self.assertEqual(stats["bound_full_article_units"], 1)
                    self.assertGreaterEqual(ver["semantic_edges_by_rel"]["REQUIRES_DOC"], 2)
                elif bname == "law_penalty":
                    # Cycle 19: verified <개정 1995.12.29> tail is normalized verbatim against raw source;
                    # unverified malformed tail stays honestly held as draft.
                    self.assertEqual(stats["view_states"], {"checked": 21, "draft": 1})
                    self.assertEqual(stats["real_spans_fail"], 1)
                    self.assertEqual(stats["quote_normalized_count"], 1)
                    self.assertIn("PEN:LAW:001692:제360조@20261002#1", stats["quote_normalized_ids"])
                    self.assertGreaterEqual(ver["semantic_edges_by_rel"]["PENALIZES"], 1)
                elif bname == "law_apply_duty":
                    self.assertEqual(stats["view_states"], {"checked": 2})
                    self.assertGreaterEqual(ver["semantic_edges_by_rel"]["HANDLED_BY"], 2)

            # 5) AutoRAG 2.0 Tier 2 integrated search & diversity & draft exclusion
            idx = serve.FTSIndex(
                versions_dir=base_versions,
                canonical_root=canon_root,
                canonical_manifest=pub_man,
            )
            try:
                st = idx.canonical_status()
                self.assertEqual(st["mode"], "full")
                self.assertEqual(st["loaded_count"], 3)

                q_multi = idx.search_4tier(
                    "여권법 신청 신고 서류 공동이용 벌칙",
                    k=8,
                    tier1_k=2,
                    tier2_k=3,
                    max_tokens=1200,
                )
                self.assertTrue(q_multi["token_budget"]["within_budget"])
                self.assertLessEqual(q_multi["token_budget"]["used_tokens"], 1200)
                t2_batches = {c["batch"] for c in q_multi["results"] if c["tier"] == 2}
                self.assertEqual(t2_batches, {"law_shared_docs", "law_penalty", "law_apply_duty"})

                # Compact field priority check: key fields must appear in Tier 2 fact card
                by_batch = {c["batch"]: c for c in q_multi["results"] if c["tier"] == 2}
                self.assertIn("sharing=", by_batch["law_shared_docs"]["fact"])
                self.assertIn("max_amount=", by_batch["law_penalty"]["fact"])
                self.assertIn("cited_article=", by_batch["law_penalty"]["fact"])
                self.assertIn("deadline=", by_batch["law_apply_duty"]["fact"])

                # Unverified bogus-tail penalty row must NEVER surface in Tier 2,
                # while the verified normalized row (제360조#1) has no 1995.12.29> artifact.
                q_bogus = idx.search_4tier("위조 꼬리 확인용 존재하지 않는", max_tokens=900)
                self.assertFalse(
                    any("위조 꼬리 확인용" in str(c.get("fact") or "") for c in q_bogus["results"] if c["tier"] == 2)
                )
                q_norm = idx.search_4tier("매장물을 횡령한 자 전항의 형", max_tokens=900)
                self.assertFalse(
                    any("1995.12.29>" in str(c.get("quote") or "") for c in q_norm["results"] if c["tier"] == 2)
                )

                # check_citations accepts Tier 2 [eN] ref
                app = serve.MCPApp(idx)
                s4 = app.call_tool("search_4tier", {"query": "여권법 주민등록표 초본 공동이용", "session_id": "c18", "max_tokens": 1200})
                sd_ref = next(c["ref"] for c in s4["results"] if c.get("batch") == "law_shared_docs")
                cit = app.call_tool(
                    "check_citations",
                    {
                        "answer": f"여권 발급 신청 시 담당 공무원은 행정정보 공동이용으로 주민등록표 초본을 확인합니다 [{sd_ref}].",
                        "query_id": s4["query_id"],
                        "session_id": "c18",
                    },
                )
                self.assertTrue(cit["ok"], msg=cit)
            finally:
                idx.close()

            # 6) Clean-clone fallback invariant (no runs/canonical directory)
            idx_clean = serve.FTSIndex(
                versions_dir=base_versions,
                canonical_root=root / "absent_canonical_root",
                canonical_manifest=pub_man,
            )
            try:
                st_c = idx_clean.canonical_status()
                self.assertEqual(st_c["mode"], "fallback_base_only")
                self.assertEqual(st_c["loaded_count"], 0)
                self.assertEqual(st_c["missing_count"], 3)
            finally:
                idx_clean.close()

    def test_graph_penalty_skips_cross_law_and_self_loops(self) -> None:
        ledger = cg.build_ledger([
            {"id": "LAW:10:제20조@20260101", "law": "예시법", "kind": "법률", "art": "제20조", "text": "제20조 벌칙 제5조 위반"},
            {"id": "LAW:10:제5조@20260101", "law": "예시법", "kind": "법률", "art": "제5조", "text": "제5조 의무"},
        ])
        uk20 = next(r["unit_key"] for r in ledger if r["article"] == "제20조")
        view = [
            {
                "tag_id": "p#1",
                "identity": "penalty::LAW:10/제20조::S1",
                "category": "penalty",
                "unit_key": uk20,
                "state": "checked",
                "mech": "pass",
                "fields": {"sanction": "과태료", "max_amount": "100만원 이하", "act": "제5조 위반", "cited_article": "제5조"},
            },
            {
                "tag_id": "p#2",
                "identity": "penalty::LAW:10/제20조::S2",
                "category": "penalty",
                "unit_key": uk20,
                "state": "checked",
                "mech": "pass",
                "fields": {"sanction": "벌금", "max_amount": "500만원 이하", "act": "타법령 위반", "cited_article": "「타법률」 제99조"},
            },
            {
                "tag_id": "p#3",
                "identity": "penalty::LAW:10/제20조::S3",
                "category": "penalty",
                "unit_key": uk20,
                "state": "checked",
                "mech": "pass",
                "fields": {"sanction": "과태료", "max_amount": "50만원 이하", "act": "자기조문", "cited_article": "제20조제1항"},
            },
        ]
        g = graph.KnowledgeGraph.build(view, ledger)
        pen_edges = [(s, d) for (s, d, rel) in g.edges if rel == "PENALIZES"]
        self.assertIn((uk20, "LAW:10/제5조"), pen_edges)
        self.assertFalse(any(d == "LAW:10/제99조" for _, d in pen_edges))
        self.assertFalse(any(d == "LAW:10/제20조" for _, d in pen_edges))

    def test_live_promoted_3_law_batches_smoke(self) -> None:
        live_versions = ROOT / "data" / "governance" / "versions"
        live_canon = ROOT / "runs" / "canonical"
        live_manifest = ROOT / "data" / "governance" / "canonical_manifest.json"
        if not (live_versions / "ACTIVE").is_file() or not (live_canon / "law_apply_duty").is_dir():
            self.skipTest("로컬 3대 법령 정본 미존재 환경(클린 클론)")

        man = json.loads(live_manifest.read_text(encoding="utf-8"))
        for bname, exp_rows in (
            ("law_shared_docs", 4040),
            ("law_penalty", 18305),
            ("law_apply_duty", 32304),
        ):
            self.assertIn(bname, man["batches"])
            self.assertEqual(man["batches"][bname]["build_stats"]["src_tags"], exp_rows)

        idx = serve.FTSIndex(
            versions_dir=live_versions,
            canonical_root=live_canon,
            canonical_manifest=live_manifest,
        )
        try:
            st = idx.canonical_status()
            self.assertEqual(st["mode"], "full")
            self.assertGreaterEqual(st["loaded_count"], 10)

            for query, expect_batch in (
                ("민사소송규칙 등기사항증명서 공동이용", "law_shared_docs"),
                ("여권법 거짓 서류 발급 벌칙 징역", "law_penalty"),
                ("재외국민등록법 변경신고 기한 30일", "law_apply_duty"),
            ):
                res = idx.search_4tier(query, k=8, tier2_k=4, max_tokens=1200)
                self.assertTrue(res["token_budget"]["within_budget"], msg=query)
                self.assertLessEqual(res["token_budget"]["used_tokens"], 1200, msg=query)
                t2 = [c for c in res["results"] if c["tier"] == 2]
                self.assertTrue(any(c.get("batch") == expect_batch for c in t2), msg=f"{query} -> {[c.get('batch') for c in t2]}")

            # Cycle 19: law_penalty now has 18,305/18,305 checked (2 amendment tails normalized verbatim)
            pen_man = man["batches"]["law_penalty"]
            self.assertEqual(pen_man["build_stats"]["view_states"], {"checked": 18305})
            self.assertEqual(pen_man["build_stats"]["real_spans_ok"], 18305)
            self.assertEqual(pen_man["build_stats"]["real_spans_fail"], 0)
            self.assertEqual(pen_man["build_stats"]["quote_normalized_count"], 2)
            cleaned_q = idx.search_4tier("형법 매장물을 횡령한 자 전항의 형", batches=["law_penalty"], max_tokens=900)
            self.assertTrue(
                any(
                    c.get("unit_key") in ("LAW:001692/제360조/제2항", "LAW:001692/제362조/제2항")
                    and "1995.12.29>" not in str(c.get("quote") or "")
                    for c in cleaned_q["results"]
                    if c["tier"] == 2
                )
            )
            self.assertFalse(
                any(
                    str(c.get("quote") or "").lstrip().startswith("1995.12.29>")
                    or (
                        c.get("unit_key") in ("LAW:001692/제360조/제2항", "LAW:001692/제362조/제2항")
                        and "1995.12.29>" in str(c.get("quote") or "")
                    )
                    for c in cleaned_q["results"]
                    if c["tier"] == 2
                )
            )
        finally:
            idx.close()


if __name__ == "__main__":
    unittest.main()
