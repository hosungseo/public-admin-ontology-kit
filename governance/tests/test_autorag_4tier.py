"""AutoRAG 2.0 4계층 권위 서빙 엔진(governance/serve.py) 불변식 테스트.

검증 범위:
  1. 4계층 권위 정렬(Tier 1 공식회신/법령규범 > Tier 2 검증태그정본 > Tier 3 법제처해석 Positive/Negative/Conditional > Tier 4 보도자료 분리구획)
  2. Tier 4 보도자료(context_only) 기본 검색 100% 숨김 및 명시적 include_context 시 별도 구획 노출
  3. 조례·지자체(ORDIN / ORDANNEX / BOKJI:L) 지역 격리 불변식 및 광역시·도 교차 오염 차단
  4. 저용량 모델용 초경량 팩트카드 토큰 예산 상한(used_tokens <= max_tokens) 엄수
  5. runs/canonical/ 미존재 클린 오픈소스 클론 환경 graceful fallback 및 부분 장애 내성
  6. 사용자 커스텀 승격 정본(runs/canonical/<custom> 및 --canonical-dir) 자동 적재·조회
  7. MCP 도구(search_4tier / search_interp / lookup_interp_by_law / canonical_status) 및 check_citations 연동
  8. 로컬 7대 승격 정본 실동작 통합 검증(runs/canonical 존재 시)
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import certify, citation_guard as cg, expc_ingest, press_ingest, serve  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _make_base_governance(root: Path) -> Path:
    """Tier 1 기본 원장(certified_g + reviewed + 법령 원문 + 로컬 ORDIN 1건)을 생성하고 promote한다."""
    build = root / "base_build"
    versions = root / "base_versions"
    build.mkdir(parents=True, exist_ok=True)

    ledger = [
        {
            "eid": "e1",
            "kind": "law_article",
            "src_type": "LAW",
            "doc_id": "001805",
            "unit_key": "LAW:001805/제75조/제1항",
            "human_key": "식품위생법/제75조/제1항",
            "doc": "LAW:001805",
            "law_name": "식품위생법",
            "law_level": "법률",
            "article": "제75조",
            "title": "허가취소 등",
            "unit": "제1항",
            "effective": "2026-10-08",
            "url": "",
            "sha": "aaaa1111bbbb2222",
            "text": "식품의약품안전처장 또는 특별자치시장·시장·군수·구청장은 영업자가 위반한 경우 영업정지 또는 과태료 감경 처분을 할 수 있다.",
        },
        {
            "eid": "e2",
            "kind": "law_article",
            "src_type": "LAW",
            "doc_id": "013704",
            "unit_key": "LAW:013704/제57조/제1항",
            "human_key": "금융소비자보호법/제57조/제1항",
            "doc": "LAW:013704",
            "law_name": "금융소비자 보호에 관한 법률",
            "law_level": "법률",
            "article": "제57조",
            "title": "과징금",
            "unit": "제1항",
            "effective": "2026-07-01",
            "url": "",
            "sha": "cccc3333dddd4444",
            "text": "금융위원회는 영업정지 및 과징금 부과·감경 기준을 대통령령으로 정한다.",
        },
        {
            "eid": "e3",
            "kind": "ordin_article",
            "src_type": "ORDIN",
            "doc_id": "9990002",
            "unit_key": "ORDIN:9990002/제2조",
            "human_key": "태백시가상가족지원조례/제2조",
            "doc": "ORDIN:9990002",
            "law_name": "태백시 가상가족 지원 조례",
            "law_level": "조례",
            "article": "제2조",
            "title": "정의",
            "unit": "본문",
            "effective": "2026-01-01",
            "url": "",
            "sha": "eeee5555ffff6666",
            "text": "태백시 가상가족 지원 대상은 태백시에 주소를 둔 가상가족으로 한다.",
        },
    ]
    view = [
        {
            "tag_id": "INQ-948~회신",
            "identity": "delegation::LAW:001805/제75조/제1항::S1",
            "category": "delegation",
            "unit_key": "LAW:001805/제75조/제1항",
            "state": "certified_g",
            "certified": True,
            "mech": "pass",
            "fields": {"rule": "영업정지·과태료 감경 기준은 시행령 별표에 따름", "agency": "가상부"},
            "cite": "ref: INQ-948 | 영업정지 및 과태료 감경은 시행령 별표 일반기준에 따라 2분의 1 범위에서 감경 가능.",
            "agency_cite": "ref: INQ-948 | 영업정지 및 과태료 감경은 시행령 별표 일반기준에 따라 2분의 1 범위에서 감경 가능.",
            "source_cite": "영업정지 또는 과태료 감경 처분을 할 수 있다.",
            "source": "소관부처 회신 INQ-948 (가상부)",
            "why": [],
        },
        {
            "tag_id": "delegation#01",
            "identity": "delegation::LAW:013704/제57조/제1항::S1",
            "category": "delegation",
            "unit_key": "LAW:013704/제57조/제1항",
            "state": "reviewed",
            "certified": True,
            "mech": "pass",
            "fields": {"to": "대통령령", "matter": "영업정지 및 과징금 감경 기준"},
            "cite": "영업정지 및 과징금 부과·감경 기준을 대통령령으로 정한다.",
            "source_cite": "영업정지 및 과징금 부과·감경 기준을 대통령령으로 정한다.",
            "agency_cite": "",
            "source": "금융소비자 보호에 관한 법률 제57조 제1항",
            "why": [],
        },
        {
            "tag_id": "INQ-938",
            "identity": "inquiry::ORDIN:9990002/제2조::S1",
            "category": "inquiry",
            "unit_key": "ORDIN:9990002/제2조",
            "state": "pending_agency_reply",
            "certified": False,
            "mech": "pass",
            "fields": {"agency_name": "강원특별자치도 태백시", "question_summary": "태백시 가상가족 지원 대상 범위"},
            "cite": "태백시 가상가족 지원 대상은 태백시에 주소를 둔 가상가족으로 한다.",
            "source": "태백시 가상가족 지원 조례 제2조",
            "why": [],
        },
    ]
    _write_jsonl(build / "ledger.jsonl", ledger)
    _write_jsonl(build / "view.jsonl", view)
    _write_jsonl(build / "certifications.jsonl", [])
    _write_jsonl(build / "inquiries.jsonl", [])
    certify.promote(build, versions)
    return versions


def _promote_tag_batch(
    canonical_root: Path,
    batch_name: str,
    ledger_rows: list[dict],
    view_rows: list[dict],
    *,
    prebuilt: bool = True,
) -> Path:
    bdir = canonical_root / batch_name
    build = bdir / "_build"
    versions = bdir / "versions"
    build.mkdir(parents=True, exist_ok=True)
    _write_jsonl(build / "ledger.jsonl", ledger_rows)
    _write_jsonl(build / "view.jsonl", view_rows)
    _write_jsonl(build / "certifications.jsonl", [])
    _write_jsonl(build / "inquiries.jsonl", [])
    ver_dir = certify.promote(build, versions, max_fail=0.5)
    if not prebuilt:
        dbp = ver_dir / "index.db"
        if dbp.exists():
            dbp.unlink()
    return bdir


def _promote_interp_batch(canonical_root: Path, base_versions: Path, batch_name: str = "expc_holding_v20") -> Path:
    _, base_vdir = cg.resolve_active_version_dir(base_versions)
    bdir = canonical_root / batch_name
    build = bdir / "_build"
    versions = bdir / "versions"
    build.mkdir(parents=True, exist_ok=True)
    for fn in ("ledger.jsonl", "view.jsonl", "certifications.jsonl", "inquiries.jsonl"):
        if (base_vdir / fn).exists():
            (build / fn).write_text((base_vdir / fn).read_text(encoding="utf-8"), encoding="utf-8")

    interp_rows = [
        {
            "doc_key": "EXPC:900001",
            "target": "expc",
            "serial_no": "900001",
            "kind": "expc",
            "source_layer": "official_expc",
            "source_role": expc_ingest.SOURCE_ROLE_OFFICIAL_INTERP,
            "interp_layer": "interp",
            "non_normative": True,
            "authority_tier": expc_ingest.AUTHORITY_TIER_EXPC,
            "authority_rank": 2,
            "title": "식품위생법상 영업정지 과태료 감경 적용 여부",
            "case_no": "26-0001",
            "interp_date": "2026-06-01",
            "interp_org": "법제처",
            "norm_interp_org": "법제처",
            "inquiry_org": "민원인",
            "query_summary": "영업정지 처분과 과태료 감경을 동시에 적용할 수 있는지 여부",
            "answer": "이 사안의 경우 영업정지 과태료 감경 대상에 해당합니다.",
            "reason": "법문 취지상 감경 사유가 인정됩니다.",
            "match_status": "matched_article",
            "primary_law_key": "LAW:001805",
            "primary_law_name": "식품위생법",
            "primary_article_key": "LAW:001805/제75조",
            "citations": [
                {
                    "law_key": "LAW:001805",
                    "article_key": "LAW:001805/제75조",
                    "law_name": "식품위생법",
                    "article": "제75조",
                    "is_primary": True,
                    "match_source": "title",
                    "confidence": "EXACT",
                }
            ],
            "holdings": [
                {
                    "holding": "긍정",
                    "q_conclusion_sentence": "이 사안의 경우 영업정지 과태료 감경 대상에 해당합니다.",
                    "condition": "",
                    "is_multi_query": False,
                    "q": "이 사안의 경우 영업정지 과태료 감경 대상에 해당합니다.",
                }
            ],
            "holding_count": 1,
            "holding_labels": ["긍정"],
            "sha256": "1111222233334444",
        },
        {
            "doc_key": "EXPC:900002",
            "target": "expc",
            "serial_no": "900002",
            "kind": "expc",
            "source_layer": "official_expc",
            "source_role": expc_ingest.SOURCE_ROLE_OFFICIAL_INTERP,
            "interp_layer": "interp",
            "non_normative": True,
            "authority_tier": expc_ingest.AUTHORITY_TIER_EXPC,
            "authority_rank": 2,
            "title": "동일 위반행위 과태료 감경 중복 적용 불가 여부",
            "case_no": "26-0002",
            "interp_date": "2026-06-05",
            "interp_org": "법제처",
            "norm_interp_org": "법제처",
            "inquiry_org": "민원인",
            "query_summary": "이미 과징금을 부과받은 사안에 과태료 중복 부과 가능 여부",
            "answer": "동일 위반행위에 대해 과태료를 중복 부과할 수 없습니다.",
            "reason": "이중처벌 금지 원칙상 불가합니다.",
            "match_status": "matched_article",
            "primary_law_key": "LAW:001805",
            "primary_law_name": "식품위생법",
            "primary_article_key": "LAW:001805/제75조",
            "citations": [
                {
                    "law_key": "LAW:001805",
                    "article_key": "LAW:001805/제75조",
                    "law_name": "식품위생법",
                    "article": "제75조",
                    "is_primary": True,
                    "match_source": "title",
                    "confidence": "EXACT",
                }
            ],
            "holdings": [
                {
                    "holding": "부정",
                    "q_conclusion_sentence": "동일 위반행위에 대해 과태료를 중복 부과할 수 없습니다.",
                    "condition": "",
                    "is_multi_query": False,
                    "q": "동일 위반행위에 대해 과태료를 중복 부과할 수 없습니다.",
                }
            ],
            "holding_count": 1,
            "holding_labels": ["부정"],
            "sha256": "5555666677778888",
        },
        {
            "doc_key": "EXPC:900003",
            "target": "expc",
            "serial_no": "900003",
            "kind": "expc",
            "source_layer": "official_expc",
            "source_role": expc_ingest.SOURCE_ROLE_OFFICIAL_INTERP,
            "interp_layer": "interp",
            "non_normative": True,
            "authority_tier": expc_ingest.AUTHORITY_TIER_EXPC,
            "authority_rank": 2,
            "title": "소상공인 지원 조건부 적용 여부",
            "case_no": "26-0003",
            "interp_date": "2026-06-10",
            "interp_org": "법제처",
            "norm_interp_org": "법제처",
            "inquiry_org": "중소벤처기업부",
            "query_summary": "소상공인 영업정지 감경 특례가 예외 요건 충족 시 적용되는지 여부",
            "answer": "법정 요건을 모두 갖춘 경우에 한하여 영업정지 감경 특례가 적용됩니다.",
            "reason": "단서 조항 충족이 필요합니다.",
            "match_status": "matched_law",
            "primary_law_key": "LAW:013704",
            "primary_law_name": "금융소비자 보호에 관한 법률",
            "primary_article_key": "",
            "citations": [
                {
                    "law_key": "LAW:013704",
                    "article_key": "",
                    "law_name": "금융소비자 보호에 관한 법률",
                    "article": "",
                    "is_primary": True,
                    "match_source": "title",
                    "confidence": "EXACT",
                }
            ],
            "holdings": [
                {
                    "holding": "조건부",
                    "q_conclusion_sentence": "법정 요건을 모두 갖춘 경우에 한하여 영업정지 감경 특례가 적용됩니다.",
                    "condition": "법정 요건 모두 충족 시",
                    "is_multi_query": False,
                    "q": "법정 요건을 모두 갖춘 경우에 한하여 영업정지 감경 특례가 적용됩니다.",
                }
            ],
            "holding_count": 1,
            "holding_labels": ["조건부"],
            "sha256": "9999aaaabbbbcccc",
        },
    ]
    _write_jsonl(build / "interp.jsonl", interp_rows)
    certify.promote(build, versions)
    return bdir


def _promote_press_batch(canonical_root: Path, base_versions: Path, batch_name: str = "press_policy_meta") -> Path:
    _, base_vdir = cg.resolve_active_version_dir(base_versions)
    bdir = canonical_root / batch_name
    build = bdir / "_build"
    versions = bdir / "versions"
    build.mkdir(parents=True, exist_ok=True)
    for fn in ("ledger.jsonl", "view.jsonl", "certifications.jsonl", "inquiries.jsonl"):
        if (base_vdir / fn).exists():
            (build / fn).write_text((base_vdir / fn).read_text(encoding="utf-8"), encoding="utf-8")

    press_rows = [
        {
            "unit_key": "PRESS:880001/body",
            "doc_key": "PRESS:880001",
            "news_item_id": "880001",
            "loc": "body",
            "human_key": "PRESS:식약처-영업정지-감경-보도",
            "title": "식약처, 소상공인 영업정지 과태료 감경 제도 홍보 보도자료",
            "pub_date": "2026-11-15",
            "raw_ministry": "식품의약품안전처",
            "norm_agency": "식품의약품안전처",
            "agencies": ["식품의약품안전처"],
            "original_url": "https://example.invalid/press/880001",
            "is_stub": False,
            "source_role": press_ingest.SOURCE_ROLE,
            "non_binding": True,
            "sha": "presssha88000100",
            "body": "식품의약품안전처는 소상공인 부담 완화를 위해 영업정지 과태료 감경 및 신청 절차를 안내하는 보도자료를 배포했다.",
        }
    ]
    _write_jsonl(build / "press.jsonl", press_rows)
    certify.promote(build, versions)
    return bdir


def _build_synthetic_7batch_fixture(tmp_root: Path) -> tuple[Path, Path, Path]:
    """4계층 전체(기본 원장 + 태그 정본 + 조례/복지로 지자체 + EXPC 해석층 + PRESS 보도자료)를 구성한다."""
    base_versions = _make_base_governance(tmp_root)
    canon_root = tmp_root / "canonical"
    canon_root.mkdir(parents=True, exist_ok=True)

    # 1) sanction_detail (전국 법령 checked + 노출되면 안 되는 draft 1건)
    _promote_tag_batch(
        canon_root,
        "sanction_detail",
        ledger_rows=[
            {
                "eid": "s1",
                "kind": "law_article",
                "src_type": "LAW",
                "unit_key": "LAW:003802/제별표4/제1호",
                "human_key": "산업표준화법시행령/제별표4/제1호",
                "law_name": "산업표준화법 시행령",
                "law_level": "대통령령",
                "article": "제별표4",
                "unit": "제1호",
                "effective": "2026-01-01",
                "sha": "sanc0001",
                "text": "영업정지 및 과태료 감경 사유가 있는 경우 2분의 1 범위에서 감경할 수 있다.",
            },
            {
                "eid": "s2",
                "kind": "law_article",
                "src_type": "LAW",
                "unit_key": "LAW:009999/제1조/제1항",
                "human_key": "주민조례발안에관한법률/제1조/제1항",
                "law_name": "주민조례발안에 관한 법률",
                "law_level": "법률",
                "article": "제1조",
                "unit": "제1항",
                "effective": "2026-01-01",
                "sha": "sanc0002",
                "text": "주민조례청구 절차에 관한 전국 공통 법률 기준을 규정한다.",
            },
        ],
        view_rows=[
            {
                "tag_id": "sanction#1",
                "identity": "sanction_detail::LAW:003802/제별표4/제1호::S1",
                "category": "sanction_detail",
                "unit_key": "LAW:003802/제별표4/제1호",
                "state": "checked",
                "certified": False,
                "mech": "pass",
                "fields": {"category": "감경·면제", "sanction_type": "영업정지·과태료 감경"},
                "cite": "영업정지 및 과태료 감경 사유가 있는 경우 2분의 1 범위에서 감경할 수 있다.",
                "source": "산업표준화법 시행령 별표4 제1호",
                "why": [],
            },
            {
                "tag_id": "sanction#draft_hidden",
                "identity": "sanction_detail::LAW:003802/제별표4/제1호::DRAFT",
                "category": "sanction_detail",
                "unit_key": "LAW:003802/제별표4/제1호",
                "state": "draft",
                "certified": False,
                "mech": "fail",
                "fields": {"category": "초안감경", "sanction_type": "미검증초안"},
                "cite": "영업정지 과태료 감경 초안",
                "source": "산업표준화법 시행령 별표4 초안",
                "why": ["mech_fail"],
            },
            {
                "tag_id": "sanction#national_ordin_law",
                "identity": "sanction_detail::LAW:009999/제1조/제1항::S1",
                "category": "sanction_detail",
                "unit_key": "LAW:009999/제1조/제1항",
                "state": "checked",
                "certified": False,
                "mech": "pass",
                "fields": {"category": "주민조례청구", "sanction_type": "전국법률"},
                "cite": "주민조례청구 절차에 관한 전국 공통 법률 기준을 규정한다.",
                "source": "주민조례발안에 관한 법률 제1조 제1항",
                "why": [],
            },
        ],
    )

    # 2) ordin_annex_forms (100% 지자체 조례 별지서식 — 천안시 / 서울 중구 / 부산 중구)
    _promote_tag_batch(
        canon_root,
        "ordin_annex_forms",
        ledger_rows=[
            {
                "eid": "o1",
                "kind": "ordin_annex_form",
                "src_type": "ORDANNEX",
                "unit_key": "ORDANNEX:2156727:1001/form",
                "law_name": "천안시 농수산물도매시장 관리ㆍ운영 조례",
                "law_level": "조례서식",
                "org": "충청남도 천안시",
                "article": "[별지 제1호서식]",
                "unit": "form",
                "effective": "",
                "sha": "ord0001",
                "text": "천안시 도매시장법인 지정 신청서 성명 주소 첨부서류 제출",
            },
            {
                "eid": "o2",
                "kind": "ordin_annex_form",
                "src_type": "ORDANNEX",
                "unit_key": "ORDANNEX:3000001:2001/form",
                "law_name": "서울특별시 중구 전통시장 지원 조례",
                "law_level": "조례서식",
                "org": "서울특별시 중구",
                "article": "[별지 제1호서식]",
                "unit": "form",
                "effective": "",
                "sha": "ord0002",
                "text": "서울 중구 전통시장 시설현대화 신청서 성명 주소 제출",
            },
            {
                "eid": "o3",
                "kind": "ordin_annex_form",
                "src_type": "ORDANNEX",
                "unit_key": "ORDANNEX:4000001:3001/form",
                "law_name": "부산광역시 중구 전통시장 지원 조례",
                "law_level": "조례서식",
                "org": "부산광역시 중구",
                "article": "[별지 제1호서식]",
                "unit": "form",
                "effective": "",
                "sha": "ord0003",
                "text": "부산 중구 전통시장 시설현대화 신청서 성명 주소 제출",
            },
        ],
        view_rows=[
            {
                "tag_id": "ordform#cheonan",
                "identity": "forms_fields::ORDANNEX:2156727:1001/form::S1",
                "category": "forms_fields",
                "unit_key": "ORDANNEX:2156727:1001/form",
                "state": "checked",
                "certified": False,
                "mech": "pass",
                "fields": {"kind": "첨부 서류", "value": "법인등기부등본", "target": "국민·기업"},
                "cite": "천안시 도매시장법인 지정 신청서 성명 주소 첨부서류 제출",
                "source": "천안시 농수산물도매시장 관리ㆍ운영 조례 [별지 제1호서식]",
                "why": [],
            },
            {
                "tag_id": "ordform#seoul_junggu",
                "identity": "forms_fields::ORDANNEX:3000001:2001/form::S1",
                "category": "forms_fields",
                "unit_key": "ORDANNEX:3000001:2001/form",
                "state": "checked",
                "certified": False,
                "mech": "pass",
                "fields": {"kind": "입력 칸", "value": "상인회 명칭(서울 중구)"},
                "cite": "서울 중구 전통시장 시설현대화 신청서 성명 주소 제출",
                "source": "서울특별시 중구 전통시장 지원 조례 [별지 제1호서식]",
                "why": [],
            },
            {
                "tag_id": "ordform#busan_junggu",
                "identity": "forms_fields::ORDANNEX:4000001:3001/form::S1",
                "category": "forms_fields",
                "unit_key": "ORDANNEX:4000001:3001/form",
                "state": "checked",
                "certified": False,
                "mech": "pass",
                "fields": {"kind": "입력 칸", "value": "상인회 명칭(부산 중구)"},
                "cite": "부산 중구 전통시장 시설현대화 신청서 성명 주소 제출",
                "source": "부산광역시 중구 전통시장 지원 조례 [별지 제1호서식]",
                "why": [],
            },
        ],
    )

    # 3) bokjiro_minwon_std (중앙 BOKJI:C 1건 + 지자체 BOKJI:L 옥천군 1건)
    _promote_tag_batch(
        canon_root,
        "bokjiro_minwon_std",
        ledger_rows=[
            {
                "eid": "b1",
                "kind": "bokjiro_service",
                "src_type": "BOKJI",
                "unit_key": "BOKJI:C:WLF00000100/card",
                "law_name": "전국 청년 월세 한시 특별지원",
                "law_level": "복지로(중앙)",
                "article": "card",
                "unit": "card",
                "effective": "",
                "sha": "bokji001",
                "text": "[서비스명] 전국 청년 월세 한시 특별지원 [소관기관명] 국토교통부 [신청방법] 복지로 온라인 신청",
            },
            {
                "eid": "b2",
                "kind": "bokjiro_service",
                "src_type": "BOKJI",
                "unit_key": "BOKJI:L:WLF00004004/card",
                "law_name": "청년 월세 지원",
                "law_level": "복지로(지자체)",
                "article": "card",
                "unit": "card",
                "effective": "",
                "sha": "bokji002",
                "text": "[서비스명] 청년 월세 지원 [소관기관명] 충청북도 옥천군 미래전략국 성장정책과 [신청방법] 방문 신청",
            },
        ],
        view_rows=[
            {
                "tag_id": "bokji#central",
                "identity": "minwon_std::BOKJI:C:WLF00000100/card::S1",
                "category": "minwon_std",
                "unit_key": "BOKJI:C:WLF00000100/card",
                "state": "checked",
                "certified": False,
                "mech": "pass",
                "fields": {"kind": "신청방법", "value": "인터넷(복지로)"},
                "cite": "전국 청년 월세 한시 특별지원 복지로 온라인 신청",
                "source": "전국 청년 월세 한시 특별지원 card",
                "why": [],
            },
            {
                "tag_id": "bokji#okcheon",
                "identity": "minwon_std::BOKJI:L:WLF00004004/card::S1",
                "category": "minwon_std",
                "unit_key": "BOKJI:L:WLF00004004/card",
                "state": "checked",
                "certified": False,
                "mech": "pass",
                "fields": {"kind": "신청방법", "value": "방문", "condition": "옥천군청 성장정책과 방문"},
                "cite": "청년 월세 지원 옥천군청 방문 신청",
                "source": "청년 월세 지원 card",
                "why": [],
            },
        ],
    )

    # 4) Tier 3: expc_holding_v20
    _promote_interp_batch(canon_root, base_versions, "expc_holding_v20")

    # 5) Tier 4: press_policy_meta
    _promote_press_batch(canon_root, base_versions, "press_policy_meta")

    manifest_path = tmp_root / "canonical_manifest.json"
    manifest = {
        "batches": {
            "sanction_detail": {"batch": "sanction_detail", "kind": "tags", "schema_version": "sanction_detail@1.5"},
            "ordin_annex_forms": {"batch": "ordin_annex_forms", "kind": "tags", "schema_version": "forms-fields@0.2"},
            "bokjiro_minwon_std": {"batch": "bokjiro_minwon_std", "kind": "tags", "schema_version": "minwon-std@0.1"},
            "expc_holding_v20": {"batch": "expc_holding_v20", "kind": "interp", "schema_version": "expc_holding@2.0"},
            "press_policy_meta": {"batch": "press_policy_meta", "kind": "press", "schema_version": "PRESS context_only"},
        }
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return base_versions, canon_root, manifest_path


class TestAutoRAG4TierInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.base_versions, self.canon_root, self.manifest_path = _build_synthetic_7batch_fixture(self.tmp_root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1_four_tier_authority_order_and_interp_badges(self) -> None:
        """Tier 1(공식회신/법령규범) > Tier 2(검증태그정본, draft 제외) > Tier 3(법제처해석 Positive/Negative/Conditional) 순서 불변식."""
        idx = serve.FTSIndex(
            versions_dir=self.base_versions,
            canonical_root=self.canon_root,
            canonical_manifest=self.manifest_path,
        )
        try:
            res = idx.search_4tier("영업정지 과태료 감경", k=10, tier1_k=3, tier2_k=3, tier3_k=3, max_tokens=2000)
            cards = res["results"]
            tiers = [c["tier"] for c in cards]
            self.assertEqual(tiers, sorted(tiers), msg=f"4계층 권위 순서 위반: {tiers}")
            self.assertIn(1, tiers)
            self.assertIn(2, tiers)
            self.assertIn(3, tiers)
            self.assertNotIn(4, tiers)

            # Tier 1 내부: certified_g가 reviewed보다 선행
            t1 = [c for c in cards if c["tier"] == 1]
            self.assertEqual(t1[0]["state"], "certified_g")
            self.assertEqual(t1[0]["badge"], serve.TIER1_BADGE)

            # Tier 2: checked만 노출, draft(미검증초안) 완전 차단
            t2 = [c for c in cards if c["tier"] == 2]
            self.assertTrue(all(c["state"] == "checked" for c in t2))
            self.assertTrue(all(c["badge"] == serve.TIER2_BADGE for c in t2))
            self.assertFalse(any("미검증초안" in c.get("fact", "") for c in t2))

            # Tier 3: [법제처해석 Positive/Negative/Conditional] 명시 + 비규범 격리 + [iN] ref
            t3 = [c for c in cards if c["tier"] == 3]
            self.assertTrue(t3)
            for c in t3:
                self.assertTrue(c["non_normative"])
                self.assertEqual(c["source_role"], cg.SOURCE_ROLE_OFFICIAL_INTERP)
                self.assertTrue(c["ref"].startswith("i"))
                self.assertRegex(c["badge"], r"^\[법제처해석 (Positive|Negative|Conditional|Guidance)(/[A-Za-z]+)*\]$")

            # 모든 극성(Positive/Negative/Conditional) 배지 변환 단위 검증
            self.assertEqual(serve.interp_authority_badge("moleg_expc", [{"holding": "긍정"}]), ("[법제처해석 Positive]", "Positive"))
            self.assertEqual(serve.interp_authority_badge("moleg_expc", [{"holding": "부정"}]), ("[법제처해석 Negative]", "Negative"))
            self.assertEqual(serve.interp_authority_badge("moleg_expc", [{"holding": "조건부"}]), ("[법제처해석 Conditional]", "Conditional"))
        finally:
            idx.close()

    def test_2_press_hidden_by_default_and_separate_on_explicit_request(self) -> None:
        """Tier 4 보도자료(context_only)는 기본 검색 100% 숨김, include_context=True 시에만 별도 구획으로 노출."""
        idx = serve.FTSIndex(
            versions_dir=self.base_versions,
            canonical_root=self.canon_root,
            canonical_manifest=self.manifest_path,
        )
        try:
            # 기본 검색: 보도자료 100% 숨김 (심지어 '보도자료 홍보'를 직접 물어도 숨김!)
            default_res = idx.search_4tier("소상공인 영업정지 과태료 감경 보도자료 홍보", max_tokens=2000)
            self.assertFalse(default_res["include_context"])
            self.assertNotIn("context_only", default_res)
            self.assertEqual(default_res["tier_counts"]["tier4_context"], 0)
            self.assertTrue(all(c["tier"] != 4 for c in default_res["results"]))
            self.assertTrue(all(not str(c.get("unit_key", "")).startswith("PRESS:") for c in default_res["results"]))
            # 기본 검색에서는 press SQLite 핸들이 아예 열리지 않아야 함
            self.assertIsNone(idx._canonical.batches["press_policy_meta"]._conn)

            # 명시적 include_context=True: 별도 context_only 구획으로만 노출, results에는 여전히 0건
            ctx_res = idx.search_4tier(
                "소상공인 영업정지 과태료 감경 보도자료",
                include_context=True,
                max_tokens=2000,
            )
            self.assertTrue(ctx_res["include_context"])
            self.assertIn("context_only", ctx_res)
            self.assertIn("context_only_notice", ctx_res)
            self.assertTrue(all(c["tier"] != 4 for c in ctx_res["results"]))
            ctx_cards = ctx_res["context_only"]
            self.assertGreaterEqual(len(ctx_cards), 1)
            self.assertEqual(ctx_cards[0]["tier"], 4)
            self.assertEqual(ctx_cards[0]["badge"], serve.TIER4_CONTEXT_BADGE)
            self.assertTrue(ctx_cards[0]["non_binding"])
            self.assertFalse(ctx_cards[0]["binding"])
            self.assertEqual(ctx_cards[0]["source_role"], cg.SOURCE_ROLE_CONTEXT_ONLY)
            self.assertTrue(ctx_cards[0]["ref"].startswith("c"))
        finally:
            idx.close()

    def test_3_ordinance_and_local_gov_region_isolation_invariant(self) -> None:
        """조례·지자체(ORDIN / ORDANNEX / BOKJI:L)는 region 미지정 시 100% 격리, 지정 시 일치 지역만 노출."""
        idx = serve.FTSIndex(
            versions_dir=self.base_versions,
            canonical_root=self.canon_root,
            canonical_manifest=self.manifest_path,
        )
        try:
            # 1) 지역 미지정: 천안시·옥천군·태백시 조례/지자체 항목 0건 노출, 전국 법령·중앙 복지로만 노출
            no_reg = idx.search_4tier("천안시 도매시장 신청서 청년 월세 지원 태백시 가상가족", max_tokens=2000)
            self.assertTrue(no_reg["region_isolation"]["local_isolated"])
            self.assertIn("ordin_annex_forms", no_reg["region_isolation"]["skipped_local_batches"])
            for c in no_reg["results"]:
                uk = str(c.get("unit_key") or "")
                self.assertFalse(uk.startswith(("ORDIN:", "ORDANNEX:", "BOKJI:L:")), msg=f"미지정 지역 누출: {c}")
            # 중앙 복지로(BOKJI:C)는 지역 미지정에서도 정상 노출
            self.assertTrue(any(c.get("unit_key") == "BOKJI:C:WLF00000100/card" for c in no_reg["results"]))

            # 2) 전국 법률명('주민조례발안에 관한 법률')은 '조례' 글자가 있어도 오차단되지 않음
            nat_law = idx.search_4tier("주민조례발안에 관한 법률 주민조례청구", max_tokens=2000)
            self.assertTrue(any(c.get("unit_key") == "LAW:009999/제1조/제1항" for c in nat_law["results"]))

            # 3) 지역='충남 천안시' 지정: 천안시 별지서식만 노출, 서울/부산/옥천군 미노출
            cheonan = idx.search_4tier("도매시장 신청서 첨부서류", region="충남 천안시", max_tokens=2000)
            self.assertFalse(cheonan["region_isolation"]["local_isolated"])
            local_uks = [c["unit_key"] for c in cheonan["results"] if str(c.get("unit_key", "")).startswith(("ORDIN:", "ORDANNEX:", "BOKJI:L:"))]
            self.assertIn("ORDANNEX:2156727:1001/form", local_uks)
            self.assertNotIn("ORDANNEX:3000001:2001/form", local_uks)
            self.assertNotIn("ORDANNEX:4000001:3001/form", local_uks)

            # 4) 지역='옥천군' 지정: 옥천군 지자체 복지로(BOKJI:L) 노출, 타 지자체 미노출
            okcheon = idx.search_4tier("청년 월세 지원 신청", region="옥천군", max_tokens=2000)
            self.assertTrue(any(c.get("unit_key") == "BOKJI:L:WLF00004004/card" for c in okcheon["results"]))

            # 5) 동명 자치구 교차 오염 차단: '부산 중구' 질의에 '서울 중구' 절대 미노출
            busan_jg = idx.search_4tier("전통시장 시설현대화 신청서", region="부산 중구", max_tokens=2000)
            busan_uks = {c.get("unit_key") for c in busan_jg["results"]}
            self.assertIn("ORDANNEX:4000001:3001/form", busan_uks)
            self.assertNotIn("ORDANNEX:3000001:2001/form", busan_uks)

            seoul_jg = idx.search_4tier("전통시장 시설현대화 신청서", region="서울 중구", max_tokens=2000)
            seoul_uks = {c.get("unit_key") for c in seoul_jg["results"]}
            self.assertIn("ORDANNEX:3000001:2001/form", seoul_uks)
            self.assertNotIn("ORDANNEX:4000001:3001/form", seoul_uks)
        finally:
            idx.close()

    def test_4_strict_token_budget_cap(self) -> None:
        """초경량 팩트카드 총 토큰 수가 모든 예산 상한(150~1200 tok)에서 단 한 건도 초과하지 않음을 검증."""
        idx = serve.FTSIndex(
            versions_dir=self.base_versions,
            canonical_root=self.canon_root,
            canonical_manifest=self.manifest_path,
        )
        try:
            for budget in (150, 260, 450, 800, 1200):
                for inc_ctx in (False, True):
                    res = idx.search_4tier(
                        "영업정지 과태료 감경 소상공인",
                        k=12,
                        tier1_k=5,
                        tier2_k=5,
                        tier3_k=4,
                        include_context=inc_ctx,
                        max_tokens=budget,
                    )
                    tb = res["token_budget"]
                    self.assertTrue(tb["within_budget"], msg=f"budget={budget}, inc_ctx={inc_ctx}, tb={tb}")
                    self.assertLessEqual(tb["used_tokens"], budget)
                    # 실제 직렬화 토큰 재검증
                    actual = serve.estimate_json_tokens(res["results"]) + (
                        serve.estimate_json_tokens(res.get("context_only") or []) if inc_ctx else 0
                    )
                    self.assertLessEqual(actual, budget)

            # 초저예산(180 tok)에서는 Tier 1 우선권 보존 + 하위 계층 절삭
            tight = idx.search_4tier("영업정지 과태료 감경", max_tokens=180)
            self.assertGreater(tight["token_budget"]["dropped_by_budget"], 0)
            if tight["results"]:
                self.assertEqual(tight["results"][0]["tier"], 1)
        finally:
            idx.close()

    def test_5_clean_clone_graceful_fallback_and_partial_recovery(self) -> None:
        """runs/canonical/ 미존재 클린 클론 환경 및 손상 배치 존재 시 오류 없이 기본 원장만으로 우아하게 폴백."""
        missing_root = self.tmp_root / "nonexistent_canonical_dir"
        idx = serve.FTSIndex(
            versions_dir=self.base_versions,
            canonical_root=missing_root,
            canonical_manifest=self.manifest_path,
        )
        try:
            st = idx.canonical_status()
            self.assertEqual(st["mode"], "fallback_base_only")
            self.assertTrue(st["manifest_loaded"])
            self.assertEqual(st["loaded_count"], 0)
            self.assertEqual(st["missing_count"], 5)

            # 클린 환경에서도 4계층 검색이 예외 없이 Tier 1 기본 원장으로 정상 동작
            res = idx.search_4tier("영업정지 과태료 감경", include_context=True)
            self.assertGreaterEqual(res["tier_counts"]["tier1_normative"], 1)
            self.assertEqual(res["tier_counts"]["tier2_checked"], 0)
            self.assertEqual(res["tier_counts"]["tier3_interp"], 0)
            self.assertEqual(res["tier_counts"]["tier4_context"], 0)
            self.assertEqual(res["canonical_status"]["mode"], "fallback_base_only")
        finally:
            idx.close()

        # 부분 정본 + 손상 ACTIVE 폴더가 섞여 있어도 크래시하지 않고 정상 배치만 서빙
        partial_root = self.tmp_root / "partial_canonical"
        partial_root.mkdir()
        broken_dir = partial_root / "sanction_detail" / "versions"
        broken_dir.mkdir(parents=True)
        (broken_dir / "ACTIVE").write_text("99999999_broken\n", encoding="utf-8")
        _promote_interp_batch(partial_root, self.base_versions, "expc_holding_v20")

        idx_p = serve.FTSIndex(
            versions_dir=self.base_versions,
            canonical_root=partial_root,
            canonical_manifest=self.manifest_path,
        )
        try:
            st_p = idx_p.canonical_status()
            self.assertEqual(st_p["mode"], "partial")
            self.assertEqual(st_p["loaded_count"], 1)
            res_p = idx_p.search_4tier("영업정지 과태료 감경")
            self.assertGreaterEqual(res_p["tier_counts"]["tier1_normative"], 1)
            self.assertGreaterEqual(res_p["tier_counts"]["tier3_interp"], 1)
        finally:
            idx_p.close()

    def test_6_custom_promoted_canonical_batch_autodiscovery_and_extra_dir(self) -> None:
        """canonical_manifest.json에 없는 사용자 커스텀 승격 정본(prebuilt 및 JSONL 폴백) 자동 적재·조회."""
        # 1) runs/canonical/ 아래 미등록 커스텀 정본(prebuilt index.db)
        _promote_tag_batch(
            self.canon_root,
            "my_agency_custom_tags",
            ledger_rows=[
                {
                    "eid": "c1",
                    "kind": "law_article",
                    "src_type": "LAW",
                    "unit_key": "LAW:099111/제10조/제1항",
                    "law_name": "인공지능 공공서비스 특례법",
                    "law_level": "법률",
                    "article": "제10조",
                    "unit": "제1항",
                    "effective": "2026-12-01",
                    "sha": "cust0001",
                    "text": "공공기관은 자율형 온톨로지 검수 체계를 도입하여 민원 서류를 감축할 수 있다.",
                }
            ],
            view_rows=[
                {
                    "tag_id": "custom#1",
                    "identity": "custom_policy::LAW:099111/제10조/제1항::S1",
                    "category": "custom_policy",
                    "unit_key": "LAW:099111/제10조/제1항",
                    "state": "checked",
                    "certified": False,
                    "mech": "pass",
                    "fields": {"policy": "자율형 온톨로지 검수 민원서류 감축"},
                    "cite": "공공기관은 자율형 온톨로지 검수 체계를 도입하여 민원 서류를 감축할 수 있다.",
                    "source": "인공지능 공공서비스 특례법 제10조 제1항",
                    "why": [],
                }
            ],
        )

        # 2) 외부 --canonical-dir 경로의 JSONL-only(index.db 미빌드) 커스텀 정본
        extra_parent = self.tmp_root / "user_extra_batches"
        extra_batch = _promote_tag_batch(
            extra_parent,
            "external_subsidy_v1",
            ledger_rows=[
                {
                    "eid": "x1",
                    "kind": "law_article",
                    "src_type": "LAW",
                    "unit_key": "LAW:099222/제5조/제1항",
                    "law_name": "친환경 농어촌 보조금법",
                    "law_level": "법률",
                    "article": "제5조",
                    "unit": "제1항",
                    "effective": "2026-12-01",
                    "sha": "ext0001",
                    "text": "저탄소 스마트팜 설비 보조금 신청은 매년 3월 말까지 접수한다.",
                }
            ],
            view_rows=[
                {
                    "tag_id": "ext#1",
                    "identity": "subsidy_v1::LAW:099222/제5조/제1항::S1",
                    "category": "subsidy_v1",
                    "unit_key": "LAW:099222/제5조/제1항",
                    "state": "checked",
                    "certified": False,
                    "mech": "pass",
                    "fields": {"deadline": "매년 3월 말", "target": "저탄소 스마트팜"},
                    "cite": "저탄소 스마트팜 설비 보조금 신청은 매년 3월 말까지 접수한다.",
                    "source": "친환경 농어촌 보조금법 제5조 제1항",
                    "why": [],
                }
            ],
            prebuilt=False,
        )

        idx = serve.FTSIndex(
            versions_dir=self.base_versions,
            canonical_root=self.canon_root,
            canonical_manifest=self.manifest_path,
            extra_canonical_dirs=[extra_batch],
        )
        try:
            st = idx.canonical_status()
            self.assertIn("my_agency_custom_tags", st["custom_batches"])
            self.assertIn("external_subsidy_v1", st["custom_batches"])

            r1 = idx.search_4tier("자율형 온톨로지 검수 민원 서류 감축")
            self.assertTrue(any(c.get("batch") == "my_agency_custom_tags" and c["tier"] == 2 for c in r1["results"]))

            r2 = idx.search_4tier("저탄소 스마트팜 설비 보조금 3월")
            self.assertTrue(any(c.get("batch") == "external_subsidy_v1" and c["tier"] == 2 for c in r2["results"]))
        finally:
            idx.close()

    def test_7_mcp_tools_and_check_citations_tier_guards(self) -> None:
        """MCP search_4tier/search_interp/lookup_interp_by_law/canonical_status 및 check_citations 규범층 보호 검증."""
        idx = serve.FTSIndex(
            versions_dir=self.base_versions,
            canonical_root=self.canon_root,
            canonical_manifest=self.manifest_path,
        )
        try:
            app = serve.MCPApp(idx)
            # 1) canonical_status
            st = app.call_tool("canonical_status", {})
            self.assertEqual(st["mode"], "full")
            self.assertEqual(st["loaded_count"], 5)

            # 2) search_4tier + check_citations(Tier 1 및 Tier 2 [eN] 통과 검증)
            s4 = app.call_tool("search_4tier", {"query": "영업정지 과태료 감경", "session_id": "s4-mcp", "max_tokens": 1800})
            self.assertNotIn("error", s4)
            t1_ref = next(c["ref"] for c in s4["results"] if c["tier"] == 1)
            t2_ref = next(c["ref"] for c in s4["results"] if c["tier"] == 2)
            cit = app.call_tool(
                "check_citations",
                {
                    "answer": (
                        f"영업정지 및 과태료 감경은 시행령 별표 일반기준에 따라 감경할 수 있습니다 [{t1_ref}]. "
                        f"산업표준화법 시행령상 감경 사유가 있으면 2분의 1 범위에서 감경할 수 있습니다 [{t2_ref}]."
                    ),
                    "query_id": s4["query_id"],
                    "session_id": "s4-mcp",
                },
            )
            self.assertTrue(cit["ok"], msg=cit)

            # 3) Tier 3(비규범 해석층)을 규범 근거 [eN]으로 강제 주입하면 check_citations가 차단해야 함
            fake_issued = {
                "e99": {
                    "ref": "e99",
                    "kind": "interp",
                    "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
                    "interp_layer": "interp",
                    "non_normative": True,
                    "unit_key": "EXPC:900001",
                    "cite": "영업정지 과태료 감경 대상에 해당합니다.",
                }
            }
            rep = serve.check_citations("영업정지 과태료 감경 대상에 해당합니다 [e99].", fake_issued)
            self.assertFalse(rep[0]["ok"])
            self.assertTrue(any("행정청 해석층" in iss for iss in rep[0]["issues"]))

            # 4) search_interp & lookup_interp_by_law
            si = app.call_tool("search_interp", {"query": "영업정지 과태료 감경", "k": 5})
            self.assertGreaterEqual(len(si["results"]), 1)
            self.assertTrue(si["non_normative"])
            lk = app.call_tool("lookup_interp_by_law", {"law_key": "LAW:001805/제75조", "limit": 5})
            self.assertGreaterEqual(len(lk["results"]), 2)
            self.assertTrue(all(r["authority_badge"].startswith("[법제처해석 ") for r in lk["results"]))

            # 5) 적대적 입력 검증
            bad_tok = app.call_tool("search_4tier", {"query": "과태료", "max_tokens": 10})
            self.assertIn("error", bad_tok)
            bad_bool = app.call_tool("search_4tier", {"query": "과태료", "max_tokens": True})
            self.assertIn("error", bad_bool)
        finally:
            idx.close()

    def test_8_live_repo_7_canonical_corpora_smoke(self) -> None:
        """로컬 7대 승격 정본(runs/canonical/)이 존재할 때 실데이터 4계층 통합 조회 + CLI 왕복을 검증한다."""
        live_versions = ROOT / "data" / "governance" / "versions"
        live_canon = ROOT / "runs" / "canonical"
        live_manifest = ROOT / "data" / "governance" / "canonical_manifest.json"
        if not (live_versions / "ACTIVE").is_file() or not live_canon.is_dir():
            self.skipTest("로컬 runs/canonical 미존재 환경(클린 클론)")

        idx = serve.FTSIndex(
            versions_dir=live_versions,
            canonical_root=live_canon,
            canonical_manifest=live_manifest,
        )
        try:
            st = idx.canonical_status()
            self.assertEqual(st["mode"], "full")
            self.assertGreaterEqual(st["loaded_count"], 7)

            # 1) 기본 4계층 조회: Tier 1+2+3 정렬, 보도자료 숨김, 조례 격리, 토큰 예산 준수
            q1 = idx.search_4tier("영업정지 과태료 감경", max_tokens=1200)
            tiers = [c["tier"] for c in q1["results"]]
            self.assertEqual(tiers, sorted(tiers))
            self.assertGreaterEqual(q1["tier_counts"]["tier1_normative"], 1)
            self.assertGreaterEqual(q1["tier_counts"]["tier2_checked"], 1)
            self.assertGreaterEqual(q1["tier_counts"]["tier3_interp"], 1)
            self.assertEqual(q1["tier_counts"]["tier4_context"], 0)
            self.assertNotIn("context_only", q1)
            self.assertTrue(q1["token_budget"]["within_budget"])
            self.assertLessEqual(q1["token_budget"]["used_tokens"], 1200)
            for c in q1["results"]:
                self.assertFalse(str(c.get("unit_key", "")).startswith(("ORDIN:", "ORDANNEX:", "BOKJI:L:")))

            # 2) 지역 지정 실데이터 검증(천안시 조례별지서식 & 옥천군 복지로)
            q_ca = idx.search_4tier("신청서 성명 주소 첨부 서류", region="충남 천안시", max_tokens=1200)
            self.assertTrue(any(c.get("batch") == "ordin_annex_forms" and "천안" in c.get("region", "") for c in q_ca["results"]))
            q_ok = idx.search_4tier("청년 월세 지원", region="옥천군", max_tokens=1200)
            self.assertTrue(any(c.get("batch") == "bokjiro_minwon_std" and "옥천" in c.get("region", "") for c in q_ok["results"]))

            # 3) 명시적 include_context=True 시 Tier 4 보도자료 별도 구획 노출
            q_ctx = idx.search_4tier("소상공인 지원 사업", include_context=True, max_tokens=900)
            self.assertGreaterEqual(len(q_ctx.get("context_only") or []), 1)
            self.assertTrue(all(c["tier"] != 4 for c in q_ctx["results"]))
            self.assertLessEqual(q_ctx["token_budget"]["used_tokens"], 900)

            # 4) 법령/조문 키 양방향 해석례 조회
            lk = idx.lookup_interp_by_law("LAW:001823/제2조", limit=5)
            self.assertGreaterEqual(len(lk), 1)
            self.assertTrue(all(r["authority_badge"].startswith("[법제처해석 ") for r in lk))
        finally:
            idx.close()

        # 5) CLI query / canonical-status / interp 왕복 검증
        proc = subprocess.run(
            [sys.executable, "-m", "governance.serve", "query", "영업정지 과태료 감경", "--max-tokens", "900"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        cli_out = json.loads(proc.stdout)
        self.assertTrue(cli_out["token_budget"]["within_budget"])
        self.assertLessEqual(cli_out["token_budget"]["used_tokens"], 900)
        self.assertNotIn("context_only", cli_out)


if __name__ == "__main__":
    unittest.main()
