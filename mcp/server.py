#!/usr/bin/env python3
"""[DEPRECATED in v3.0] Legacy common-layer v1 MCP server (kept for backwards compatibility).

권장 통합 엔드포인트(v3):
  python3 -m governance.serve mcp --versions data/governance/versions --include-repo-data
  (또는 설치 후: ontology-serve mcp --versions data/governance/versions --include-repo-data)
  → 회-1 인증 원장 + data/confirmed 확정 4,258건 + SQLite FTS5 + 결정론적 그래프를 단일 MCP로 통합 서빙합니다.

Legacy tools follow DESIGN.md v0.7 section 8: search, node, as_of, cite.
JSON-RPC 2.0, newline-delimited on stdin/stdout. Standard library only.
Usage: python3 mcp/server.py [--snapshot DIR]
"""
import json
import os
import re
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SNAP = os.path.join(HERE, "..", "data", "confirmed")
DISCLAIMER = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"
GRADE_RANK = {"확정": 2, "후보": 1, "추정": 0}
PROVISO_RE = re.compile(r"(다만[,，\s].*)$")


def law_url(src):
    name = src.get("law") or ""
    art = src.get("art") or ""
    if not name:
        return src.get("url")
    return f"https://www.law.go.kr/법령/{name.replace(' ', '')}/{art}" if art else f"https://www.law.go.kr/법령/{name.replace(' ', '')}"


def norm_src(src):
    if src.get("kind") == "law":
        return {"law_id": src.get("law_id"), "article": src.get("art"), "paragraph": None,
                "effective": src.get("effective"), "url": law_url(src)}
    return {"law_id": None, "article": src.get("section"), "paragraph": None,
            "effective": src.get("snapshot"), "url": src.get("url"), "service_id": src.get("service_id")}


def proviso_of(q):
    m = PROVISO_RE.search(q or "")
    return m.group(1) if m else None


def bigrams(s):
    s = re.sub(r"\s+", "", s or "")
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else ({s} if s else set())


