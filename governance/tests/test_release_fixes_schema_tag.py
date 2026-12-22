"""Regression tests for the schema_tag release review (offline: every model or judge call is a local stub)."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "tag", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import lanes  # noqa: E402
import schematag as st  # noqa: E402
from audit import judges, yesno  # noqa: E402
from governance import schema_cli as sc  # noqa: E402
from tag import crosscheck  # noqa: E402

TEXT = "제3조(등록) 가상업을 하려는 자는 군수에게 등록하여야 한다."
QUOTE = "가상업을 하려는 자는 군수에게 등록하여야 한다."


def _jsonl(path: Path, rows: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def _read(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _schema(**over) -> dict:
    s = {
        "schema_id": "fx", "version": "1", "title": "가상 태깅", "instructions": "원문에서 그대로 추출한다.",
        "fields": {"kind": {"type": "string", "desc": "종류"}},
        "evidence": {"field": "q", "rule": "원문 그대로 복사", "min_len": 10},
        "routing": {"first": "upstage:one", "escalate": "upstage:two", "budget_usd": 5.0},
    }
    s.update(over)
    return s


def _rows(n: int, text: str = TEXT) -> list[dict]:
    return [{"id": f"LAW:fx:제{i}조@20260101", "text": f"{text} {i}", "law": "가상법", "art": f"제{i}조"} for i in range(1, n + 1)]


@pytest.fixture
def tagger(tmp_path, monkeypatch):
    """run(schema, rows, reply, *args) -> (summary, results, models called). reply(model) returns the raw message content."""
    monkeypatch.setattr(st, "LEDGER", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(st.time, "sleep", lambda *_: None)
    monkeypatch.setenv("UPSTAGE_API_KEY", "stub")
    monkeypatch.setattr(lanes, "GATES", {})

    def run(schema, rows, reply, *args, tokens=1000):
        calls: list[str] = []

        def post(url, key, body, timeout=300):
            calls.append(body["model"])
            out = reply(body["model"])
            content = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
            return {"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": tokens, "completion_tokens": 0}}

        monkeypatch.setattr(lanes, "_post", post)
        sp = tmp_path / "schema.json"
        sp.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
        out = tmp_path / "out"
        argv = ["schematag", "--schema", str(sp), "--rows", str(_jsonl(tmp_path / "rows.jsonl", rows)), "--out", str(out),
                "--no-jev", "--par", "1", *args]
        monkeypatch.setattr(sys, "argv", argv)
        summ = st.main()
        return summ, _read(out / "results.jsonl"), calls

    run.out = tmp_path / "out"
    return run


def _item(**kw) -> dict:
    return {"items": [{"kind": "등록", "q": QUOTE, **kw}]}


# ---- tag/schematag.py

@pytest.mark.parametrize("answer", [{}, {"N1": {"items": []}}])
def test_04_rows_the_model_skipped_are_asked_again(tagger, answer):
    rows = _rows(2)
    _, res, _ = tagger(_schema(), rows, lambda m: answer if m == "one" else {})
    assert res[1]["grade"] == "not_run"
    _, res, calls = tagger(_schema(), rows, lambda m: {"N1": _item(), "N2": _item()})
    assert calls and res[1]["grade"] == "candidate"


def test_04_missing_records_in_an_old_cache_are_ignored(tagger):
    rows = _rows(1)
    tagger(_schema(), rows, lambda m: {"N1": _item()})
    cache = tagger.out / "cache.jsonl"
    rec = _read(cache)[0]
    _jsonl(cache, [{"id": rec["id"], "key": rec["key"], "status": "missing", "item": None}])
    _, res, calls = tagger(_schema(), rows, lambda m: {"N1": _item()})
    assert calls == ["one"] and res[0]["grade"] == "candidate"


def test_04_escalation_model_may_still_answer_a_skipped_batch(tagger):
    _, res, calls = tagger(_schema(), _rows(1), lambda m: {} if m == "one" else {"N1": _item()})
    assert calls == ["one", "two"] and res[0]["grade"] == "candidate"


def test_09_escalation_failure_keeps_the_rows_already_answered(tagger):
    rows = _rows(3)
    summ, res, _ = tagger(_schema(), rows, lambda m: {"N1": _item(), "N2": [], "N3": _item()} if m == "one" else "not json")
    assert [r["grade"] for r in res] == ["candidate", "not_run", "candidate"]
    assert summ["circuit_breaker"]["total_errors"] == 1  # the error still reaches the breaker


def test_10_unreadable_replies_count_against_the_budget(tagger, monkeypatch):
    monkeypatch.setattr(lanes, "USAGE", {**lanes.USAGE, "upstage_usd_est": 0.0})
    n = [0]

    def reply(_model):
        n[0] += 1
        return {"N1": _item()} if n[0] % 2 == 0 else "oops"

    schema = _schema(routing={"first": "upstage:one", "escalate": "upstage:two", "budget_usd": 0.5})
    summ, _, calls = tagger(schema, _rows(12), reply, "--batch", "1", tokens=1_000_000)  # 0.1 USD per call
    spent = summ["spend_usd_this_run"]
    assert spent["haiku"] + spent["sonnet"] == pytest.approx(lanes.USAGE["upstage_usd_est"])
    assert len(calls) <= 6


def test_10_cost_of_a_batch_that_never_parses_is_booked(tagger):
    summ, res, calls = tagger(_schema(), _rows(1), lambda m: "oops", tokens=1_000_000)
    assert res[0]["grade"] == "not_run" and len(calls) == 2
    assert summ["spend_usd_this_run"]["haiku"] == pytest.approx(0.2)


def _tag_cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    schema = tmp_path / "s.json"
    schema.write_text(json.dumps(_schema(), ensure_ascii=False), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}  # no key: the lane fails before any network use
    env.update(SCHEMATAG_LEDGER=str(tmp_path / "ledger.jsonl"), PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, str(ROOT / "tag" / "schematag.py"), "--schema", str(schema), "--rows",
         str(_jsonl(tmp_path / "r.jsonl", _rows(1))), "--out", str(tmp_path / "o"), "--no-jev", *args],
        env=env, capture_output=True, text=True, timeout=120)


def test_11_stopped_run_exits_nonzero_after_writing_results(tmp_path):
    p = _tag_cli(tmp_path)
    assert p.returncode == 2, p.stderr
    assert _read(tmp_path / "o" / "results.jsonl")[0]["grade"] == "not_run"
    assert json.loads((tmp_path / "o" / "summary.json").read_text(encoding="utf-8"))["circuit_breaker"]["tripped"]


def test_11_grade_only_without_errors_exits_zero(tmp_path):
    assert _tag_cli(tmp_path, "--grade-only").returncode == 0


A, B = "신청일부터 30일 이내에 이의신청을 할 수 있다", "수수료는 5천원을 납부하여야 한다"
JOINED_TEXT = f"{A}. 중간 문장이 여기에 있다. {B}."
MULTI = {"field": "q", "rule": "원문 그대로 복사(복수 구간은 ' / '로 연결)", "min_len": 10, "multi_span": True}


@pytest.mark.parametrize("quote,ok", [
    (f"{A} / {B}", True),
    (f"{A} / 수수료는 9천원을 납부하여야 한다", False),
    (f"{A} / 5천", False),
])
def test_12_joined_quotes_are_checked_piece_by_piece(tagger, quote, ok):
    _, res, _ = tagger(_schema(evidence=MULTI), [{"id": "LAW:a@1", "text": JOINED_TEXT}], lambda m: {"N1": _item(q=quote)})
    assert res[0]["grade"] == ("candidate" if ok else "rejected")


def test_12_joined_quotes_stay_forbidden_without_the_flag(tagger):
    _, res, _ = tagger(_schema(), [{"id": "LAW:a@1", "text": JOINED_TEXT}], lambda m: {"N1": _item(q=f"{A} / {B}")})
    assert res[0]["grade"] == "rejected"


def test_12_flag_matches_what_each_schema_asks_for():
    for path in sorted((ROOT / "schemas").glob("*.json")):
        ev = json.loads(path.read_text(encoding="utf-8"))["evidence"]
        assert bool(ev.get("multi_span")) == ("' / '로 연결" in ev["rule"]), path.name


def test_12_joined_quote_does_not_escape_the_proviso_guard():
    main, proviso = "가상업자는 매년 신고하여야 한다", "다만, 휴업한 경우에는 그러하지 아니하다"
    text = f"{main}. {proviso}.\n별도 문장으로 수수료를 정한다."
    assert st.proviso_missed_joined(text, f"{main} / 별도 문장으로 수수료를 정한다")
    assert not st.proviso_missed_joined(text, f"{main} / {proviso}")


@pytest.mark.parametrize("name,item", [
    ("sanction_detail", {"category": "감경·면제", "sanction_type": "감경·면제", "violation": "위반", "q": "과태료를 감경할 수 있다"}),
    ("press_policy_meta", {"policy_name": "가상정책", "q": "가상정책을 추진한다"}),
])
def test_13_omitted_optional_field_equals_empty_string(name, item):
    schema = json.loads((ROOT / "schemas" / f"{name}.json").read_text(encoding="utf-8"))
    empty = {**{f: "" for f, d in schema["fields"].items() if d["type"] == "string"}, **item}
    assert st.apply_postrules([empty], schema["postrules"]) == []
    assert st.apply_postrules([item], schema["postrules"]) == []


def test_13_other_equals_values_do_not_match_a_missing_field():
    rule = [{"type": "drop_if", "field": "kind", "equals": "등록"}]
    assert st.apply_postrules([{"q": QUOTE}], rule) == [{"q": QUOTE}]


def test_08_schematag_graph_keeps_node_ids(tagger):
    schema = _schema(fields={"id": {"type": "string", "desc": "번호"}, "type": {"type": "string", "desc": "종류"}})
    tagger(schema, _rows(1), lambda m: {"N1": {"items": [{"id": "7", "type": "등록", "q": QUOTE}]}})
    graph = _read(tagger.out / "graph.jsonl")
    ids = {g["node"]["id"] for g in graph if "node" in g}
    edges = [g["edge"] for g in graph if "edge" in g]
    assert edges and all(e["from"] in ids and e["to"] in ids for e in edges)


# ---- tag/crosscheck.py

def test_17_agreement_does_not_readopt_an_item_that_missed_a_proviso(tmp_path, monkeypatch):
    base = {"grade": "candidate", "jev": 0.95, "items": [{"kind": "신고", "q": QUOTE}]}
    _jsonl(tmp_path / "a" / "results.jsonl", [{"id": "1", **base}, {"id": "2", **base}])
    _jsonl(tmp_path / "b" / "results.jsonl", [{"id": "1", **base, "proviso_missed": [True]}, {"id": "2", **base}])
    monkeypatch.setattr(sys, "argv", ["crosscheck", "--a", str(tmp_path / "a"), "--b", str(tmp_path / "b"), "--out", str(tmp_path / "x")])
    crosscheck.main()
    assert [r["grade"] for r in _read(tmp_path / "x" / "results.jsonl")] == ["candidate", "adopted"]


# ---- audit/yesno.py

YES = {"kind": "예", "target": "예"}
NO = {"kind": "아니오", "target": "아니오"}


@pytest.fixture
def judge(tmp_path, monkeypatch):
    """run(reply, ...) -> (exit code, summary, calls); reply is the judge's parsed JSON or an exception."""
    monkeypatch.setattr(yesno.time, "sleep", lambda *_: None)
    monkeypatch.setattr(yesno.judges, "resolve", lambda *a: ("solar", "stub", "m"))

    def run(reply, *args, value="신고(의무)", text=TEXT, n=4, schema="apply_duty"):
        calls = [0]

        def ask(_text, *a):
            calls[0] += 1
            if isinstance(reply, Exception):
                raise reply
            return reply, "solar:m"

        monkeypatch.setattr(yesno.judges, "ask", ask)
        ids = [f"k{i}" for i in range(n)]
        _jsonl(tmp_path / "run" / "results.jsonl", [{"id": i, "grade": "adopted", "items": [{"kind": value, "q": text}]} for i in ids])
        rows = _jsonl(tmp_path / "rows.jsonl", [{"id": i, "text": text} for i in ids])
        monkeypatch.setattr(sys, "argv", ["yesno", "--run", str(tmp_path / "run"), "--schema", schema, "--rows", str(rows), *args])
        code = None
        try:
            yesno.main()
        except SystemExit as exc:
            code = exc.code
        f = tmp_path / "run" / "final_summary.json"
        return code, json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}, calls[0]

    return run


