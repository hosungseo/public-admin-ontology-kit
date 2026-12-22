#!/usr/bin/env python3
"""Build common-layer snapshot v1 from tagging outputs + audit records.

Only (task, field) cells whose audit gate passed (COMMON_LAYER §1 thresholds)
are packaged as grade "확정"; every value must also have an exact source quote.

Usage:
  python3 tools/build_snapshot.py --audit AUDIT.jsonl --services DIR \
      --g24 GOV24_SNAPSHOT.json --sd-results RESULTS.jsonl \
      --sd-pre PRE_PROVISO.jsonl --sd-final FINAL.jsonl --sd-rows ROWS.jsonl \
      --out data/confirmed
"""
import argparse, csv, glob, hashlib, json, os, re, sys, collections
from pathlib import Path

AS_OF = "2026-12-10"
LABEL = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"
MIN_Q = 15

# Gate thresholds (COMMON_LAYER v0.3 §1)
def gate(stage_counts):
    """stage_counts: list of (n, wrong, harm) per stage in order. Returns verdict."""
    n1, w1, h1 = stage_counts[0]
    if n1 < 100:
        return "표본 부족"
    if w1 <= 4 and h1 <= 1:
        return "통과(1차)"
    if w1 >= 16 or h1 >= 10:
        return "불통과(1차)"
    if len(stage_counts) < 2:
        return "미결(2차 필요)"
    n = n1 + stage_counts[1][0]; w = w1 + stage_counts[1][1]; h = h1 + stage_counts[1][2]
    if n < 200:
        return "미결(2차 표본 부족)"
    if w <= 12 and h <= 4:
        return "통과(2차)"
    if w >= 21 or h >= 11:
        return "불통과(2차)"
    return "조건부"

# Gate definitions: which audit sets form stage 1 / stage 2 for each in-scope cell.
GATES = [
    {"gate_id": "GATE-SD-ITEM-v22", "task": "shared_docs", "fields": ["doc", "sharing", "procedure", "target"],
     "audit_task": "schema:shared_docs", "audit_field": "item",
     "stages": ["v2.2 shared_docs 점검", "v2.2 shared_docs 점검 2차"]},
    {"gate_id": "GATE-G24-INCOME-UNIT", "task": "gov24_services", "fields": ["cond.income.unit"],
     "audit_task": "gov24_services", "audit_field": "cond.income.unit",
     "stages": ["정부24 소득 주체 보완 100"]},
    # In-scope cells evaluated but not passing (listed for the exclusion table)
    {"gate_id": "GATE-AD-ECO", "task": "apply_duty", "fields": ["kind", "duty_holder", "receiver", "trigger", "deadline", "target"],
     "audit_task": "schema:apply_duty", "audit_field": "item", "model": "eco",
     "stages": ["솔라 대 eco apply_duty"]},
]


