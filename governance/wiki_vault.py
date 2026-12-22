#!/usr/bin/env python3
"""LLM Wiki 서브셋 볼트 — 27대 정본·결정론 브리지·EXPC 해석층을 법령 중심 옵시디언 노트로 내보낸다.

전체 정본(수십만 행)을 한 번에 덤프하지 않고, 고른 법령(`--law`, `--query`, `--top-laws`)만
법령 노트 하나에 4계층 권위 구획으로 나눠 쓴다.

  ## 1. 공식 회신·규범 확정 (Tier 1)      certified_g 상태 또는 소관부처 회신(agency_cite)이 붙은 태그
  ## 2. 검증된 절차·의무·벌칙·서식·위임 (Tier 2)   기계 대조를 통과한 정본 태그 + 결정론 브리지(행정규칙·별지서식)
  ## 3. 행정청 법령해석례 [비규범 참고] (Tier 3)    EXPC v2.0 해석층(interp) — 규범 근거로 쓰지 않는다
  ## 4. 보도자료 [비규범 참고] (Tier 4)    `include_press=True`일 때만
  ## 5. 미확정(회신 대기·초안) [근거 아님]    대조·회신을 거치지 않은 태그. 상태를 줄마다 적고 건수·순위에서 뺀다

노트끼리는 [[법령명]]·[[행정규칙명]]·[[별지서식]]·[[민원명]]·[[해석례]] 양방향 위키링크로 잇는다.
빈 구획은 쓰지 않고, 파일 이름의 특수문자는 `digest_loop.note_name`으로 지운다.
정본 폴더(runs/canonical)가 없는 클린 클론에서는 data/governance의 view·ledger만으로 내보낸다.

서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

try:
    from . import DISCLAIMER
    from .digest_loop import _frontmatter, _tag, _text_sha, leftover_notes, note_name
    from .press_ingest import PressTargetMatcher
except ImportError:  # pragma: no cover
    from digest_loop import DISCLAIMER, _frontmatter, _tag, _text_sha, leftover_notes, note_name  # type: ignore[no-redef]
    from press_ingest import PressTargetMatcher  # type: ignore[no-redef]

TIER1_HEAD = "## 1. 공식 회신·규범 확정 (Tier 1)"
TIER2_HEAD = "## 2. 검증된 절차·의무·벌칙·서식·위임 (Tier 2)"
TIER3_HEAD = "## 3. 행정청 법령해석례 [비규범 참고] (Tier 3)"
TIER4_HEAD = "## 4. 보도자료 [비규범 참고] (Tier 4)"
PENDING_HEAD = "## 5. 미확정(회신 대기·초안) [근거 아님]"
NON_NORMATIVE_BADGE = "[비규범]"
EXCLUDED_STATES = frozenset({"rejected", "overridden", "out_of_scope", "stale"})
TIER1_STATES = frozenset({"certified_g"})
# Only these states count as verified; anything else goes to the pending section.
VERIFIED_STATES = frozenset({"checked", "reviewed", "certified_g"})
STATE_LABEL = {"pending_agency_reply": "회신 대기", "draft": "초안", "contested": "회신 값 미확정"}
FOLDERS = {"law": "법령", "admrul": "행정규칙", "form": "별지서식", "minwon": "민원", "interp": "해석례", "press": "보도자료"}
# Batches whose view is a copy of the governance view (not their own tag store).
SKIP_TAG_KINDS = frozenset({"interp", "press"})

CATEGORY_LABEL = {
    "apply_duty": "신청·신고 의무", "penalty": "벌칙", "sanction_detail": "제재 세부", "delegation": "위임",
    "shared_docs": "공동이용 서류", "forms_fields": "서식 기재항목", "law_defs": "정의", "minwon_std": "민원 신청기준",
    "ministry_permits": "인허가·등록·승인 요건",
    "analog_reg_ai_replace": "아날로그 규제", "g24.benefit": "급여", "g24.cond.groups": "대상 조건",
    "g24.cond.recipient": "수급 조건", "g24.general": "일반", "statute_interp": "법령해석", "ordin_interp": "조례해석",
}


def _norm(s: Any) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def _is_verified(r: dict[str, Any]) -> bool:
    state = str(r.get("state") or "")
    return state in VERIFIED_STATES and (state in TIER1_STATES or r.get("mech") != "fail")


def _mentions(text: str, name: str) -> bool:
    """본문이 법령명을 낱말 첫머리에서 언급하는지 본다('유료도로법'은 '도로법' 언급이 아니다)."""
    norm, starts = PressTargetMatcher._norm_with_word_starts(text)
    needle = PressTargetMatcher._norm_with_word_starts(name)[0]
    i = norm.find(needle)
    while i >= 0 and not starts[i]:
        i = norm.find(needle, i + 1)
    return i >= 0


def _law_doc_key(unit_key: str) -> str:
    """'LAW:000001/제3조/제1항' → 'LAW:000001'."""
    return str(unit_key or "").split("/", 1)[0]


def _one_line(s: Any, limit: int = 240) -> str:
    t = re.sub(r"\s+", " ", str(s or "")).strip()
    return t if len(t) <= limit else t[: limit - 1] + "…"


@dataclass
class LawBundle:
    key: str
    name: str
    tags: list[dict[str, Any]] = field(default_factory=list)
    units: dict[str, dict[str, Any]] = field(default_factory=dict)
    admrules: list[dict[str, Any]] = field(default_factory=list)
    forms: list[dict[str, Any]] = field(default_factory=list)
    interps: list[dict[str, Any]] = field(default_factory=list)
    press: list[dict[str, Any]] = field(default_factory=list)
    # Full counts before the per-section limit: admrules, forms, interps.
    totals: Counter = field(default_factory=Counter)


# --- sources ----------------------------------------------------------------

class _TagSource:
    """Read-only tag/ledger access for one batch (sqlite index.db or in-memory rows)."""

    def __init__(self, name: str, *, db: Path | None = None, view: Iterable[dict] = (), ledger: Iterable[dict] = ()):
        self.name = name
        self.db = db
        self._view = list(view) if db is None else []
        self._ledger = list(ledger) if db is None else []
        self._con: sqlite3.Connection | None = None

    def _c(self) -> sqlite3.Connection:
        if self._con is None:
            assert self.db is not None
            self._con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        return self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def law_catalog(self) -> dict[str, str]:
        """LAW doc key → display law name."""
        out: dict[str, str] = {}
        if self.db is None:
            for r in self._ledger:
                uk = str(r.get("unit_key") or "")
                if uk.startswith("LAW:") and r.get("law_name"):
                    out.setdefault(_law_doc_key(uk), str(r["law_name"]))
            return out
        q = ("SELECT unit_key, json_extract(doc_json,'$.law_name') FROM ledger_docs WHERE rowid IN ("
             "SELECT min(rowid) FROM ledger_docs WHERE unit_key >= 'LAW:' AND unit_key < 'LAW;' "
             "GROUP BY substr(unit_key, 1, instr(unit_key, '/') - 1))")
        for uk, name in self._c().execute(q):
            if name:
                out.setdefault(_law_doc_key(uk), str(name))
        return out

    def tag_counts(self) -> Counter:
        c: Counter = Counter()
        if self.db is None:
            for r in self._view:
                uk = str(r.get("unit_key") or "")
                if uk.startswith("LAW:") and _is_verified(r):
                    c[_law_doc_key(uk)] += 1
            return c
        q = ("SELECT substr(unit_key, 1, instr(unit_key, '/') - 1) k, count(*) FROM view_docs "
             f"WHERE unit_key >= 'LAW:' AND unit_key < 'LAW;' AND state IN ({','.join('?' * len(VERIFIED_STATES))}) "
             "GROUP BY k")
        for k, n in self._c().execute(q, sorted(VERIFIED_STATES)):
            c[k] += int(n)
        return c

    def _range(self, table: str, key: str) -> Iterable[dict[str, Any]]:
        if self.db is None:
            rows = self._view if table == "view_docs" else self._ledger
            for r in rows:
                uk = str(r.get("unit_key") or r.get("doc_key") or "")
                if uk == key or uk.startswith(key + "/"):
                    yield r
            return
        q = f"SELECT doc_json FROM {table} WHERE unit_key >= ? AND unit_key < ?"
        for (doc,) in self._c().execute(q, (key + "/", key + "0")):
            yield json.loads(doc)

    def tags_for(self, key: str) -> Iterable[dict[str, Any]]:
        return self._range("view_docs", key)

    def units_for(self, key: str) -> Iterable[dict[str, Any]]:
        return self._range("ledger_docs", key)


def _active_dir(batch_dir: Path) -> Path | None:
    vroot = batch_dir / "versions"
    ptr = vroot / "ACTIVE"
    if ptr.is_file():
        v = ptr.read_text(encoding="utf-8").strip()
        if v and (vroot / v).is_dir():
            return vroot / v
    return None


def _manifest_kinds(manifest: Path | None) -> dict[str, str]:
    if manifest and manifest.is_file():
        try:
            b = json.loads(manifest.read_text(encoding="utf-8")).get("batches") or {}
            return {k: str((v or {}).get("kind") or "") for k, v in b.items()}
        except (ValueError, OSError):
            return {}
    return {}


class CanonicalCorpus:
    """27대 정본(runs/canonical) + data/governance + 결정론 브리지를 법령 단위로 모은다."""

    def __init__(
        self,
        *,
        canonical_root: str | Path | None = None,
        governance_dir: str | Path | None = None,
        bridges_db: str | Path | None = None,
        manifest: str | Path | None = None,
    ):
        self.sources: list[_TagSource] = []
        self.interp_files: list[Path] = []
        self.press_files: list[Path] = []
        root = Path(canonical_root) if canonical_root else None
        kinds = _manifest_kinds(Path(manifest) if manifest else None)
        if root and root.is_dir():
            for sub in sorted(p for p in root.iterdir() if p.is_dir()):
                vdir = _active_dir(sub)
                if vdir is None:
                    continue
                kind = kinds.get(sub.name, "")
                if (vdir / "interp.jsonl").is_file():
                    self.interp_files.append(vdir / "interp.jsonl")
                    kind = kind or "interp"
                if (vdir / "press.jsonl").is_file():
                    self.press_files.append(vdir / "press.jsonl")
                    kind = kind or "press"
                if kind in SKIP_TAG_KINDS or not (vdir / "index.db").is_file():
                    continue
                self.sources.append(_TagSource(sub.name, db=vdir / "index.db"))
            if bridges_db is None and (root / "deterministic_bridges" / "bridges.sqlite").is_file():
                bridges_db = root / "deterministic_bridges" / "bridges.sqlite"
        if governance_dir:
            g = Path(governance_dir)
            view = _read_jsonl(g / "view.jsonl")
            ledger = _read_jsonl(g / "ledger.jsonl")
            if view or ledger:
                self.sources.append(_TagSource("governance", view=view, ledger=ledger))
        self.bridges = Path(bridges_db) if bridges_db and Path(bridges_db).is_file() else None
        self._catalog: dict[str, str] | None = None

    def close(self) -> None:
        for s in self.sources:
            s.close()

    # catalog / selection
    def catalog(self) -> dict[str, str]:
        if self._catalog is None:
            cat: dict[str, str] = {}
            for s in self.sources:
                for k, v in s.law_catalog().items():
                    cat.setdefault(k, v)
            self._catalog = cat
        return self._catalog

    def resolve_law(self, raw: str) -> str | None:
        """법령명·LAW:ID·6자리 번호를 법령 키로 바꾼다. 없으면 None."""
        cat = self.catalog()
        raw = str(raw).strip()
        if raw.startswith("LAW:") and _law_doc_key(raw) in cat:
            return _law_doc_key(raw)
        if re.fullmatch(r"\d{6}", raw) and f"LAW:{raw}" in cat:
            return f"LAW:{raw}"
        n = _norm(raw)
        return next((k for k, v in cat.items() if n and _norm(v) == n), None)

    def select(self, *, laws: Iterable[str] = (), query: str = "", top_laws: int = 0) -> list[str]:
        cat = self.catalog()
        chosen: list[str] = []

        def add(k: str) -> None:
            if k and k not in chosen:
                chosen.append(k)

        for raw in laws:
            add(self.resolve_law(raw) or "")
        if query:
            qn = _norm(query)
            hits = sorted((k for k, v in cat.items() if qn and qn in _norm(v)), key=lambda k: (len(cat[k]), k))
            for k in hits:
                add(k)
        if top_laws > 0:
            counts: Counter = Counter()
            for s in self.sources:
                counts.update(s.tag_counts())
            ranked = [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])) if k in cat]
            if laws or query:
                # narrow an explicit/query selection to its N richest laws (no match stays empty)
                rank = {k: i for i, k in enumerate(ranked)}
                chosen = sorted(chosen, key=lambda k: rank.get(k, 1 << 30))[:top_laws]
            else:
                for k in ranked[:top_laws]:
                    add(k)
        return chosen

    # gathering
    def bundle(self, key: str, *, max_per_section: int = 40) -> LawBundle:
        b = LawBundle(key=key, name=self.catalog().get(key, key))
        seen: set[str] = set()
        for s in self.sources:
            for r in s.tags_for(key):
                ident = f"{r.get('tag_id')}|{r.get('identity')}"
                if ident in seen or str(r.get("state") or "") in EXCLUDED_STATES:
                    continue
                seen.add(ident)
                b.tags.append(r)
            for u in s.units_for(key):
                b.units.setdefault(str(u.get("unit_key")), u)
        self._bridge(b, max_per_section)
        return b

    def _bridge(self, b: LawBundle, limit: int) -> None:
        if not self.bridges:
            return
        con = sqlite3.connect(f"file:{self.bridges}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if {"admrul_law_links", "admrul_nodes"} <= tables:
                q = ("SELECT DISTINCT n.mst, n.name, n.kind, n.ministry, n.art1_snip FROM admrul_law_links l "
                     "JOIN admrul_nodes n ON n.mst = l.mst WHERE l.law_key = ? ORDER BY n.name LIMIT ?")
                b.admrules = [dict(r) for r in con.execute(q, (b.key, limit))]
                b.totals["admrules"] = con.execute(
                    f"SELECT count(*) FROM ({q})", (b.key, -1)).fetchone()[0]
            if "minwon_form_links" in tables:
                q = ("SELECT code, mw_name, mw_org, form_key, form_no, form_title, form_law_name, match_tier, period, fee "
                     "FROM minwon_form_links WHERE law_key = ? OR law_norm IN (?, ?) "
                     "ORDER BY form_law_name, form_no, mw_name LIMIT ?")
                n = _norm(b.name)
                b.forms = [dict(r) for r in con.execute(q, (b.key, n + "시행령", n + "시행규칙", limit))]
                b.totals["forms"] = con.execute(
                    f"SELECT count(*) FROM ({q})", (b.key, n + "시행령", n + "시행규칙", -1)).fetchone()[0]
        finally:
            con.close()

    def attach_interps(self, bundles: dict[str, LawBundle], *, max_per_law: int = 20) -> None:
        for p in self.interp_files:
            for r in _iter_jsonl(p):
                keys = {str(r.get("primary_law_key") or "")}
                for c in r.get("citations") or []:
                    if isinstance(c, dict):
                        keys.add(str(c.get("law_key") or ""))
                for k in keys:
                    if k in bundles:
                        bundles[k].totals["interps"] += 1
                        if len(bundles[k].interps) < max_per_law:
                            bundles[k].interps.append(r)

    def attach_press(self, bundles: dict[str, LawBundle], *, max_per_law: int = 5, scan_limit: int = 200_000) -> None:
        needles = {k: _norm(b.name) for k, b in bundles.items() if len(_norm(b.name)) >= 3}
        for p in self.press_files:
            for i, r in enumerate(_iter_jsonl(p)):
                if i >= scan_limit or all(len(bundles[k].press) >= max_per_law for k in needles):
                    break
                raw = f"{r.get('title') or ''} {str(r.get('body') or '')[:4000]}"
                text = _norm(raw)
                for k, n in needles.items():
                    if len(bundles[k].press) < max_per_law and n in text and _mentions(raw, bundles[k].name):
                        bundles[k].press.append(r)


def _iter_jsonl(p: Path) -> Iterable[dict[str, Any]]:
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue


def _read_jsonl(p: Path) -> list[dict[str, Any]]:
    return list(_iter_jsonl(p)) if p.is_file() else []


# --- rendering --------------------------------------------------------------

def _tag_line(r: dict[str, Any], units: dict[str, dict[str, Any]]) -> str:
    fields = r.get("fields") if isinstance(r.get("fields"), dict) else {}
    parts = [f"{k}={_one_line(v, 80)}" for k, v in fields.items() if v not in ("", None, []) and not str(k).startswith("q_")]
    uk = str(r.get("unit_key") or "")
    loc = "/".join(uk.split("/")[1:]) or uk
    title = (units.get(uk.rsplit("/", 1)[0] + "/본문") or units.get(uk) or {}).get("title") or ""
    head = f"`{loc}`" + (f" ({title})" if title else "")
    line = f"- {head} " + "; ".join(parts[:6])
    if not _is_verified(r):
        state = str(r.get("state") or "")
        line = f"- [{STATE_LABEL.get(state, state or '상태 없음')}] " + line[2:]
        if r.get("mech") == "fail":
            line += " (기계 대조 실패)"
    cite = _one_line(r.get("cite") or r.get("source_cite"), 160)
    if cite:
        line += f"\n  > {cite}"
    if r.get("agency_cite"):
        line += f"\n  - 소관부처 회신: {_one_line(r['agency_cite'], 160)}"
    return line


def _interp_note_name(r: dict[str, Any]) -> str:
    return note_name(f"{r.get('unit_key') or r.get('doc_key')}_{r.get('case_no') or ''}")


def _form_note_name(f: dict[str, Any]) -> str:
    return note_name(f"{f.get('form_law_name')} {f.get('form_no')} {f.get('form_title')}")


def _admrul_note_name(a: dict[str, Any], shared: Iterable[str] = ()) -> str:
    """행정규칙 노트 이름. 다른 규칙과 이름이 겹치면(shared) mst를 붙여 가른다."""
    n = note_name(a["name"])
    return note_name(f"{a['name']} {a.get('mst')}") if n in shared else n


def _more(total: int, shown: int) -> list[str]:
    return [f"- … 외 {total - shown}건(전체 {total}건, --max-per-section으로 늘림)"] if total > shown else []


def _tag_groups(rows: list[dict[str, Any]], units: dict[str, dict[str, Any]]) -> list[str]:
    out: list[str] = []
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[str(r.get("category") or "기타")].append(r)
    for cat in sorted(groups):
        out += [f"### {CATEGORY_LABEL.get(cat, cat)} (`{cat}`, {len(groups[cat])}건)", ""]
        out += [_tag_line(r, units) for r in groups[cat][:40]]
        if len(groups[cat]) > 40:
            out.append(f"- … 외 {len(groups[cat]) - 40}건(서빙 엔진에서 조회)")
        out.append("")
    return out


def render_law_note(b: LawBundle, *, include_press: bool = False, shared_admrul_names: Iterable[str] = ()) -> str:
    verified = [r for r in b.tags if _is_verified(r)]
    pending = [r for r in b.tags if not _is_verified(r)]
    tier1 = [r for r in verified if str(r.get("state") or "") in TIER1_STATES or r.get("agency_cite")]
    tier2 = [r for r in verified if r not in tier1]
    n_admrul = max(b.totals["admrules"], len(b.admrules))
    n_forms = max(b.totals["forms"], len(b.forms))
    n_interps = max(b.totals["interps"], len(b.interps))
    meta = {
        "id": b.key,
        "title": b.name,
        "aliases": [b.name],
        "tags": ["law", "pak_wiki"],
        "tier1_count": len(tier1),
        "tier2_count": len(tier2),
        "tier3_interp_count": n_interps,
        "admrul_links": n_admrul,
        "form_links": n_forms,
        "pending_count": len(pending),
        "disclaimer": DISCLAIMER,
    }
    if include_press:
        meta["tier4_press_count"] = len(b.press)
    out = [f"# {b.name}", "", f"_{DISCLAIMER}_ · 법령 키 `{b.key}`", ""]
    if tier1:
        out += [TIER1_HEAD, ""] + [_tag_line(r, b.units) for r in tier1] + [""]
    if tier2 or b.admrules or b.forms:
        out += [TIER2_HEAD, ""] + _tag_groups(tier2, b.units)
        if b.admrules:
            out += ["### 하위 행정규칙 (결정론 브리지)", ""]
            out += [f"- [[{_admrul_note_name(a, shared_admrul_names)}]] ({a.get('kind') or ''} · {a.get('ministry') or ''})" for a in b.admrules]
            out += _more(n_admrul, len(b.admrules))
            out.append("")
        if b.forms:
            out += ["### 별지서식·민원 (결정론 브리지)", ""]
            for f in b.forms:
                out.append(f"- [[{_form_note_name(f)}]] ← 민원 [[{note_name(f.get('mw_name'))}]]")
            out += _more(n_forms, len(b.forms))
            out.append("")
    if b.interps:
        out += [TIER3_HEAD, "",
                f"> [!note] {NON_NORMATIVE_BADGE} 법제처 등 행정청의 해석이다. 법령 규범과 결이 다를 수 있으며 법적 근거로 인용하지 않는다.", ""]
        for r in b.interps:
            out.append(f"- {NON_NORMATIVE_BADGE} [[{_interp_note_name(r)}]] {_one_line(r.get('title'), 120)} ({r.get('interp_date') or ''})")
        out += _more(n_interps, len(b.interps))
        out.append("")
    if include_press and b.press:
        out += [TIER4_HEAD, "", "> [!caution] 비구속 보충 컨텍스트(보도자료) — 법적 근거로 인용하지 않는다.", ""]
        for r in b.press:
            out.append(f"- {NON_NORMATIVE_BADGE} [[{note_name(r.get('unit_key') or r.get('doc_key'))}]] {_one_line(r.get('title'), 100)} ({r.get('pub_date') or ''})")
        out.append("")
    if pending:
        out += [PENDING_HEAD, "", "> [!warning] 소관부처 회신이나 대조가 끝나지 않은 항목이다. 근거로 인용하지 않는다.", ""]
        out += _tag_groups(pending, b.units)
    return _frontmatter(meta) + "\n".join(out).rstrip() + "\n"


def export_law_vault(
    out_dir: str | Path,
    corpus: CanonicalCorpus,
    *,
    laws: Iterable[str] = (),
    query: str = "",
    top_laws: int = 0,
    include_press: bool = False,
    max_per_section: int = 40,
) -> dict[str, Any]:
    """고른 법령만 4계층 구획 노트 + 양방향 링크 + _INDEX.md(MOC)로 내보낸다.

    찾지 못한 법령·주제어는 not_found로 돌려주고, 고른 법령이 0건이면 폴더를 건드리지 않는다.
    """
    laws = [str(x).strip() for x in laws if str(x).strip()]
    keys = corpus.select(laws=laws, query=query, top_laws=top_laws)
    not_found = [x for x in laws if corpus.resolve_law(x) is None]
    if query and not corpus.select(query=query):
        not_found.append(query)
    if not keys:
        return {"laws": 0, **{k: 0 for k in FOLDERS}, "selected": [], "not_found": not_found, "previous_notes": 0}
    out = Path(out_dir)
    for f in FOLDERS.values():
        (out / f).mkdir(parents=True, exist_ok=True)
    bundles = {k: corpus.bundle(k, max_per_section=max_per_section) for k in keys}
    if bundles:
        corpus.attach_interps(bundles, max_per_law=max_per_section)
        if include_press:
            corpus.attach_press(bundles)

    counts: Counter = Counter()
    admrul_back: dict[str, dict[str, Any]] = {}
    admrul_laws: dict[str, set[str]] = defaultdict(set)
    form_back: dict[str, dict[str, Any]] = {}
    form_laws: dict[str, set[str]] = defaultdict(set)
    minwon_forms: dict[str, set[str]] = defaultdict(set)
    minwon_meta: dict[str, dict[str, Any]] = {}
    interp_back: dict[str, dict[str, Any]] = {}
    interp_laws: dict[str, set[str]] = defaultdict(set)
    press_back: dict[str, dict[str, Any]] = {}
    press_laws: dict[str, set[str]] = defaultdict(set)

    written: dict[str, str] = {}

    def write(folder: str, name: str, text: str) -> None:
        rel = f"{FOLDERS[folder]}/{name}.md"
        (out / rel).write_text(text, encoding="utf-8")
        written[rel] = _text_sha(text)
        counts[folder] += 1

    msts_by_name: dict[str, set[str]] = defaultdict(set)
    for b in bundles.values():
        for a in b.admrules:
            msts_by_name[note_name(a["name"])].add(str(a.get("mst")))
    shared_names = frozenset(n for n, msts in msts_by_name.items() if len(msts) > 1)

    law_names: dict[str, str] = {}
    for k, b in bundles.items():
        ln = note_name(b.name)
        law_names[k] = ln
        write("law", ln, render_law_note(b, include_press=include_press, shared_admrul_names=shared_names))
        for a in b.admrules:
            n = _admrul_note_name(a, shared_names)
            admrul_back[n] = a
            admrul_laws[n].add(ln)
        for f in b.forms:
            fn = _form_note_name(f)
            form_back[fn] = f
            mn = note_name(f.get("mw_name"))
            minwon_forms[mn].add(fn)
            minwon_meta.setdefault(mn, f)
            form_laws[fn].add(ln)
        for r in b.interps:
            n = _interp_note_name(r)
            interp_back[n] = r
            interp_laws[n].add(ln)
        for r in b.press:
            n = note_name(r.get("unit_key") or r.get("doc_key"))
            press_back[n] = r
            press_laws[n].add(ln)

    for n, a in admrul_back.items():
        meta = {"id": f"ADMRUL:{a.get('mst')}", "title": a.get("name"), "tags": ["admrul", _tag(a.get("kind"))],
                "ministry": a.get("ministry") or "", "disclaimer": DISCLAIMER}
        body = [f"# {a.get('name')}", "", f"- 종류: {a.get('kind') or ''} · 소관: {a.get('ministry') or ''}"]
        if a.get("art1_snip"):
            body += ["", "> " + _one_line(a["art1_snip"], 300)]
        body += ["", "## 상위 법령"] + [f"- [[{x}]]" for x in sorted(admrul_laws[n])]
        write("admrul", n, _frontmatter(meta) + "\n".join(body) + "\n")

    for fn, f in form_back.items():
        meta = {"id": f.get("form_key") or fn, "title": f"{f.get('form_no')} {f.get('form_title')}",
                "tags": ["form", _tag(f.get("match_tier"))], "disclaimer": DISCLAIMER}
        body = [f"# {f.get('form_law_name')} {f.get('form_no')} {f.get('form_title')}", ""]
        if f.get("period"):
            body.append(f"- 처리기간: {_one_line(f['period'], 60)}")
        body += ["", "## 근거 법령"] + [f"- [[{x}]]" for x in sorted(form_laws[fn])]
        mws = sorted(m for m, fs in minwon_forms.items() if fn in fs)
        body += ["", "## 이 서식을 쓰는 민원"] + [f"- [[{m}]]" for m in mws]
        write("form", fn, _frontmatter(meta) + "\n".join(body) + "\n")

    for mn, forms in minwon_forms.items():
        m = minwon_meta[mn]
        meta = {"id": f"MINWON:{m.get('code')}", "title": m.get("mw_name"), "tags": ["minwon"],
                "org": m.get("mw_org") or "", "disclaimer": DISCLAIMER}
        body = [f"# {m.get('mw_name')}", "", f"- 소관: {m.get('mw_org') or ''}", "", "## 별지서식"]
        body += [f"- [[{x}]]" for x in sorted(forms)]
        write("minwon", mn, _frontmatter(meta) + "\n".join(body) + "\n")

    for n, r in interp_back.items():
        meta = {"id": r.get("unit_key") or r.get("doc_key"), "title": r.get("title"),
                "tags": ["interpretation", "non_normative", _tag(r.get("authority_tier") or "EXPC")],
                "interp_date": r.get("interp_date") or "", "layer": "interp", "non_normative": True,
                "disclaimer": DISCLAIMER}
        body = [f"# {NON_NORMATIVE_BADGE} {r.get('title')}", "",
                f"> [!warning] {NON_NORMATIVE_BADGE} {r.get('authority_badge') or '행정청 해석층'} — 법적 근거(규범)로 인용하지 않는다.", ""]
        for label, k in (("질의 요지", "query_summary"), ("회답", "answer")):
            if r.get(k):
                body += [f"## {label}", "", _one_line(r[k], 800), ""]
        body += ["## 관련 법령"] + [f"- [[{x}]]" for x in sorted(interp_laws[n])]
        write("interp", n, _frontmatter(meta) + "\n".join(body) + "\n")

    for n, r in press_back.items():
        meta = {"id": r.get("unit_key"), "title": r.get("title"), "tags": ["press", "non_binding"],
                "pub_date": r.get("pub_date") or "", "disclaimer": DISCLAIMER}
        body = [f"# {NON_NORMATIVE_BADGE} {r.get('title')}", "",
                "> [!caution] 비구속 보충 컨텍스트(보도자료) — 법적 근거로 인용하지 않는다.", "",
                f"- 부처: {r.get('norm_agency') or r.get('raw_ministry') or ''} · 날짜: {r.get('pub_date') or ''}",
                "", "## 관련 법령"] + [f"- [[{x}]]" for x in sorted(press_laws[n])]
        write("press", n, _frontmatter(meta) + "\n".join(body) + "\n")

    # drop empty folders so the vault has no empty sections
    for f in FOLDERS.values():
        d = out / f
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()

    idx = ["---", "tags: [index, moc]", "---", "# 공공행정온톨로지키트 위키 목차 (MOC)", "", f"_{DISCLAIMER}_", "",
           "권위 4계층: Tier 1 공식 회신·규범 확정 → Tier 2 검증 정본·결정론 브리지 → "
           f"Tier 3 행정청 해석례 {NON_NORMATIVE_BADGE} → Tier 4 보도자료 {NON_NORMATIVE_BADGE}(옵션)", ""]
    sel = []
    if laws:
        sel.append("법령 지정 " + ", ".join(laws))
    if query:
        sel.append(f"주제어 '{query}'")
    if top_laws:
        sel.append(f"상위 {top_laws}개 법령")
    idx.append("선택: " + ("; ".join(sel) or "(없음)"))
    if not_found:
        idx.append("찾지 못함: " + ", ".join(not_found))
    idx += ["", "## 법령", ""]
    for k in keys:
        b = bundles[k]
        n_ok = sum(1 for r in b.tags if _is_verified(r))
        idx.append(f"- [[{law_names[k]}]] — 태그 {n_ok} · 미확정 {len(b.tags) - n_ok} · 해석례 {b.totals['interps']} · "
                   f"행정규칙 {b.totals['admrules']} · 서식 {b.totals['forms']}")
    for folder, label in (("admrul", "행정규칙"), ("form", "별지서식"), ("minwon", "민원"), ("interp", "해석례 [비규범]"), ("press", "보도자료 [비규범]")):
        if counts[folder]:
            idx += ["", f"## {label} ({counts[folder]}건)", "", f"- 폴더 `{FOLDERS[folder]}/`"]
    # Laws are often exported into one folder over several runs, so earlier notes are reported, not deleted.
    _removed, previous = leftover_notes(out, "law_vault", written, remove=False)
    if previous:
        idx += ["", f"## 이번에 갱신하지 않은 이전 노트 ({len(previous)}건)", "",
                "> [!warning] 앞선 내보내기에서 만든 노트다. 지금 자료와 다를 수 있으니 다시 내보내 확인한다.", ""]
        idx += [f"- [[{Path(rel).stem}]]" for rel in previous if rel.startswith(FOLDERS["law"] + "/")]
    (out / "_INDEX.md").write_text("\n".join(idx) + "\n", encoding="utf-8")
    result = {"laws": len(keys), **{k: counts[k] for k in FOLDERS}, "selected": [bundles[k].name for k in keys],
              "not_found": not_found, "previous_notes": len(previous)}
    return result


# Built from parts so the public-hygiene scanner does not flag this source file itself.
_ABS_PATH = re.compile("/" + "Users/|/" + "home/[a-z]|C:" + r"\\" + "Users")
_LINK = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")


def verify_vault(out_dir: str | Path) -> dict[str, Any]:
    """깨진 링크·빈 파일·절대경로·비규범 격리를 점검한다(외부 호출용: 내보낸 위키를 배포 전에 확인할 때 쓴다)."""
    out = Path(out_dir)
    notes = {p.stem: p for p in out.rglob("*.md")}
    broken: list[str] = []
    empty: list[str] = []
    abs_paths: list[str] = []
    leak: list[str] = []
    tier12_interp: list[str] = []
    for stem, p in notes.items():
        text = p.read_text(encoding="utf-8")
        if not text.strip() or text.strip().endswith("---") and text.count("\n") < 3:
            empty.append(stem)
        for m in _LINK.finditer(text):
            if m.group(1).strip() not in notes:
                broken.append(f"{stem} -> {m.group(1)}")
        if _ABS_PATH.search(text):
            abs_paths.append(stem)
        if re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(^|[^0-9])01[016789]-?[0-9]{3,4}-?[0-9]{4}", text):
            leak.append(stem)
        if p.parent.name == FOLDERS["law"]:
            before_t3 = text.split(TIER3_HEAD, 1)[0]
            if "[[EXPC" in before_t3 or f"{NON_NORMATIVE_BADGE} [[" in before_t3:
                tier12_interp.append(stem)
        if p.parent.name == FOLDERS["interp"] and NON_NORMATIVE_BADGE not in text:
            tier12_interp.append(stem)
    return {"notes": len(notes), "broken_links": broken, "empty": empty, "abs_paths": abs_paths,
            "pii": leak, "interp_isolation_violations": tier12_interp}