@pytest.mark.parametrize("reply", [{}, [], {"answers": [NO]}, {"N1": None}, {"N1": "예"}, ValueError("not json")])
def test_01_no_answer_at_all_demotes_and_fails(judge, reply):
    code, summ, _ = judge(reply)
    assert code and summ["grades"] == {"candidate": 4}


def test_01_partial_answer_demotes_only_the_unanswered_and_asks_again(judge):
    code, summ, _ = judge({"N1": YES})
    assert code is None and summ["grades"] == {"adopted": 1, "candidate": 3}
    code, summ, calls = judge({f"N{i}": YES for i in range(1, 5)})
    assert calls == 1 and summ["grades"] == {"adopted": 4}


def test_01_items_outside_the_sample_stay_unverified(judge):
    _, summ, _ = judge({"N1": YES}, "--sample", "1")
    assert summ["grades"] == {"adopted": 4} and summ["unverified_rows"] == 3


@pytest.mark.parametrize("change", [{"value": "통지"}, {"text": "가상업자는 신고하지 아니한다."}])
def test_15_changed_item_or_source_is_asked_again(judge, change):
    all_yes, all_no = ({f"N{i}": v for i in range(1, 5)} for v in (YES, NO))
    judge(all_yes)
    assert judge(all_no)[2] == 0  # unchanged input: cached
    _, summ, calls = judge(all_no, **change)
    assert calls == 1 and summ["grades"] == {"candidate": 4}