class Store:
    def __init__(self, snap_dir):
        self.dir = snap_dir
        man_path = os.path.join(snap_dir, "manifest.json")
        if not os.path.isfile(man_path):
            raise FileNotFoundError(f"manifest.json not found in {snap_dir}. 태그 자료(data/confirmed)가 없는 판입니다. python3 -m governance.serve mcp 를 쓰세요.")
        with open(man_path, encoding="utf-8") as mf:
            man = json.load(mf)
        self.as_of = man["as_of"]
        self.snapshot = "common@1"
        self.items, self.subjects, self.raw = {}, {}, {}
        self.by_subject = defaultdict(list)
        for fn in ("shared_docs.jsonl", "gov24_income_unit.jsonl", "candidates.jsonl"):
            p = os.path.join(snap_dir, fn)
            if not os.path.exists(p):
                continue
            with open(p, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        self._add(json.loads(line))
        for sid, ids in self.by_subject.items():
            rows = [self.raw[i] for i in ids]
            best = max(rows, key=lambda r: GRADE_RANK.get(r["grade"], 0))
            self.subjects[sid] = {
                "id": sid, "kind": "조문" if best["src"].get("kind") == "law" else "서비스",
                "label": best["subject_name"], "grade": best["grade"], "reviewed": False, "by": best.get("by"),
                "layer": "common", "q": best["q"], "src": norm_src(best["src"]), "deprecated_by": None, "flags": [],
            }
        self.index = {i: bigrams(self._text(i)) for i in list(self.items) + list(self.subjects)}

    def _add(self, r):
        rid = r["id"]
        if rid in self.items:  # candidates never overwrite a confirmed row
            return
        self.raw[rid] = r
        if r["task"] == "shared_docs":
            v = r["value"]
            kind, label = "서류", v.get("doc")
        else:
            v = {"field": r.get("field"), "value": r.get("value")}
            kind, label = "조건", f"{r['subject_name']} 소득 기준 주체: {r.get('value')}"
        flags = []
        if proviso_of(r["q"]):
            flags.append("has_proviso")
        self.items[rid] = {
            "id": rid, "kind": kind, "label": label, "grade": r["grade"], "reviewed": bool(r.get("reviewed")),
            "by": r.get("by"), "layer": "common", "q": r["q"], "src": norm_src(r["src"]),
            "deprecated_by": None, "flags": flags, "subject_id": r["subject_id"], "subject_label": r["subject_name"],
            "value": v,
        }
        self.by_subject[r["subject_id"]].append(rid)

    def _text(self, i):
        if i in self.items:
            it = self.items[i]
            v = it["value"]
            return " ".join(str(x) for x in [it["label"], it["subject_label"], v.get("procedure", ""), v.get("target", "")])
        return self.subjects[i]["label"]

    def get(self, i):
        return self.items.get(i) or self.subjects.get(i)


def envelope(store, items, notes=None, conflicts=None):
    return {"as_of": store.as_of, "snapshot": store.snapshot, "disclaimer": DISCLAIMER, "items": items,
            "conflicts": conflicts or [],
            "notes": (notes or []) + ["확정 아닌 항목은 단정하지 말 것", "reviewed=false: 사람이 검수하지 않은 값"]}


def err(code, msg):
    return {"error": {"code": code, "message": msg}, "disclaimer": DISCLAIMER}


def public(it):
    return {k: v for k, v in it.items() if k not in ("subject_id",)}


def t_search(store, a):
    q = a.get("query")
    if not isinstance(q, str) or not q.strip():
        return err("BAD_INPUT", "query(문자열)가 필요합니다")
    limit = a.get("limit", 10)
    if not isinstance(limit, int) or limit < 1:
        return err("BAD_INPUT", "limit은 1 이상 정수")
    limit = min(limit, 50)
    gmin = a.get("grade_min")
    if gmin is not None and gmin not in ("확정", "후보"):
        return err("BAD_INPUT", "grade_min은 확정 또는 후보")
    kind = a.get("kind")
    words = [w for w in re.split(r"\s+", q.strip()) if w]
    qb = bigrams(q)
    scored = []
    for i, ib in store.index.items():
        it = store.get(i)
        if kind and it["kind"] != kind:
            continue
        if gmin and GRADE_RANK.get(it["grade"], 0) < GRADE_RANK[gmin]:
            continue
        text = store._text(i)
        exact = sum(1 for w in words if w in text)
        ov = len(qb & ib) / max(1, len(qb))
        s = exact * 1.0 + ov
        if exact == 0 and ov < 0.5:
            continue
        scored.append((s, i))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = [dict(public(store.get(i)), score=round(s, 3)) for s, i in scored[:limit]]
    notes = []
    if a.get("region"):
        notes.append("공통층 1판 항목은 모두 전국 단위(법령·정부24 중앙)라 region으로 제외된 항목 없음")
    if not out:
        notes.append("0건: 제도가 없다는 뜻이 아니라 스냅샷 수록 범위(시행규칙 서류 4,041·정부24 소득 주체 217) 안에 없음")
    return envelope(store, out, notes)


def links_of(store, i, rel_kinds=None):
    links = []
    if i in store.subjects:
        for cid in store.by_subject[i]:
            c = store.items[cid]
            rel = "요구 서류" if c["kind"] == "서류" else "조건"
            links.append({"rel": rel, "target_id": cid, "target_label": c["label"], "grade": c["grade"], "q": c["q"], "src": c["src"]})
    elif i in store.items:
        it = store.items[i]
        s = store.subjects[it["subject_id"]]
        links.append({"rel": "근거", "target_id": s["id"], "target_label": s["label"], "grade": it["grade"], "q": it["q"], "src": it["src"]})
    if rel_kinds:
        links = [x for x in links if x["rel"] in rel_kinds]
    return links


def t_node(store, a):
    i = a.get("id")
    if not isinstance(i, str):
        return err("BAD_INPUT", "id(문자열)가 필요합니다")
    hops = a.get("hops", 1)
    if hops not in (0, 1, 2):
        return err("BAD_INPUT", "hops는 0·1·2")
    it = store.get(i)
    if not it:
        return err("NOT_FOUND", f"스냅샷 수록 범위 안에 없는 id: {i}")
    rk = a.get("rel_kinds")
    out = dict(public(it))
    links = links_of(store, i, rk) if hops >= 1 else []
    if hops == 2:
        seen = {i} | {x["target_id"] for x in links}
        for x in list(links):
            for y in links_of(store, x["target_id"], rk):
                if y["target_id"] not in seen:
                    seen.add(y["target_id"]); links.append(dict(y, via=x["target_id"]))
    out["links"] = links
    return envelope(store, [out])


def t_as_of(store, a):
    i, d = a.get("id"), a.get("date")
    if not isinstance(i, str) or not isinstance(d, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        return err("BAD_INPUT", "id와 date(YYYY-MM-DD)가 필요합니다")
    it = store.get(i)
    if not it:
        return err("NOT_FOUND", f"스냅샷 수록 범위 안에 없는 id: {i}")
    eff = it["src"].get("effective")
    if d > store.as_of:
        return envelope(store, [], [f"스냅샷 밖 날짜: 기준일 {store.as_of} 이후는 수록하지 않음"])
    if eff and d < eff:
        return envelope(store, [], [f"스냅샷 밖 날짜: 이 항목은 {eff} 시행판만 수록. 그 이전 판은 1판에 없음(법제처 get_law_as_of_date로 확인)"])
    return envelope(store, [dict(public(it), effective_from=eff, effective_to=None)])


def t_cite(store, a):
    i = a.get("id")
    if not isinstance(i, str):
        return err("BAD_INPUT", "id(문자열)가 필요합니다")
    it = store.get(i)
    if not it:
        return err("NOT_FOUND", f"스냅샷 수록 범위 안에 없는 id: {i}")
    rows = []
    targets = [store.items[c] for c in store.by_subject[i]] if i in store.subjects else [it]
    for t in targets:
        v = t["value"]
        fields = v.items() if t["kind"] == "서류" else [(v["field"], v["value"])]
        for f, val in fields:
            rows.append({"id": t["id"], "field": f, "value": val, "q": t["q"], "src": t["src"], "grade": t["grade"],
                         "layer": "common", "proviso": proviso_of(t["q"])})
    if a.get("field"):
        rows = [r for r in rows if r["field"] == a["field"]]
    return envelope(store, rows)


TOOLS = [
    {"name": "search", "description": "공통층 스냅샷 1판(법령 시행규칙의 제출 서류 4,041건·정부24 소득 기준 주체 217건)에서 낱말로 항목을 찾는다. 응답마다 grade(확정/후보/추정)·q(원문 인용)·src(조문·시행일·링크)가 붙는다. "
     + DISCLAIMER,
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "kind": {"type": "string", "description": "서류|조건|조문|서비스"},
                     "region": {"type": "string"}, "grade_min": {"type": "string", "enum": ["확정", "후보"]}, "limit": {"type": "integer"}}, "required": ["query"]}},
    {"name": "node", "description": "항목 하나와 이웃(조문→요구 서류, 서류→근거 조문)을 준다. hops 0~2.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "hops": {"type": "integer"}, "rel_kinds": {"type": "array", "items": {"type": "string"}},
                     "region": {"type": "string"}}, "required": ["id"]}},
    {"name": "as_of", "description": "그 날짜에 유효한 판의 항목. 스냅샷은 시행일 판 하나만 담아 그 이전·기준일 이후는 items 빈 목록과 사유.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "date": {"type": "string"}}, "required": ["id", "date"]}},
    {"name": "cite", "description": "항목(또는 조문)의 칸별 값과 원문 인용·출처·등급, 단서(다만…) 원문.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "field": {"type": "string"}}, "required": ["id"]}},
]
HANDLERS = {"search": t_search, "node": t_node, "as_of": t_as_of, "cite": t_cite}


def handle(store, req):
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    m, rid = req.get("method"), req.get("id")
    if rid is None:
        return None
    params = req.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "invalid params"}}
    if m == "initialize":
        res = {"protocolVersion": params.get("protocolVersion", "2025-03-26"), "capabilities": {"tools": {}},
               "serverInfo": {"name": "public-ontology", "version": "0.1.0"}, "instructions": DISCLAIMER}
    elif m == "tools/list":
        res = {"tools": TOOLS}
    elif m == "tools/call":
        name = params.get("name")
        fn = HANDLERS.get(name) if isinstance(name, str) else None
        if not fn:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool"}}
        args = params.get("arguments")
        if args is None:
            args = {}
        elif not isinstance(args, dict):
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "invalid arguments"}}
        out = fn(store, args)
        res = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "isError": "error" in out}
    elif m == "ping":
        res = {}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": rid, "result": res}


def main():
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    snap = DEFAULT_SNAP
    if "--snapshot" in sys.argv:
        idx = sys.argv.index("--snapshot")
        if idx + 1 >= len(sys.argv):
            sys.exit("error: --snapshot requires a directory path")
        snap = sys.argv[idx + 1]
    try:
        store = Store(os.path.abspath(snap))
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(f"error: {exc}")
    # Read bytes when possible: one undecodable line must not end the server
    for line in getattr(sys.stdin, "buffer", sys.stdin):
        if not line.strip():
            continue
        try:
            req = json.loads(line.decode("utf-8") if isinstance(line, bytes) else line)
        except (ValueError, RecursionError):
            write_rpc({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        try:
            out = handle(store, req)
        except Exception as exc:
            out = {"jsonrpc": "2.0", "id": req.get("id"), "error": {"code": -32603, "message": f"internal error ({type(exc).__name__})"}}
        if out is not None:
            write_rpc(out)


def write_rpc(out):
    text = json.dumps(out, ensure_ascii=False)
    try:
        text.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
    except UnicodeEncodeError:
        text = json.dumps(out)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