def load_audit(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for i, l in enumerate(f, 1):
            r = json.loads(l); r["_line"] = i; rows.append(r)
    return rows


def eval_gates(audit):
    out = []
    for g in GATES:
        stages, lines = [], []
        for s in g["stages"]:
            sel = [r for r in audit if r.get("task") == g["audit_task"] and r.get("field") == g["audit_field"]
                   and r.get("set") == s and (not g.get("model") or r.get("model") == g["model"])]
            w = sum(r.get("verdict") == "틀림" for r in sel); h = sum(r.get("harm") == "H" for r in sel)
            stages.append((len(sel), w, h)); lines += [r["_line"] for r in sel]
        v = gate(stages) if g["task"] != "apply_duty" else gate_merged(stages)
        out.append({**{k: g[k] for k in ("gate_id", "task", "fields", "stages")},
                    "counts": [{"n": n, "wrong": w, "H": h} for n, w, h in stages],
                    "verdict": v, "audit_lines": f"{min(lines)}-{max(lines)}" if lines else "",
                    "audit_line_ids": lines})
    return out


def gate_merged(stages):
    # One mixed set of 123 eco items: no clean 1st/2nd split; judge as combined <=200 sample.
    n, w, h = stages[0]
    if n < 100:
        return "표본 부족"
    if w <= 12 and h <= 4:
        return "통과(2차 기준)"
    if w >= 21 or h >= 11:
        return "불통과"
    return "조건부"


def build_shared_docs(a, audit, gate_id):
    rows = {}
    with open(a.sd_rows, encoding="utf-8") as f:
        for l in f:
            r = json.loads(l); rows[r["id"]] = r
    R = {json.loads(l)["id"]: json.loads(l) for l in open(a.sd_results, encoding="utf-8")}
    P = {json.loads(l)["id"]: json.loads(l) for l in open(a.sd_pre, encoding="utf-8")}
    F = {json.loads(l)["id"]: json.loads(l) for l in open(a.sd_final, encoding="utf-8")}
    bad = {(r["row_id"], (r.get("value") or {}).get("doc") if isinstance(r.get("value"), dict) else r.get("value"), r.get("q"))
           for r in audit if r.get("task") == "schema:shared_docs" and r.get("verdict") == "틀림"}
    stats = collections.Counter(); recs = []; cands = []
    stats["pre_proviso_adopted_rows"] = sum(v["grade"] == "adopted" for v in P.values())
    stats["post_proviso_adopted_rows"] = sum(v["grade"] == "adopted" for v in R.values())
    for rid, r in R.items():
        if r["grade"] != "adopted":
            continue
        if F.get(rid, {}).get("grade") != "adopted":
            stats["row_demoted_by_yesno_or_review"] += 1; continue
        src = rows.get(rid); text = src["text"] if src else ""
        ig = r.get("item_grades") or ["adopted"] * len(r["items"])
        m = re.match(r"LAW:(\d+):(.+)@(\d{8})$", rid)
        eff = f"{m.group(3)[:4]}-{m.group(3)[4:6]}-{m.group(3)[6:]}" if m else None
        for i, it in enumerate(r["items"]):
            q = it.get("q", "")
            reason = None
            if ig[i] != "adopted": reason = "item_candidate"
            elif len(q) < MIN_Q: reason = "q_short"
            elif not text or q not in text: reason = "q_mismatch"
            elif (rid, it.get("doc"), q) in bad: reason = "audit_wrong"
            base = {"id": f"SD:{rid}#{i}", "task": "shared_docs", "subject_id": rid,
                    "subject_name": f"{r.get('law')} {r.get('art')}",
                    "value": {k: it.get(k) for k in ("doc", "sharing", "procedure", "target")},
                    "q": q, "src": {"kind": "law", "provider": "법제처 국가법령정보", "law_id": m.group(1) if m else None,
                                    "law": r.get("law"), "art": r.get("art"), "effective": eff},
                    "as_of": AS_OF, "by": "deepseek-v4.1-flash-eco", "reviewed": False}
            if reason:
                stats["item_excluded_" + reason] += 1
                cands.append({**base, "grade": "후보", "exclude_reason": reason}); continue
            recs.append({**base, "grade": "확정", "audit_gate": gate_id})
    return recs, cands, stats


def services_iter(d):
    for f in sorted(glob.glob(os.path.join(d, "*.jsonl"))):
        rank = int(Path(f).name.split("_", 1)[0]); sid = Path(f).stem.split("_", 1)[1]
        layers = collections.defaultdict(list)
        for l in open(f, encoding="utf-8"):
            r = json.loads(l); layers[r["layer"]].append(r)
        yield rank, sid, layers


def build_g24(a, gate_id):
    snap = json.load(open(a.g24, encoding="utf-8")); g24rows = snap["rows"]; g24date = snap.get("date")
    stats = collections.Counter(); recs = []; cands = []
    for rank, sid, L in services_iter(a.services):
        w = L["work"][0]; man = (L.get("manifestation") or [{}])[0]
        inc = w["cond"]["income"]
        if inc.get("st") != "V":
            continue
        q = inc.get("q", ""); m = re.match(r"^\[([^\]]+)\]\s*", q); body = q[m.end():] if m else q
        base = {"id": f"G24:{sid}:cond.income.unit", "task": "gov24_services", "subject_id": sid,
                "subject_name": man.get("service_name") or w["scheme"].get("name"), "rank": rank, "work_id": w["work_id"],
                "field": "cond.income.unit", "value": inc.get("unit"), "q": body,
                "src": {"kind": "gov24" if inc.get("src") == "G24" else "other", "provider": "정부24(행정안전부) 공개 서비스 정보",
                        "service_id": sid, "section": m.group(1) if m else None, "snapshot": g24date,
                        "url": man.get("gov24_url")},
                "as_of": AS_OF, "by": inc.get("by"), "reviewed": False}
        reason = None
        if inc.get("src") != "G24": reason = "src_not_g24_no_local_text"
        elif len(body) < MIN_Q: reason = "q_short"
        elif not any(isinstance(v, str) and body in v for v in g24rows.get(sid, {}).values()): reason = "q_mismatch"
        if reason:
            stats["excluded_" + reason] += 1; cands.append({**base, "grade": "후보", "exclude_reason": reason}); continue
        recs.append({**base, "grade": "확정", "audit_gate": gate_id})
    return recs, cands, stats


def write_jsonl(p, rows):
    with open(p, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def main():
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    ap = argparse.ArgumentParser()
    for k in ("audit", "services", "g24", "sd_results", "sd_pre", "sd_final", "sd_rows", "out"):
        ap.add_argument("--" + k.replace("_", "-"), required=True)
    a = ap.parse_args()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    audit = load_audit(a.audit)
    gates = eval_gates(audit)
    gmap = {g["gate_id"]: g for g in gates}
    assert gmap["GATE-SD-ITEM-v22"]["verdict"].startswith("통과")
    assert gmap["GATE-G24-INCOME-UNIT"]["verdict"].startswith("통과")
    sd, sd_c, sd_s = build_shared_docs(a, audit, "GATE-SD-ITEM-v22")
    g, g_c, g_s = build_g24(a, "GATE-G24-INCOME-UNIT")
    write_jsonl(out / "shared_docs.jsonl", sd)
    write_jsonl(out / "gov24_income_unit.jsonl", g)
    write_jsonl(out / "candidates.jsonl", sd_c + g_c)
    # audit evidence: only the lines of the gate sets
    keep = {l for gg in gates for l in gg["audit_line_ids"]}
    write_jsonl(out / "audit_gates_records.jsonl",
                [{**{k: v for k, v in r.items() if k != "_line"}, "audit_id": f"AUD-20261210-L{r['_line']:05d}",
                  "gate_id": next(gg["gate_id"] for gg in gates if r["_line"] in gg["audit_line_ids"])}
                 for r in audit if r["_line"] in keep])
    for gg in gates:
        gg["audit_ids"] = f"AUD-20261210-L{min(gg['audit_line_ids']):05d}..L{max(gg['audit_line_ids']):05d}"
        del gg["audit_line_ids"]
    json.dump(gates, open(out / "audit_gates.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    # CSV (flat)
    with open(out / "snapshot.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id", "task", "field", "value", "q", "subject_id", "subject_name", "src_kind", "effective_or_snapshot", "as_of", "grade", "audit_gate"])
        for r in sd:
            for k, v in r["value"].items():
                w.writerow([r["id"], r["task"], k, v, r["q"], r["subject_id"], r["subject_name"], "law", r["src"]["effective"], r["as_of"], r["grade"], r["audit_gate"]])
        for r in g:
            w.writerow([r["id"], r["task"], r["field"], r["value"], r["q"], r["subject_id"], r["subject_name"], "gov24", r["src"]["snapshot"], r["as_of"], r["grade"], r["audit_gate"]])
    manifest = {"snapshot": "common-layer v1", "as_of": AS_OF, "label": LABEL,
                "files": {"shared_docs.jsonl": len(sd), "gov24_income_unit.jsonl": len(g), "candidates.jsonl": len(sd_c) + len(g_c)},
                "cells": {"shared_docs.doc": len(sd), "shared_docs.sharing": len(sd), "shared_docs.procedure": len(sd),
                          "shared_docs.target": len(sd), "gov24_services.cond.income.unit": len(g)},
                "stats": {"shared_docs": dict(sd_s), "gov24": dict(g_s)},
                "gates": [{k: gg[k] for k in ("gate_id", "verdict", "counts", "audit_ids")} for gg in gates],
                "sources": {"law": "법제처 국가법령정보 공개 원문(2026-12-10 시행 현행판)", "gov24": "정부24 공개 서비스 정보 스냅숏"},
                "sha256": {}}
    for p in ("shared_docs.jsonl", "gov24_income_unit.jsonl", "candidates.jsonl", "audit_gates_records.jsonl", "snapshot.csv"):
        manifest["sha256"][p] = hashlib.sha256((out / p).read_bytes()).hexdigest()
    json.dump(manifest, open(out / "manifest.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(json.dumps({k: manifest[k] for k in ("files", "stats", "gates")}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