def test_16_unknown_schema_name_is_an_error(judge):
    code, summ, calls = judge({}, schema="penalty_v03")
    assert "penalty_v03" in str(code) and "apply_duty" in str(code) and not summ and calls == 0


# ---- governance/schema_cli.py

def _files(tmp_path: Path, results: list, rows: list | None = None) -> tuple[Path, Path]:
    return _jsonl(tmp_path / "rows.jsonl", rows or [{"id": "R1", "text": TEXT}]), _jsonl(tmp_path / "res.jsonl", results)


def _strict(tmp_path: Path, results: list, rows: list | None = None) -> int:
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps(_schema(), ensure_ascii=False), encoding="utf-8")
    r, x = _files(tmp_path, results, rows)
    try:
        sc.main(["check", "--schema", str(schema), "--rows", str(r), "--results", str(x), "--strict"])
    except SystemExit as exc:
        return exc.code
    return 0


GOOD = {"id": "R1", "items": [{"kind": "등록", "q": QUOTE}]}


def test_03_schema_without_guards_still_checks_length_and_subquotes(tmp_path):
    schema = _schema(subquotes={"kind": {"field": "q_kind"}})
    schema["fields"]["q_kind"] = {"type": "string", "desc": "근거"}
    items = [{"kind": "등록", "q_kind": "등록하여야", "q": QUOTE}, {"kind": "등록", "q_kind": "지어낸 말", "q": QUOTE},
             {"kind": "등록", "q": QUOTE}, {"kind": "", "q": "등록"}]
    rep = sc.check_results_with_schema(schema, *_files(tmp_path, [{"id": "R1", "items": items}]))
    assert [i["passed"] for i in rep["rows"][0]["items"]] == [True, False, False, False]
    assert {"decl_subquote_not_in_source", "decl_missing_subquote", "decl_short_quote"} <= set(rep["issue_counts"])


