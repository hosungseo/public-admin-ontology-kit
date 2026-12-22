"""Cut a tiny, publishable sample out of the local canonical batches (runs/canonical).

A fresh clone has no canonical batches, so tier 2 and tier 3 answers would always be empty.
The sample keeps a few statute, ordinance and MOLEG-interpretation rows; Gov24, Bokjiro, form,
and press rows are left out because their reuse terms are not confirmed.

  python3 tools/build_sample_canonical.py --src runs/canonical --out examples/sample_canonical
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

LAWS = ("식품위생법", "여권법", "주민등록법")
REGIONS = ("천안시", "태백시")
STATUTE = {"sanction_detail": 12, "law_deadline_v11": 12, "law_defs_pure_art2": 10, "penalty_link": 12, "law_apply_duty": 12}
ORDINANCE = {"ordin_deadline_v11": 8, "ordin_defs_g4_final": 6}
INTERP = {"expc_holding_v20": 6}
# The interpretation loader needs these; the long reasoning text is dropped.
INTERP_DROP = ("reason",)


def version_dir(batch: Path) -> Path:
    versions = batch / "versions"
    return versions / (versions / "ACTIVE").read_text(encoding="utf-8").strip()


def rows(path: Path):
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


def write(path: Path, items) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    items = list(items)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in items), encoding="utf-8")
    return len(items)


def pick(view: Path, groups, field: str, limit: int):
    """First `limit` checked rows per group, in file order."""
    kept = {g: [] for g in groups}
    for r in rows(view):
        if r.get("state") != "checked":
            continue
        text = str(r.get(field) or "")
        for g in groups:
            hit = text.startswith(g + " ") if field == "source" else g in text
            if hit and len(kept[g]) < limit:
                kept[g].append(r)
        if all(len(v) >= limit for v in kept.values()):
            break
    return [r for g in groups for r in kept[g]]


def cut_tags(src: Path, out: Path, groups, field: str, limit: int) -> dict:
    vdir = version_dir(src)
    view = pick(vdir / "view.jsonl", groups, field, limit)
    keys = {r["unit_key"] for r in view}
    ledger = []
    for r in rows(vdir / "ledger.jsonl"):
        if r.get("unit_key") in keys:
            ledger.append(r)
            keys.discard(r["unit_key"])
            if not keys:
                break
    if keys:
        raise SystemExit(f"{src.name}: ledger rows missing for {sorted(keys)[:3]}")
    return {"view": write(out / "view.jsonl", view), "ledger": write(out / "ledger.jsonl", ledger)}


def cut_interp(src: Path, out: Path, limit: int) -> dict:
    kept = []
    for r in rows(version_dir(src) / "interp.jsonl"):
        if any(f"「{law}」" in str(r.get("title") or "") for law in LAWS):
            kept.append({k: v for k, v in r.items() if k not in INTERP_DROP})
            if len(kept) >= limit:
                break
    write(out / "view.jsonl", [])
    write(out / "ledger.jsonl", [])
    return {"interp": write(out / "interp.jsonl", kept)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", type=Path, default=Path("runs/canonical"))
    ap.add_argument("--out", type=Path, default=Path("examples/sample_canonical"))
    ap.add_argument("--only", action="append", help="build only this batch (repeatable)")
    a = ap.parse_args()
    for name, n in {**STATUTE, **ORDINANCE, **INTERP}.items():
        if a.only and name not in a.only:
            continue
        # The prefix keeps a sample from being read as the audited batch of the same name.
        src, out = a.src / name, a.out / f"sample_{name}"
        if name in INTERP:
            got = cut_interp(src, out, n)
        elif name in ORDINANCE:
            got = cut_tags(src, out, REGIONS, "region", n)
        else:
            got = cut_tags(src, out, LAWS, "source", n)
        print(name, got, flush=True)


if __name__ == "__main__":
    main()
