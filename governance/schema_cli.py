#!/usr/bin/env python3
"""플러그형 스키마 통합 CLI (`ontology-schema`): Auto-Ontology Plug-in Spec v2.

파이썬 코드를 한 줄도 수정하지 않고 외부 사용자(타 부처·지자체·연구자·기업)가
JSON 스키마 파일(`guards` + `graph_mapping` 선언) 하나만 작성해:
  1. 스키마 구조·정규식·필드 참조 검증 (`validate`)
  2. 실원문 대비 무비용($0) 결정론 가드 검증 (`check`)
  3. 기존 공통 법령 그래프(`unit_key` / 법령명+조문번호) 자동 매핑 (`map-graph`)
  4. 등록 스키마 조회 (`list`) 및 스타터 스키마 생성 (`init`)
을 한 번에 수행할 수 있게 한다.

외부 패키지 의존성 없이 Python 3.11+ 표준 라이브러리만 사용한다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

try:
    from . import citation_guard as cg
except ImportError:  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import citation_guard as cg  # type: ignore[no-redef]


_VALID_FIELD_TYPES = frozenset({"string", "enum", "array", "boolean", "integer", "number"})
_SCHEMA_NAME_RE = re.compile(r"[A-Za-z0-9가-힣]")
# Keys the graph writers put on every tag node; an item field with the same name would break the edges.
_RESERVED_FIELDS = frozenset({"id", "type", "schema", "grade", "passed_guard"})
# Keys compile_declarative_guards() reads. Anything else is ignored there, so a typo silently turns a guard off.
_GUARD_KEYS: dict[str, frozenset[str]] = {
    "guards": frozenset({
        "spec_version", "min_quote_chars", "max_quote_chars", "required_subquotes", "forbid_quote_regex",
        "forbid_section_headers", "allowed_section_headers", "max_items_per_unit", "label_polarity_rules",
        "field_max_chars", "modal_preservation_rules", "pre_gate", "graph_mapping",
    }),
    "required_subquotes": frozenset({
        "field", "for_field", "required", "required_when_filled", "must_be_in_q", "min_chars", "max_chars",
        "support_need", "forbid_orphan", "when",
    }),
    "forbid_quote_regex": frozenset({"pattern", "field", "fields", "code", "detail", "when", "unless_regex"}),
    "max_items_per_unit": frozenset({"max", "multi_override_regex", "multi_max"}),
    "label_polarity_rules": frozenset({
        "label_field", "field", "label", "labels", "target_field", "quote_field", "scope", "clause_split_regex",
        "tail_chars", "require_regex", "require_all_regex", "forbid_regex", "allow_if_regex", "require_fields",
        "forbid_fields", "code", "detail",
    }),
    "modal_preservation_rules": frozenset({
        "source_field", "target_field", "source_regex", "forbid_target_regex", "require_target_regex",
        "allow_target_regex", "when", "code", "detail",
    }),
    "pre_gate": frozenset({
        "builtin", "title_block_regex", "lead_block_regex", "require_action_regex", "lead_chars", "action_chars",
    }),
    "graph_mapping": frozenset({
        "enabled", "law_name_fields", "article_fields", "unit_key_fields", "extract_from_text_fields", "relation",
        "node_kind", "label_field",
    }),
}
_GUARD_BLOCKS = ("guards", "subquotes", "pre_gate", "graph_mapping")
# Quote checks that hold without a guards block (same as schematag's extraction checks).
_BASE_QUOTE_CODES = frozenset({
    "decl_short_quote", "decl_missing_subquote", "decl_subquote_not_in_source", "decl_subquote_not_in_q",
})


def _strict_object_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON 객체 내 중복 키(NFC 정규화 충돌 포함)를 조기 탐지하는 strict object_pairs_hook."""
    obj: dict[str, Any] = {}
    seen_nfc: dict[str, str] = {}
    for k, v in pairs:
        nk = unicodedata.normalize("NFC", k)
        if k in obj or nk in seen_nfc:
            prev = seen_nfc.get(nk, k)
            raise ValueError(
                f"중복된 JSON 키가 발견되었습니다: '{k}'"
                + (f" (기존 키 '{prev}'와 충돌)" if prev != k else " (같은 키를 두 번 정의할 수 없습니다)")
            )
        obj[k] = v
        seen_nfc[nk] = k
    return obj