@pytest.mark.parametrize("results,rows", [
    ([], None),
    ([{"id": "R1", "grade": "not_run"}], None),
    ([GOOD], [{"id": "R1", "text": TEXT}, {"id": "R2", "text": TEXT}]),
])
def test_05_strict_fails_on_empty_unrun_or_missing_rows(tmp_path, capsys, results, rows):
    assert _strict(tmp_path, results, rows) == 1


def test_05_strict_accepts_a_real_empty_extraction(tmp_path, capsys):
    assert _strict(tmp_path, [GOOD]) == 0
    assert _strict(tmp_path, [{"id": "R1", "grade": "no_extraction_unverified", "items": []}]) == 0


def test_05_rejected_rows_are_reported(tmp_path):
    rep = sc.check_results_with_schema(_schema(), *_files(tmp_path, [{"id": "R1", "grade": "rejected", "items": []}]))
    assert rep["rejected_rows"] == 1


def test_05_map_graph_does_not_write_an_empty_graph(tmp_path):
    out = tmp_path / "graph.jsonl"
    with pytest.raises(ValueError):
        sc.build_mapped_graph(_schema(), *_files(tmp_path, [{"id": "R1", "grade": "not_run"}]), out)
    assert not out.exists()


def test_06_verdict_stays_with_its_own_line(tmp_path):
    bad = {"id": "R1", "items": [{"kind": 7, "q": QUOTE}]}  # schema violation
    more = {"id": "R1", "items": [{"kind": "신고", "q": QUOTE}]}
    out = tmp_path / "graph.jsonl"
    sc.build_mapped_graph(_schema(), *_files(tmp_path, [GOOD, bad, more]), out)
    tags = [g["node"] for g in _read(out) if "passed_guard" in g.get("node", {})]
    assert [t["kind"] for t in tags] == ["등록", "신고"]
    assert len({t["id"] for t in tags}) == 2