def load_schema_json_strict(path: str | Path) -> dict[str, Any]:
    """스키마 JSON 파일을 엄격하게 읽어 문법 오류·중복 키를 친절한 한국어 오류로 반환한다."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"스키마 파일을 찾을 수 없습니다: {p}")
    raw = p.read_text(encoding="utf-8")
    try:
        data = json.loads(raw, object_pairs_hook=_strict_object_pairs_hook)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"스키마 JSON 문법 오류({p.name} {exc.lineno}행 {exc.colno}열): {exc.msg}"
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(f"스키마 JSON 최상위가 객체({{...}})가 아닙니다: {p}")
    return data


def _load_tag_modules():
    repo_root = Path(__file__).resolve().parent.parent
    tag_dir = str(repo_root / "tag")
    if tag_dir not in sys.path:
        sys.path.insert(0, tag_dir)
    import llm_min as hl  # type: ignore
    import schematag as st  # type: ignore
    return st, hl


def resolve_schema_file(schema_arg: str) -> tuple[dict[str, Any], Path | None]:
    """파일 경로 또는 레지스트리 이름으로 스키마 JSON을 적재한다."""
    p = Path(schema_arg)
    if p.is_file():
        return load_schema_json_strict(p), p.resolve()
    if p.suffix.lower() == ".json" or "/" in schema_arg or "\\" in schema_arg:
        raise FileNotFoundError(f"지정한 스키마 JSON 파일을 찾을 수 없습니다: {schema_arg}")
    cg.load_schema_registry(refresh=True)
    spec = cg.get_schema_spec(schema_arg)
    if spec is None:
        raise FileNotFoundError(f"스키마 파일 또는 등록 이름을 찾을 수 없습니다: {schema_arg}")
    return spec, cg.get_schema_path(schema_arg)


def _unknown_guard_keys(schema_spec: dict[str, Any]) -> list[str]:
    """guards 블록과 하위 규칙에서 엔진이 읽지 않는 키(대개 오타)를 찾아 경고 문구로 돌려준다."""
    out: list[str] = []

    def scan(obj: Any, kind: str, ctx: str) -> None:
        if not isinstance(obj, dict):
            return
        for k in obj:
            if k in _GUARD_KEYS[kind] or str(k).startswith(("_", "$")):
                continue
            near = difflib.get_close_matches(str(k), _GUARD_KEYS[kind], n=1)
            out.append(f"{ctx}: 알 수 없는 키 '{k}'는 적용되지 않습니다" + (f"('{near[0]}'의 오타인지 확인)" if near else ""))

    for k in schema_spec:
        near = difflib.get_close_matches(str(k), _GUARD_BLOCKS, n=1, cutoff=0.8)
        if near and k not in _GUARD_BLOCKS:
            out.append(f"최상위: 알 수 없는 키 '{k}'는 적용되지 않습니다('{near[0]}'의 오타인지 확인)")
    guards = schema_spec.get("guards")
    guards = guards if isinstance(guards, dict) else {}
    scan(guards, "guards", "guards")
    for kind in ("required_subquotes", "forbid_quote_regex", "label_polarity_rules", "modal_preservation_rules"):
        rules = guards.get(kind)
        pairs = rules.items() if isinstance(rules, dict) else enumerate(rules) if isinstance(rules, list) else ()
        for k, rule in pairs:
            scan(rule, kind, f"guards.{kind}[{k}]")
    scan(guards.get("max_items_per_unit"), "max_items_per_unit", "guards.max_items_per_unit")
    for kind in ("pre_gate", "graph_mapping"):
        scan(guards.get(kind), kind, f"guards.{kind}")
        scan(schema_spec.get(kind), kind, kind)
    return out


def validate_schema_spec(schema_spec: dict[str, Any]) -> dict[str, Any]:
    """스키마 JSON의 필수 메타, 필드 정의, prompt/JSON Schema 컴파일, 선언적 guards 및 필드 참조 무결성을 검증한다."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(schema_spec, dict):
        return {
            "valid": False,
            "schema_id": None,
            "version": None,
            "name": None,
            "fields_count": 0,
            "compiled_prompt_chars": 0,
            "guards": {},
            "errors": ["스키마 최상위는 JSON 객체({...})여야 합니다"],
            "warnings": [],
        }

    req_str_hints = (
        ("schema_id", '예: "schema_id": "my-policy"'),
        ("version", '예: "version": "1.0" (스키마 버전 누락 불가)'),
        ("title", '예: "title": "정책 도메인 태깅 스키마"'),
        ("instructions", '예: "instructions": "원문에서 대상 항목을 그대로 추출한다."'),
    )
    for req_k, hint in req_str_hints:
        val = schema_spec.get(req_k)
        if not isinstance(val, str) or not cg._normalize_guard_text(val):
            errors.append(f"필수 최상위 키 '{req_k}' 누락 또는 비어 있음 ({hint})")

    fields_raw = schema_spec.get("fields")
    field_names: set[str] = set()
    enum_values_by_field: dict[str, set[str]] = {}
    if not isinstance(fields_raw, dict) or not fields_raw:
        errors.append("필수 키 'fields'는 1개 이상의 필드를 가진 JSON 객체여야 합니다")
    else:
        seen_norm_fields: dict[str, str] = {}
        for fn, fdef in fields_raw.items():
            fn_clean = cg._normalize_guard_text(fn)
            if not fn_clean:
                errors.append("fields에 빈 필드 이름이 포함되어 있습니다")
                continue
            if fn_clean in seen_norm_fields:
                errors.append(
                    f"fields에 중복 필드 이름이 있습니다: '{fn}' (기존 '{seen_norm_fields[fn_clean]}'와 충돌)"
                )
                continue
            seen_norm_fields[fn_clean] = fn
            if fn_clean in _RESERVED_FIELDS:
                errors.append(f"fields.{fn}: 그래프 노드가 쓰는 예약 이름입니다(예: '{fn_clean}_value'처럼 바꾸세요)")
            field_names.add(fn_clean)
            if not isinstance(fdef, dict):
                errors.append(f"fields.{fn}: 필드 정의는 JSON 객체여야 합니다")
                continue
            ftype = str(fdef.get("type") or "").strip()
            if ftype not in _VALID_FIELD_TYPES:
                errors.append(
                    f"fields.{fn}.type: 허용되지 않는 타입 {ftype!r} (허용: {', '.join(sorted(_VALID_FIELD_TYPES))})"
                )
            fdesc = fdef.get("desc")
            if not isinstance(fdesc, str) or not cg._normalize_guard_text(fdesc):
                errors.append(f"fields.{fn}.desc: 필드 설명(desc)이 비어 있습니다")
            if ftype == "enum":
                enum_list = fdef.get("enum")
                if not isinstance(enum_list, list) or not enum_list:
                    errors.append(f"fields.{fn}.enum: enum 타입은 1개 이상의 선택지 배열이 필요합니다")
                else:
                    norm_enums: set[str] = set()
                    for ev_i, ev_item in enumerate(enum_list):
                        ev_s = cg._normalize_guard_text(ev_item) if isinstance(ev_item, str) else ""
                        if not ev_s:
                            errors.append(f"fields.{fn}.enum[{ev_i}]: 비어 있지 않은 문자열이어야 합니다")
                        elif ev_s in norm_enums:
                            errors.append(f"fields.{fn}.enum: 중복 선택지 '{ev_s}'")
                        else:
                            norm_enums.add(ev_s)
                    enum_values_by_field[fn_clean] = norm_enums

    ev = schema_spec.get("evidence")
    ev_field = "q"
    if not isinstance(ev, dict) or not isinstance(ev.get("field"), str) or not cg._normalize_guard_text(ev.get("field")):
        errors.append('필수 키 \'evidence.field\'가 비어 있습니다 (예: "evidence": {"field": "q", "rule": "원문 그대로 복사"})')
    else:
        ev_field = cg._normalize_guard_text(ev["field"])
        if not isinstance(ev.get("rule"), str) or not cg._normalize_guard_text(ev.get("rule")):
            errors.append("evidence.rule: 근거 인용 규칙(rule) 설명이 비어 있습니다")
        if ev_field in field_names:
            errors.append(
                f"중복 필드 정의: evidence.field('{ev_field}')는 자동 생성되므로 fields에 중복 정의할 수 없습니다"
            )
        else:
            field_names.add(ev_field)

    guards_raw = schema_spec.get("guards")
    if isinstance(guards_raw, dict) and guards_raw and not guards_raw.get("spec_version"):
        warnings.append('guards.spec_version이 생략되었습니다(권장: "spec_version": "2.0")')

    warnings.extend(_unknown_guard_keys(schema_spec))

    compiled_guards: dict[str, Any] | None = None
    try:
        compiled_guards = cg.compile_declarative_guards(schema_spec)
    except ValueError as exc:
        errors.append(f"guards 컴파일 오류: {exc}")

    # 필드 참조 및 enum 라벨 무결성 검사 (오타 조기 탐지)
    if compiled_guards is not None and field_names:
        for sq in compiled_guards["required_subquotes"]:
            if sq["field"] not in field_names:
                errors.append(f"guards.required_subquotes: 존재하지 않는 서브쿼트 필드 '{sq['field']}'")
            if sq.get("for_field") and sq["for_field"] not in field_names:
                errors.append(f"guards.required_subquotes: 존재하지 않는 대상 필드 '{sq['for_field']}'")
        for rule in compiled_guards["forbid_quote_regex"]:
            for tf in rule["fields"]:
                if tf not in field_names:
                    errors.append(f"guards.forbid_quote_regex: 존재하지 않는 필드 '{tf}'")
        for rule in compiled_guards["label_polarity_rules"]:
            lf = rule["label_field"]
            if lf not in field_names:
                errors.append(f"guards.label_polarity_rules: 존재하지 않는 label_field '{lf}'")
            elif lf in enum_values_by_field:
                unknown_lbls = sorted(lbl for lbl in rule["labels"] if lbl not in enum_values_by_field[lf])
                if unknown_lbls:
                    errors.append(
                        f"guards.label_polarity_rules: fields.{lf}.enum에 없는 라벨 지정({', '.join(unknown_lbls)})"
                    )
            if rule["target_field"] not in field_names:
                errors.append(f"guards.label_polarity_rules: 존재하지 않는 target_field '{rule['target_field']}'")
            for rf in rule["require_fields"]:
                if rf not in field_names:
                    errors.append(f"guards.label_polarity_rules: 존재하지 않는 require_fields '{rf}'")
            for ff in rule["forbid_fields"]:
                if ff not in field_names:
                    errors.append(f"guards.label_polarity_rules: 존재하지 않는 forbid_fields '{ff}'")
        for fn in compiled_guards["field_max_chars"]:
            if fn not in field_names:
                errors.append(f"guards.field_max_chars: 존재하지 않는 필드 '{fn}'")
        for idx_m, mrule in enumerate(compiled_guards["modal_preservation_rules"]):
            if mrule["source_field"] not in field_names:
                errors.append(
                    f"guards.modal_preservation_rules[{idx_m}]: 존재하지 않는 source_field '{mrule['source_field']}'"
                )
            if mrule["target_field"] not in field_names:
                errors.append(
                    f"guards.modal_preservation_rules[{idx_m}]: 존재하지 않는 target_field '{mrule['target_field']}'"
                )
            if isinstance(mrule.get("when"), dict):
                for wk in mrule["when"]:
                    if cg._normalize_guard_text(wk) not in field_names:
                        errors.append(
                            f"guards.modal_preservation_rules[{idx_m}].when: 존재하지 않는 조건 필드 '{wk}'"
                        )
        gm = compiled_guards["graph_mapping"]
        if gm["enabled"]:
            for grp_k in ("law_name_fields", "article_fields", "unit_key_fields", "extract_from_text_fields"):
                for fn in gm[grp_k]:
                    if fn not in field_names:
                        warnings.append(f"graph_mapping.{grp_k}: 스키마 fields에 없는 필드 '{fn}'")

    compiled_prompt_len = 0
    if not errors:
        try:
            st, _ = _load_tag_modules()
            prompt, row_schema = st.compile_schema(schema_spec)
            compiled_prompt_len = len(prompt)
            if not row_schema.get("properties", {}).get("items"):
                errors.append("compile_schema 결과가 items 배열을 포함하지 않습니다")
        except Exception as exc:
            errors.append(f"compile_schema 오류: {exc}")

    guard_summary = {}
    if compiled_guards is not None:
        guard_summary = {
            "has_guards": compiled_guards["has_guards"],
            "min_quote_chars": compiled_guards["min_quote_chars"],
            "max_quote_chars": compiled_guards["max_quote_chars"],
            "required_subquotes": len(compiled_guards["required_subquotes"]),
            "forbid_quote_regex": len(compiled_guards["forbid_quote_regex"]),
            "forbid_section_headers": sorted(compiled_guards["forbid_section_headers"]),
            "max_items_per_unit": (
                compiled_guards["max_items_per_unit"]["max"]
                if compiled_guards["max_items_per_unit"]
                else None
            ),
            "label_polarity_rules": len(compiled_guards["label_polarity_rules"]),
            "modal_preservation_rules": len(compiled_guards["modal_preservation_rules"]),
            "pre_gate_enabled": compiled_guards["pre_gate"] is not None,
            "graph_mapping_enabled": compiled_guards["graph_mapping"]["enabled"],
        }

    return {
        "valid": len(errors) == 0,
        "schema_id": schema_spec.get("schema_id"),
        "version": schema_spec.get("version"),
        "name": schema_spec.get("name") or schema_spec.get("schema_id"),
        "fields_count": len(fields_raw) if isinstance(fields_raw, dict) else 0,
        "compiled_prompt_chars": compiled_prompt_len,
        "guards": guard_summary,
        "errors": errors,
        "warnings": warnings,
    }