def test_07_unknown_guard_keys_are_reported():
    base = json.loads((ROOT / "schemas" / "public_ux_writing_v2.json").read_text(encoding="utf-8"))
    assert sc.validate_schema_spec(base)["warnings"] == []
    s = copy.deepcopy(base)
    s["guards"]["forbid_quote_regexs"] = ["x"]
    s["guards"]["label_polarity_rules"][0]["requird_regex"] = "x"
    s["guards"]["graph_mapping"]["relatoin"] = "x"
    s["guard"] = {"min_quote_chars": 3}
    warnings = " ".join(sc.validate_schema_spec(s)["warnings"])
    for key in ("forbid_quote_regexs", "requird_regex", "relatoin", "'guard'"):
        assert key in warnings


def test_08_reserved_field_names_are_rejected():
    for name in ("id", "type", "schema", "grade", "passed_guard"):
        res = sc.validate_schema_spec(_schema(fields={name: {"type": "string", "desc": "값"}}))
        assert not res["valid"] and any(name in e for e in res["errors"])


# ---- schemas/analog_reg_ai_replace.json

def _analog() -> list[dict]:
    return json.loads((ROOT / "schemas" / "analog_reg_ai_replace.json").read_text(encoding="utf-8"))["graderules"]


@pytest.mark.parametrize("link", [", ", "ㆍ", " 또는 ", "나 "])
def test_19_seal_certificate_alternative_is_read_the_same_way(link):
    q = f"신청인은 인감증명서{link}본인서명사실확인서를 제출하여야 한다."
    item = {"reg_type": "종이서면·날인·게시", "sub_type": "종이서면·원본제출", "q": q}
    assert st.apply_postrules([item], _analog()) == []


def test_19_seal_certificate_alone_is_kept():
    item = {"reg_type": "종이서면·날인·게시", "sub_type": "종이서면·원본제출", "q": "신청인은 인감증명서를 제출하여야 한다."}
    assert len(st.apply_postrules([item], _analog())) == 1


def test_20_no_grade_rule_is_listed_twice():
    keys = [json.dumps(r, ensure_ascii=False, sort_keys=True) for r in _analog()]
    assert len(keys) == len(set(keys))