def _normalize_result_rows(results_path: Path) -> list[dict[str, Any]]:
    """결과 행을 {id, items, meta}로 맞춘다. 항목 칸이 없는 행(not_run 등)은 버리지 않고 items=None으로 남긴다."""
    raw = cg.load_jsonl(results_path)
    out: list[dict[str, Any]] = []
    for rec in raw:
        if not isinstance(rec, dict):
            rec = {}
        rid = str(rec.get("id") or rec.get("row_id") or "").strip()
        if isinstance(rec.get("items"), list):
            out.append({"id": rid, "items": rec["items"], "meta": rec})
        elif isinstance(rec.get("item"), dict):
            it = rec["item"]
            items = it["items"] if isinstance(it.get("items"), list) else [it]
            out.append({"id": rid, "items": items, "meta": rec})
        elif isinstance(rec.get("fields"), dict):
            merged = dict(rec["fields"])
            if "q" not in merged and rec.get("cite"):
                merged["q"] = rec["cite"]
            out.append({"id": rid, "items": [merged], "meta": rec})
        else:
            out.append({"id": rid, "items": None, "meta": rec})
    return out


def _normalize_item_nfc(it: dict[str, Any]) -> dict[str, Any]:
    """macOS NFD 한글 등 유니코드 정규화 불일치로 JSON Schema enum 오검출이 나지 않도록 NFC 정규화 사본을 만든다."""
    out: dict[str, Any] = {}
    for k, v in it.items():
        nk = unicodedata.normalize("NFC", k) if isinstance(k, str) else k
        if isinstance(v, str):
            out[nk] = cg._normalize_guard_text(v, preserve_newlines=True)
        elif isinstance(v, list):
            out[nk] = [
                cg._normalize_guard_text(x, preserve_newlines=True) if isinstance(x, str) else x
                for x in v
            ]
        else:
            out[nk] = v
    return out


def _base_quote_issues(schema_spec: dict[str, Any], it: dict[str, Any], src_text: str) -> list[dict[str, str]]:
    """guards 블록이 없는 스키마도 evidence.min_len과 최상위 subquotes는 검사한다(빈 인용·원문 대조는 validate_schema_item 몫)."""
    if schema_spec.get("guards"):
        return []
    spec = {**schema_spec, "guards": {"spec_version": "2.0"}}
    return [i for i in cg.validate_declarative_guards(spec, it, src_text) if i["code"] in _BASE_QUOTE_CODES]


def check_results_with_schema(
    schema_spec: dict[str, Any],
    rows_path: str | Path,
    results_path: str | Path,
    *,
    ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    """실원문 rows.jsonl + 태그 results.jsonl을 선언적 가드·스키마·매핑 브리지로 무비용($0) 검증한다."""
    val = validate_schema_spec(schema_spec)
    if not val["valid"]:
        raise ValueError(f"유효하지 않은 스키마입니다: {'; '.join(val['errors'])}")

    rows_p = Path(rows_path)
    results_p = Path(results_path)
    if not rows_p.is_file():
        raise FileNotFoundError(f"원문 파일(--rows)을 찾을 수 없습니다: {rows_p}")
    if not results_p.is_file():
        raise FileNotFoundError(f"결과 파일(--results)을 찾을 수 없습니다: {results_p}")

    st, hl = _load_tag_modules()
    _, row_schema = st.compile_schema(schema_spec)
    allowed_keys = set(row_schema["properties"]["items"]["items"]["properties"])
    schema_name = str(schema_spec.get("name") or f"{schema_spec.get('schema_id', '')}@{schema_spec.get('version', '')}").strip()

    rows = cg.load_jsonl(rows_p)
    by_id = {str(r.get("id") or ""): r for r in rows if r.get("id")}

    ledger_rows = cg.load_jsonl(ledger_path) if ledger_path else cg.build_ledger(rows)
    ledger = cg.EvidenceLedger(ledger_rows, build_gram_index=False) if ledger_rows else None

    res_rows = _normalize_result_rows(results_p)
    report_rows: list[dict[str, Any]] = []
    issue_counts: Counter[str] = Counter()
    total_items = 0
    passed_items = 0
    failed_items = 0
    failed_rows = 0
    total_mappings = 0

    for entry in res_rows:
        rid = entry["id"]
        src_row = by_id.get(rid)
        if src_row is None:
            failed_rows += 1
            report_rows.append({
                "id": rid,
                "passed": False,
                "error": "source_row_not_found",
                "items": [],
            })
            issue_counts["source_row_not_found"] += 1
            continue

        if entry["items"] is None:
            failed_rows += 1
            report_rows.append({"id": rid, "passed": False, "error": "missing_items", "items": []})
            issue_counts["missing_items"] += 1
            continue

        src_text = str(src_row.get("text") or src_row.get("body") or "")
        raw_items = entry["items"]
        dict_items = [_normalize_item_nfc(it) for it in raw_items if isinstance(it, dict)]
        item_reports: list[dict[str, Any]] = []
        row_ok = True

        for idx, raw_it in enumerate(raw_items):
            total_items += 1
            issues: list[dict[str, str]] = []
            if not isinstance(raw_it, dict):
                issues.append({
                    "code": "invalid_item_type",
                    "field": "item",
                    "detail": f"items[{idx}]는 JSON 객체여야 합니다(현재: {type(raw_it).__name__})",
                })
                failed_items += 1
                row_ok = False
                issue_counts["invalid_item_type"] += 1
                item_reports.append({"index": idx, "passed": False, "issues": issues, "mappings": []})
                continue

            it = _normalize_item_nfc(raw_it)

            # 1) JSON Schema & 허용 키 검사
            sch_err = hl.check(row_schema, {"items": [it]})
            if sch_err:
                issues.append({"code": "schema_fail", "field": "item", "detail": sch_err})
            extra = sorted(set(it.keys()) - allowed_keys)
            if extra:
                issues.append({"code": "extra_keys", "field": "item", "detail": f"미정의 키: {', '.join(extra)}"})

            # 2) 선언적 가드 + 하드코딩 검증기(호환) 통합 실행
            v_issues = cg.validate_schema_item(
                schema_name,
                it,
                src_text,
                items_in_row=dict_items,
                schema_spec=schema_spec,
                row_meta=src_row,
            )
            issues.extend(v_issues)
            seen = {(x["code"], x["field"]) for x in v_issues}
            issues.extend(x for x in _base_quote_issues(schema_spec, it, src_text) if (x["code"], x["field"]) not in seen)

            # 3) 공통 법령 그래프 자동 매핑 브리지
            mappings = cg.resolve_graph_mapping(it, schema_spec, row_meta=src_row, ledger=ledger)
            total_mappings += len(mappings)

            ok = len(issues) == 0
            if ok:
                passed_items += 1
            else:
                failed_items += 1
                row_ok = False
                for iss in issues:
                    issue_counts[iss["code"]] += 1

            item_reports.append({
                "index": idx,
                "passed": ok,
                "issues": issues,
                "mappings": mappings,
            })

        if not row_ok:
            failed_rows += 1
        report_rows.append({
            "id": rid,
            "passed": row_ok,
            "item_count": len(raw_items),
            "items": item_reports,
        })

    # Source rows the results file never mentions (an interrupted run); listed after the result rows.
    answered = {e["id"] for e in res_rows}
    missing_ids = [rid for rid in by_id if rid not in answered]
    for rid in missing_ids:
        report_rows.append({"id": rid, "passed": False, "error": "result_row_missing", "items": []})
    if missing_ids:
        issue_counts["result_row_missing"] = len(missing_ids)

    return {
        "schema": f"{schema_spec.get('schema_id')}@{schema_spec.get('version')}",
        "name": schema_name,
        "total_rows": len(res_rows),
        "failed_rows": failed_rows,
        "missing_rows": len(missing_ids),
        "rejected_rows": sum(1 for e in res_rows if e["meta"].get("grade") == "rejected"),
        "total_items": total_items,
        "passed_items": passed_items,
        "failed_items": failed_items,
        "mapped_edges": total_mappings,
        "issue_counts": dict(issue_counts),
        "schema_warnings": val["warnings"],
        "rows": report_rows,
    }


def build_mapped_graph(
    schema_spec: dict[str, Any],
    rows_path: str | Path,
    results_path: str | Path,
    out_path: str | Path,
    *,
    ledger_path: str | Path | None = None,
    include_failed: bool = False,
) -> dict[str, Any]:
    """커스텀 스키마 태깅 결과를 공통 법령 그래프(`graph.jsonl`)로 매핑·내보낸다."""
    report = check_results_with_schema(
        schema_spec,
        rows_path,
        results_path,
        ledger_path=ledger_path,
    )
    rows = cg.load_jsonl(rows_path)
    by_id = {str(r.get("id") or ""): r for r in rows if r.get("id")}
    res_rows = _normalize_result_rows(Path(results_path))
    if not any(r["items"] is not None for r in res_rows):
        raise ValueError(f"결과 파일에 항목을 담은 행이 없어 그래프를 만들지 않았습니다: {results_path}")

    compiled = cg.compile_declarative_guards(schema_spec)
    gm = compiled["graph_mapping"]
    ev_f = compiled["ev_field"]
    schema_tag = f"{schema_spec.get('schema_id')}@{schema_spec.get('version')}"
    node_kind = gm["node_kind"]
    label_field = gm["label_field"]

    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []

    # Report rows follow the result rows one to one. An id may span several lines (one item per line),
    # so pair by position and keep numbering its items across lines.
    offsets: Counter[str] = Counter()
    for r_rep, res_row in zip(report["rows"], res_rows):
        rid = r_rep["id"]
        src_row = by_id.get(rid) or {}
        raw_items = res_row["items"] or []
        base = offsets[rid]
        offsets[rid] += len(raw_items)
        for it_rep in r_rep["items"]:
            if not it_rep["passed"] and not include_failed:
                continue
            idx = it_rep["index"]
            it = raw_items[idx]
            if not isinstance(it, dict):
                continue
            src_id = f"src:{rid}"
            nodes.setdefault(src_id, {
                "id": src_id,
                "type": "SourceUnit",
                "title": src_row.get("title") or src_row.get("law") or rid,
                "section": src_row.get("art") or src_row.get("section") or "",
            })
            tid = f"{schema_tag}:{rid}#{base + idx + 1}"
            label_v = str(it.get(label_field) or "") if label_field else ""
            nodes[tid] = {
                "id": tid,
                "type": node_kind,
                "schema": schema_tag,
                "label": label_v,
                "passed_guard": it_rep["passed"],
                **{k: v for k, v in it.items() if k not in _RESERVED_FIELDS},
            }
            edges.append({"from": tid, "rel": "EVIDENCED_BY", "to": src_id, "quote": it.get(ev_f)})
            for mp in it_rep["mappings"]:
                ref_id = mp["target_key"]
                nodes.setdefault(ref_id, {
                    "id": ref_id,
                    "type": "StatuteUnit" if mp["matched_in_ledger"] else "StatuteRef",
                    "unit_key": mp["unit_key"],
                    "human_key": mp["human_key"],
                    "law_name": mp["law_name"],
                    "article": mp["article"],
                    "eid": mp["eid"],
                    "matched_in_ledger": mp["matched_in_ledger"],
                })
                edges.append({
                    "from": tid,
                    "rel": mp["relation"],
                    "to": ref_id,
                    "source": mp["source"],
                    "matched_in_ledger": mp["matched_in_ledger"],
                })

    records = [{"node": n} for n in nodes.values()] + [{"edge": e} for e in edges]
    cg.atomic_write_jsonl(out_path, records)
    return {
        "schema": schema_tag,
        "out": str(out_path),
        "nodes": len(nodes),
        "edges": len(edges),
        "passed_items": report["passed_items"],
        "failed_items": report["failed_items"],
        "failed_rows": report["failed_rows"],
        "missing_rows": report["missing_rows"],
        "mapped_statute_edges": sum(1 for e in edges if e["rel"] != "EVIDENCED_BY"),
    }


def list_schemas(*, extra_dirs: list[str] | None = None) -> list[dict[str, Any]]:
    """저장소 및 외부 등록 디렉토리의 모든 플러그형 스키마 목록을 반환한다."""
    for d in extra_dirs or []:
        cg.register_schema_dir(d)
    reg = cg.load_schema_registry(refresh=True)
    seen_paths: set[str] = set()
    items: list[dict[str, Any]] = []
    for key, spec in sorted(reg.items()):
        p = cg.get_schema_path(key)
        pk = str(p) if p else f"{spec.get('schema_id')}@{spec.get('version')}"
        if pk in seen_paths:
            continue
        seen_paths.add(pk)
        try:
            comp = cg.compile_declarative_guards(spec)
            has_g = comp["has_guards"]
            gm_on = comp["graph_mapping"]["enabled"]
            pol_cnt = len(comp["label_polarity_rules"])
            sq_cnt = len(comp["required_subquotes"])
        except Exception:
            has_g, gm_on, pol_cnt, sq_cnt = False, False, 0, 0
        items.append({
            "name": spec.get("name") or spec.get("schema_id") or key,
            "schema_id": spec.get("schema_id"),
            "version": spec.get("version"),
            "title": spec.get("title"),
            "declarative_guards": has_g,
            "required_subquotes": sq_cnt,
            "polarity_rules": pol_cnt,
            "modal_rules": len(comp["modal_preservation_rules"]) if has_g else 0,
            "pre_gate": comp["pre_gate"] is not None if has_g else False,
            "graph_mapping": gm_on,
            "path": str(p) if p else "",
        })
    return items


SCHEMA_BENCHMARKS: list[dict[str, Any]] = [
    {
        "domain": "벌칙 (과태료·형벌)",
        "schema": "penalty_v03",
        "schema_file": "schemas/penalty_v03.json",
        "recommended_model": "upstage:solar-mini-4-5",
        "alt_model": "og:deepseek/deepseek-v4.1-flash-eco",
        "guard_summary": "원문 인용 일치 + merge_alternatives('징역 또는 벌금' 단일화) + 단서 가드",
        "true_harmful_rate_pct": 0.0,
        "audit_detail": "0.0% (Solar 100행 관문 통과) · Eco 2.5%(5/200)",
        "cost_per_1000": "약 ₩100~170 (Solar 정가 추정 · 할인가 ₩15~22)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "신청·신고 의무",
        "schema": "apply_duty_v03",
        "schema_file": "schemas/apply_duty_v03.json",
        "recommended_model": "og:deepseek/deepseek-v4.1-flash-eco",
        "alt_model": "Solar 표본 10.0% 불통과 → Eco 전환",
        "guard_summary": "판정기준 v1.5 postrules(의-2~7 주체·임의/의무 정합) + 단서 가드",
        "true_harmful_rate_pct": 4.07,
        "audit_detail": "4.07% (5/123, GATE-AD-ECO 교차감사)",
        "cost_per_1000": "약 $0.15~0.25 (₩210~350, Eco 추정)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "행정제재 상세",
        "schema": "sanction_detail",
        "schema_file": "schemas/sanction_detail.json",
        "recommended_model": "upstage:solar-mini-4-5",
        "alt_model": "og:deepseek/deepseek-v4.1-flash-eco",
        "guard_summary": "v3 mech=pass ∧ cite_missing=[] 기계 대조 필터 (14,527건 정본)",
        "true_harmful_rate_pct": 4.76,
        "audit_detail": "4.76% (4/84, 비노출 80행 DeepSeek Eco 교차감사)",
        "cost_per_1000": "약 ₩150~220 (Solar 정가 추정)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "아날로그 규제 AI 대체",
        "schema": "analog_reg_ai_replace",
        "schema_file": "schemas/analog_reg_ai_replace.json",
        "recommended_model": "upstage:solar-mini-4-5",
        "alt_model": "",
        "guard_summary": "v1.7 후처리 정제 + v3 mech/cite 관문 (19,262건 checked 정본)",
        "true_harmful_rate_pct": 0.45,
        "audit_detail": "0.45% (v1.7 정제본 DeepSeek Eco s200 교차감사)",
        "cost_per_1000": "약 ₩150~200 (Solar 정가 추정)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "복지로 공동이용서류",
        "schema": "shared_docs (bokjiro_shared_docs)",
        "schema_file": "schemas/shared_docs.json",
        "recommended_model": "upstage:solar-mini-4-5",
        "alt_model": "",
        "guard_summary": "공-1~4: 제36조 핵심 행정정보 상향, 신청서·동의서·학교서류 분리, 덤프 차단 (811건 정본)",
        "true_harmful_rate_pct": 3.77,
        "audit_detail": "3.77% (9/239, 비노출 87행 Eco) · 법령 전수 1.00%(1/100)",
        "cost_per_1000": "약 ₩150~200 (Solar 정가 추정 · 가드 ₩0)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "복지로 민원기준",
        "schema": "minwon-std@0.1-cq1 (bokjiro_minwon_std)",
        "schema_file": "(canonical manifest only: data/governance/canonical_manifest.json)",
        "recommended_model": "upstage:solar-mini-4-5",
        "alt_model": "",
        "guard_summary": "민-1~4: 신청단계 한정, 빈값 금지, 급여·주기 차단, 원문 kind 직결 인용 (2,989건 기준본)",
        "true_harmful_rate_pct": 0.0,
        "audit_detail": "0.00% (0/100, R3 비노출 100행 DeepSeek Eco)",
        "cost_per_1000": "약 ₩150~200 (Solar 정가 추정 · 가드 ₩0)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "조례 별지서식",
        "schema": "forms-fields@0.2-cq1 (ordin_annex_forms)",
        "schema_file": "(canonical manifest only: data/governance/canonical_manifest.json)",
        "recommended_model": "upstage:solar-mini-4-5",
        "alt_model": "",
        "guard_summary": "서-1~3: 시민 신청서 표 서식 한정, 의회·공무원·유출신고 차단, 비입력칸 정화 (16,424건 기준본)",
        "true_harmful_rate_pct": 3.41,
        "audit_detail": "3.41% (17/499, R3 비노출 65행 Eco · WRONG_TARGET=0)",
        "cost_per_1000": "약 ₩150~220 (Solar 정가 추정 · 가드 ₩0)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "조례 기한·수수료·불복 v1.1",
        "schema": "deadline_fee_appeal_v11",
        "schema_file": "schemas/deadline_fee_appeal_v11.json",
        "recommended_model": "og:deepseek/deepseek-v4.1-flash-eco",
        "alt_model": "Solar 35.09% 불통과 → Eco 전환",
        "guard_summary": "기-1~9: q_start_point/q_duration/q_fee 서브쿼트, 기준일·분할납부·복합독촉장·납부방식 차단",
        "true_harmful_rate_pct": 0.95,
        "audit_detail": "0.95% (1/105, C10 완전 비노출 100행 · v1.0 36.11% → 0.95%)",
        "cost_per_1000": "약 $0.18~0.30 (₩250~420, Eco 추정)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "법제처 공식 해석례 (EXPC v2.0)",
        "schema": "expc_holding_v20 (EXPC)",
        "schema_file": "schemas/expc_holding_v20.json",
        "recommended_model": "upstage:solar-mini-4-5",
        "alt_model": "",
        "guard_summary": "결-1~10: 4종 결론 + q_conclusion_sentence + 이유절 분리·우측부정·이중부정 보호 (7,620건 정본)",
        "true_harmful_rate_pct": 3.01,
        "audit_detail": "3.01% (4/133, 비노출 120행, 가중 2.75% · 파일럿 2.30%)",
        "cost_per_1000": "$0.134 (₩188, 8,998행 전수 실측 · 할인가 ₩20~30)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "부처 1차 해석 (CGM v2.0)",
        "schema": "expc_holding_v20 (CGM)",
        "schema_file": "schemas/expc_holding_v20.json",
        "recommended_model": "og:deepseek/deepseek-v4.1-flash-eco",
        "alt_model": "Solar 42.00% 불통과 → Eco 전환",
        "guard_summary": "결-1~10: 대안 간접부정, 조건절단·제외반전, 비소관 참고문, 의문사 시기 질의 차단",
        "true_harmful_rate_pct": 3.85,
        "audit_detail": "3.85% (C10 비노출 60행 · C11 보강 캐시 0.00%, OK손실 0/45)",
        "cost_per_1000": "약 $0.20~0.35 (₩280~490, Eco 추정)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "행정정음 공공 UX 라이팅 v2",
        "schema": "public_ux_writing_v2",
        "schema_file": "schemas/public_ux_writing_v2.json",
        "recommended_model": "upstage:solar-mini-4-5",
        "alt_model": "0원 후보탐지 → Solar → 결정론 6대 가드",
        "guard_summary": "G1~G6 + G_MODAL_LOCK 의무보존 + 처리절차·귀하·법령명·보호문구·청산 제외",
        "true_harmful_rate_pct": 2.94,
        "audit_detail": "2.94% (1/34, 기출 400제외 비노출 100행 · 양호 50건 오탐 0.0%)",
        "cost_per_1000": "$0.1218 (₩170.5 정가 / ₩21.6 할인가 · 조기스킵 ≤₩85)",
        "gate_status": "PASS (H ≤ 5%)",
    },
    {
        "domain": "보도자료 정책 메타 v2.0 (context_only)",
        "schema": "press_policy_meta_v20",
        "schema_file": "schemas/press_policy_meta_v20.json",
        "recommended_model": "upstage:solar-mini-4-5",
        "alt_model": "0원 프리게이트(~40.7% 차단) + Solar + 부분 칸 강등",
        "guard_summary": "0원 노이즈·돌파/넘어 프리게이트 + 칸별 q_* 역할단서 + 부분 칸 강등 가드",
        "true_harmful_rate_pct": 4.76,
        "audit_detail": "0.00% (DeepSeek 0/21) · 4.76% (Gemini 초엄격 1/21 · 노이즈 35/35 차단)",
        "cost_per_1000": "$0.1079 (₩151.1 정가 / ₩17.2 할인가)",
        "gate_status": "PASS (H ≤ 5%)",
    },
]


def list_schema_benchmarks() -> list[dict[str, Any]]:
    """검증 관문(H ≤ 5%)을 통과한 전체 스키마 성적표 카탈로그를 반환한다."""
    return [dict(row) for row in SCHEMA_BENCHMARKS]


def format_benchmarks_table(rows: list[dict[str, Any]]) -> str:
    """터미널에서 한눈에 볼 수 있는 스키마별 검증 성적표 표를 생성한다."""
    lines = [
        "# 공공행정온톨로지키트 검증 스키마 성적표 (서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님)",
        "# 전원 비노출 교차감사 진성 해로운 오류율 H <= 5% 관문 통과 (공개 데이터 기준)",
        "",
        f"{'도메인':26s} | {'스키마':26s} | {'추천 모델':34s} | {'진성 H%':>7s} | {'1,000건당 단가':36s} | {'관문'}",
        "-" * 150,
    ]
    for r in rows:
        lines.append(
            f"{r['domain']:26s} | {r['schema']:26s} | {r['recommended_model']:34s} | "
            f"{r['true_harmful_rate_pct']:6.2f}% | {r['cost_per_1000']:36s} | {r['gate_status']}"
        )
    return "\n".join(lines)


def scaffold_schema(name: str, title: str | None = None) -> dict[str, Any]:
    """Auto-Ontology Plug-in Spec v2 스타터 스키마 JSON 템플릿을 생성한다."""
    clean_name = cg._normalize_guard_text(name)
    if not clean_name or not _SCHEMA_NAME_RE.search(clean_name):
        raise ValueError(f"유효하지 않은 스키마 이름입니다: {name!r} (영문·숫자·한글을 1자 이상 포함해야 합니다)")
    slug_id = re.sub(r"[^A-Za-z0-9가-힣-]+", "-", clean_name.replace("_", "-")).strip("-")
    if not slug_id:
        raise ValueError(f"유효한 schema_id를 생성할 수 없습니다: {name!r}")
    return {
        "name": clean_name,
        "schema_id": slug_id,
        "version": "1.0",
        "owner": "사용자 정의 스키마",
        "title": cg._normalize_guard_text(title) or f"{clean_name} 도메인 태깅 스키마",
        "scope": {"sources": ["custom"], "asof": "2026-12-19"},
        "instructions": (
            "각 원문에서 대상 항목을 추출하고, 모든 핵심 값에 대응하는 원문 직결 서브쿼트와 "
            "근거 인용 q를 한 글자도 바꾸지 않고 복사한다. 해당 사항이 없으면 {\"items\": []}로 답한다."
        ),
        "fields": {
            "label": {
                "type": "enum",
                "enum": ["대상", "제외"],
                "required": True,
                "desc": "항목 분류 라벨",
            },
            "subject": {
                "type": "string",
                "required": True,
                "desc": "적용 대상(원문 낱말 그대로)",
            },
            "q_subject": {
                "type": "string",
                "required": True,
                "desc": "subject를 원문에서 그대로 복사한 직결 서브쿼트(q 안에 포함)",
            },
            "basis_law": {
                "type": "string",
                "required": False,
                "desc": "근거 법령·조례명(원문에 있을 때만)",
            },
            "basis_article": {
                "type": "string",
                "required": False,
                "desc": "근거 조문번호(예: 제10조)",
            },
        },
        "evidence": {
            "field": "q",
            "required": True,
            "rule": "원문에서 한 글자도 바꾸지 않고 12~180자로 복사(줄임표 금지)",
            "min_len": 12,
        },
        "guards": {
            "spec_version": "2.0",
            "min_quote_chars": 12,
            "max_quote_chars": 180,
            "required_subquotes": {
                "subject": {
                    "field": "q_subject",
                    "required": True,
                    "must_be_in_q": True,
                    "min_chars": 2,
                    "max_chars": 80,
                    "support_need": 0.6,
                    "forbid_orphan": True,
                }
            },
            "forbid_section_headers": ["[제목]", "[문의처]", "[참고]"],
            "forbid_quote_regex": [
                {
                    "pattern": "문의하시기\\s*바랍니다|연락하시기\\s*바랍니다",
                    "code": "decl_boilerplate_inquiry",
                    "detail": "단순 문의 안내 문구는 추출 대상이 아님",
                }
            ],
            "max_items_per_unit": 3,
            "label_polarity_rules": [
                {
                    "label_field": "label",
                    "label": "대상",
                    "target_field": "q",
                    "scope": "final_clause",
                    "require_regex": "지원|대상|해당|적용",
                    "forbid_regex": "제외한다|지원하지\\s*아니한다",
                    "detail": "대상 라벨에 부정·제외 어미가 충돌함",
                },
                {
                    "label_field": "label",
                    "label": "제외",
                    "target_field": "q",
                    "require_regex": "제외|제한|아니한|불가",
                    "detail": "제외 라벨에 제외·제한 단서가 없음",
                },
            ],
            "graph_mapping": {
                "enabled": True,
                "law_name_fields": ["basis_law"],
                "article_fields": ["basis_article"],
                "extract_from_text_fields": ["q"],
                "relation": "MAPS_TO_STATUTE",
                "node_kind": "custom_tag",
                "label_field": "label",
            },
        },
        "models": {
            "first": "upstage:solar-mini-4-5",
            "escalate": "og:deepseek/deepseek-v4.1-flash-eco",
        },
        "routing": {
            "first": "upstage:solar-mini-4-5",
            "escalate": "og:deepseek/deepseek-v4.1-flash-eco",
            "retry_low_jev": False,
            "budget_usd": 5.0,
        },
        "judge": {
            "question": "원문과 추출 항목이 일치하고 서브쿼트가 원문 그대로이며 극성 오류가 없으면 1, 아니면 0.",
            "threshold": 0.7,
        },
    }


def scaffold_sample_fixtures(schema_spec: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """scaffold_schema() 스켈레톤에 즉시 통과하는 시범 원문(rows)·결과(results) 픽스처를 생성한다."""
    sid = str(schema_spec.get("schema_id") or "starter")
    row_id = f"CUSTOM:{sid}:제1조@20261219"
    rows = [
        {
            "id": row_id,
            "law": "시범 정책 지원 조례",
            "art": "제1조",
            "text": (
                "[본문] 「청년기본법」 제3조에 따른 무주택 청년에게 월세를 지원한다.\n"
                "지방세 체납자는 지원대상에서 제외한다.\n"
                "[문의처] 담당 부서로 문의하시기 바랍니다."
            ),
        }
    ]
    results = [
        {
            "id": row_id,
            "items": [
                {
                    "label": "대상",
                    "subject": "무주택 청년",
                    "q_subject": "무주택 청년에게",
                    "basis_law": "청년기본법",
                    "basis_article": "제3조",
                    "q": "「청년기본법」 제3조에 따른 무주택 청년에게 월세를 지원한다.",
                },
                {
                    "label": "제외",
                    "subject": "지방세 체납자",
                    "q_subject": "지방세 체납자는",
                    "basis_law": "",
                    "basis_article": "",
                    "q": "지방세 체납자는 지원대상에서 제외한다.",
                },
            ],
        }
    ]
    return rows, results


def main(argv: list[str] | None = None) -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(
        prog="ontology-schema",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="등록된 플러그형 스키마 목록 조회")
    p_list.add_argument("--schema-dir", action="append", default=[], help="추가 스키마 폴더 경로")
    p_list.add_argument("--benchmarks", action="store_true", help="전체 검증 스키마별 추천 모델·진성 H%%·단가 성적표 출력")
    p_list.add_argument("--json", action="store_true", help="JSON 형식으로 출력")

    p_val = sub.add_parser("validate", help="스키마 JSON 및 선언적 guards 규격 검증")
    p_val.add_argument("--schema", required=True, help="스키마 JSON 파일 경로 또는 등록 이름")

    p_chk = sub.add_parser("check", help="실원문 rows + 결과 results 무비용($0) 선언적 가드 검증")
    p_chk.add_argument("--schema", required=True, help="스키마 JSON 파일 경로 또는 등록 이름")
    p_chk.add_argument("--rows", required=True, help="원문 JSONL 파일")
    p_chk.add_argument("--results", required=True, help="태깅 결과 JSONL 파일")
    p_chk.add_argument("--ledger", default=None, help="기존 근거 장부 ledger.jsonl 경로(선택)")
    p_chk.add_argument("--out", default=None, help="검증 보고서 JSON 저장 경로(선택)")
    p_chk.add_argument("--strict", action="store_true", help="실패 항목·행이 있거나 결과가 비었거나 빠진 원문 행이 있으면 종료 코드 1 반환")

    p_map = sub.add_parser("map-graph", help="커스텀 스키마 결과를 공통 법령 그래프(graph.jsonl)로 자동 매핑")
    p_map.add_argument("--schema", required=True, help="스키마 JSON 파일 경로 또는 등록 이름")
    p_map.add_argument("--rows", required=True, help="원문 JSONL 파일")
    p_map.add_argument("--results", required=True, help="태깅 결과 JSONL 파일")
    p_map.add_argument("--ledger", default=None, help="기존 근거 장부 ledger.jsonl 경로(선택)")
    p_map.add_argument("--out", required=True, help="출력 graph.jsonl 경로")
    p_map.add_argument("--include-failed", action="store_true", help="가드 실패 항목도 그래프에 포함")

    p_init = sub.add_parser("init", help="Auto-Ontology Plug-in Spec v2 스타터 스키마 JSON 생성")
    p_init.add_argument("--name", required=True, help="새 스키마 이름(예: my_policy_v1)")
    p_init.add_argument("--title", default=None, help="스키마 한국어 제목")
    p_init.add_argument("--out", required=True, help="저장할 JSON 파일 경로")
    p_init.add_argument("--with-sample", action="store_true", help="즉시 check 가능한 시범 rows/results JSONL 함께 생성")
    p_init.add_argument("--force", action="store_true", help="기존 파일 덮어쓰기")

    args = ap.parse_args(argv)

    try:
        if args.cmd == "list":
            if args.benchmarks:
                brows = list_schema_benchmarks()
                if args.json:
                    print(json.dumps(brows, ensure_ascii=False, indent=2))
                else:
                    print(format_benchmarks_table(brows))
                return
            rows = list_schemas(extra_dirs=args.schema_dir)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                for r in rows:
                    g_flag = "guards:on" if r["declarative_guards"] else "guards:off"
                    gm_flag = "map:on" if r["graph_mapping"] else "map:off"
                    print(f"{r['name']:28s} {str(r['schema_id'])}@{r['version']}  [{g_flag}, {gm_flag}, sq={r['required_subquotes']}, pol={r['polarity_rules']}, modal={r['modal_rules']}]")
            return

        if args.cmd == "validate":
            spec, path = resolve_schema_file(args.schema)
            res = validate_schema_spec(spec)
            if path is not None:
                res["path"] = str(path)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            if not res["valid"]:
                sys.exit(1)
            return

        if args.cmd == "check":
            spec, _ = resolve_schema_file(args.schema)
            res = check_results_with_schema(
                spec,
                args.rows,
                args.results,
                ledger_path=args.ledger,
            )
            if args.out:
                cg.atomic_write_text(args.out, json.dumps(res, ensure_ascii=False, indent=2) + "\n")
            summary = {k: v for k, v in res.items() if k != "rows"}
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            if args.strict and (res["failed_items"] or res["failed_rows"] or res["missing_rows"] or not res["total_rows"]):
                sys.exit(1)
            return

        if args.cmd == "map-graph":
            spec, _ = resolve_schema_file(args.schema)
            res = build_mapped_graph(
                spec,
                args.rows,
                args.results,
                args.out,
                ledger_path=args.ledger,
                include_failed=args.include_failed,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return

        if args.cmd == "init":
            out_p = Path(args.out)
            if out_p.exists() and not args.force:
                sys.exit(f"파일이 이미 존재합니다(--force로 덮어쓰기): {out_p}")
            tpl = scaffold_schema(args.name, title=args.title)
            cg.atomic_write_text(out_p, json.dumps(tpl, ensure_ascii=False, indent=2) + "\n")
            payload: dict[str, Any] = {
                "created": str(out_p),
                "schema_id": tpl["schema_id"],
                "version": tpl["version"],
            }
            if args.with_sample:
                sample_rows, sample_results = scaffold_sample_fixtures(tpl)
                rows_p = out_p.with_name(f"{out_p.stem}_rows.jsonl")
                results_p = out_p.with_name(f"{out_p.stem}_results.jsonl")
                cg.atomic_write_jsonl(rows_p, sample_rows)
                cg.atomic_write_jsonl(results_p, sample_results)
                payload["sample_rows"] = str(rows_p)
                payload["sample_results"] = str(results_p)
            print(json.dumps(payload, ensure_ascii=False))
            return
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
