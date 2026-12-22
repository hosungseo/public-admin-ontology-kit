#!/usr/bin/env python3
"""check_citations의 주어·뜻 뒤집기 검사와 정본을 붙인 check_answerable의 회귀 시험. runs/ 없이 돈다."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import serve  # noqa: E402
from governance.tests.test_autorag_4tier import _promote_tag_batch  # noqa: E402
from governance.tests.test_release_fixes_serve import ServeFixture, _index, _tag, _unit  # noqa: E402


def _card(cite: str, source: str = "구름배 안전법 제7조", uk: str = "LAW:990201/제7조", **extra) -> dict:
    return {"kind": "tag", "state": "checked", "unit_key": uk, "source": source, "cite": cite, **extra}


FINE = _card("정당한 사유 없이 제5조에 따른 신고를 기간 내에 하지 아니한 자에게는 7만원 이하의 과태료를 부과한다.")
DUTY = _card("구름배를 양도한 선주는 양도한 날부터 20일 이내에 구청장에게 양도신고를 하여야 한다.", uk="LAW:990201/제5조")


def check(sentence: str, card: dict, **others: dict) -> dict:
    return serve.check_citations(f"{sentence} [e1].", {"e1": card, **others})[0]


class SubjectTest(unittest.TestCase):
    """BB-02: 숫자만 맞고 대상이 다른 문장"""

    def test_other_subject_with_the_same_number_fails(self) -> None:
        for sentence in ("꿀벌통 등록을 하지 않으면 7만원 이하의 과태료를 부과한다", "우산 대여 신고를 기간 내에 하지 않으면 7만원 이하의 과태료가 부과됩니다"):
            row = check(sentence, FINE)
            self.assertFalse(row["ok"], sentence)
            self.assertIn("핵심 낱말이 하나도 없음", " ".join(row["issues"]))
        self.assertFalse(check("꿀벌통 등록은 20일 이내에 구청장에게 신고하여야 한다", DUTY)["ok"])

    def test_general_words_alone_are_not_a_subject(self) -> None:
        self.assertTrue(check("기간 안에 신고를 하지 않으면 7만원 이하의 과태료를 부과합니다", FINE)["ok"])

    def test_one_reworded_noun_is_only_a_warning(self) -> None:
        row = check("구름배를 양도한 주인은 20일 이내에 양도신고를 하여야 한다", DUTY)
        self.assertTrue(row["ok"], row)
        self.assertIn("주인", " ".join(row["warnings"]))

    def test_law_name_and_region_of_the_card_count(self) -> None:
        card = _card("사용료는 3천원으로 한다.", source="체육시설 조례 제3조", uk="ORDIN:9900010/제3조", region="경기도 수원시")
        self.assertTrue(check("수원시 체육시설 사용료는 3천원으로 한다", card)["ok"])
        self.assertEqual(serve.EvidenceRegistry._slim_evidence(card)["region"], "경기도 수원시")

    def test_word_in_a_sibling_article_asks_for_that_card(self) -> None:
        sentence = "양도신고를 기간 내에 하지 않으면 7만원 이하의 과태료를 부과한다"
        self.assertFalse(check(sentence, FINE)["ok"])
        row = check(sentence, FINE, e2=DUTY)
        self.assertTrue(row["ok"], row)
        self.assertIn("[e2]", " ".join(row["warnings"]))
        self.assertFalse(check(sentence, FINE, e2=DUTY | {"unit_key": "LAW:990999/제5조"})["ok"])
        self.assertFalse(check(sentence, FINE, e2=DUTY | {"state": "rejected"})["ok"])


class PolarityTest(unittest.TestCase):
    """BB-02: 의무·가능·금지·포함을 뒤집은 문장"""

    def flipped(self, sentence: str, cite: str) -> dict:
        row = check(sentence, _card(cite))
        self.assertFalse(row["ok"], row)
        self.assertIn("뜻이 뒤집힘", " ".join(row["issues"]))
        return row

    def test_clear_flips_fail(self) -> None:
        duty, may, ban = DUTY["cite"], "선주는 구름배의 재측정을 신청할 수 있다.", "선주는 구름배를 개조하여서는 아니 된다."
        for sentence, cite in (
            ("구름배 양도신고는 20일 이내에 하지 않아도 된다", duty), ("구름배를 양도한 선주는 양도신고를 할 필요가 없다", duty),
            ("구름배 양도신고를 해서는 안 됩니다", duty), ("선주는 재측정을 신청할 수 없습니다", may),
            ("선주는 구름배를 개조할 수 있다", ban), ("선주는 구름배를 개조해도 됩니다", ban),
            ("선주에는 법인이 포함되지 않습니다", "선주에는 법인을 포함한다."), ("선주에서 법인은 제외한다", "선주에는 법인을 포함한다."),
        ):
            self.flipped(sentence, cite)

    def test_same_meaning_in_other_words_passes(self) -> None:
        for sentence, cite in (
            ("구름배 양도신고는 20일 이내에 하지 않으면 안 된다", DUTY["cite"]), ("구름배를 양도한 선주는 양도신고를 해야 합니다", DUTY["cite"]),
            ("선주는 구름배를 개조할 수 없습니다", "선주는 구름배를 개조하여서는 아니 된다."),
            ("선주는 재측정을 신청해도 됩니다", "선주는 구름배의 재측정을 신청할 수 있다."),
        ):
            row = check(sentence, _card(cite))
            self.assertTrue(row["ok"], row)
            self.assertNotIn("근거는", " ".join(row.get("warnings", [])), row)

    def test_exceptions_and_conditions_only_warn(self) -> None:
        for sentence, cite in (
            ("구름배 양도신고는 하지 않아도 된다", DUTY["cite"] + " 다만, 상속은 그러하지 아니하다."),
            ("선주가 구름배를 양도하지 않으면 양도신고를 하지 않아도 된다", DUTY["cite"]),
            ("선주가 직접 양도신고를 하지 않아도 된다", DUTY["cite"]),
        ):
            row = check(sentence, _card(cite))
            self.assertNotIn("뜻이 뒤집힘", " ".join(row["issues"]), sentence)
            self.assertTrue(row["warnings"], sentence)

    def test_conditional_or_modifying_wording_is_not_the_conclusion(self) -> None:
        """R2-04"""
        proxy = "재측정의 신청은 문서로 하여야 한다. 대리인은 위임장을 제출하여 재측정을 신청할 수 있다."
        permit = "운항을 하려는 선주는 구청장의 허가를 받아야 한다. 허가를 받지 아니하고 운항한 선주는 5백만원 이하의 벌금에 처한다."
        for sentence, cite in (
            ("재측정을 신청할 수 없으면 대리인이 위임장을 제출해 신청할 수 있습니다", proxy),
            ("재측정을 신청할 수 없는 경우 대리인이 신청할 수 있습니다", proxy), ("재측정을 신청할 수 없더라도 대리인이 신청할 수 있습니다", proxy),
            ("허가를 받지 못하면 선주는 운항할 수 없습니다", permit), ("허가를 받지 못한 선주는 운항할 수 없습니다", permit),
            ("허가를 받지 아니한 선주는 5백만원 이하의 벌금에 처한다", permit),
            ("대리인도 재측정을 신청할 수 있습니다", "재측정을 신청할 수 없는 선주는 대리인을 정한다."),
        ):
            row = check(sentence, _card(cite))
            self.assertNotIn("뜻이 뒤집힘", " ".join(row["issues"]), sentence)

    def test_flip_beside_a_condition_still_fails(self) -> None:
        cite = "재측정은 신청할 수 있다. 선주는 양도신고를 하여야 한다."
        self.flipped("재측정을 신청할 수 없으면 선주는 양도신고를 하지 않아도 됩니다", cite)
        # reported speech still states the conclusion, unlike "~다고 해서"
        for said in ("규정하고 있습니다", "정하고 있습니다"):
            self.flipped(f"선주는 양도신고를 하지 않아도 된다고 {said}", cite)
        self.assertFalse(serve._modal_acts("구름배 양도신고는 하지 않아도 된다고 규정하고 있습니다")[0][3])
        for cond in ("해서", "하더라도", "규정한 경우", "본다면"):
            self.assertTrue(serve._modal_acts(f"구름배 양도신고는 하지 않아도 된다고 {cond}")[0][3], cond)
        self.flipped("선주는 재측정을 신청할 수 없는 것입니다", cite)
        self.flipped("선주는 재측정을 신청할 수 없으므로 양도신고를 하여야 한다", cite)

    def test_result_says_it_is_not_a_guarantee(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            idx = _index(Path(td))
            try:
                out = serve.MCPApp(idx).call_tool("check_citations", {"answer": "근거 없는 문장."})
            finally:
                idx.close()
        self.assertIn("보증이 아니", out["notice"])

    def test_crafted_long_input_stays_fast(self) -> None:
        start = time.monotonic()
        for text in ("가" * 90_000, "신고" * 45_000, "꿀벌통 등록을 하지 않아도 된다. " * 5_000):
            serve._citation_terms(text)
            serve._modal_acts(text)
        self.assertLess(time.monotonic() - start, 10)


class SameNumberTest(unittest.TestCase):
    """recheck-04: 표기만 다른 같은 수는 통과하고 다른 수는 막는다"""

    def numbers(self, answer: str, evidence: str) -> list[str]:
        row = check(f"구름배 보조율과 기간은 {answer}", _card(f"구름배 보조율과 기간은 {evidence}"))
        return [i for i in row["issues"] if "숫자" in i]

    def test_same_value_in_another_notation(self) -> None:
        for answer, evidence in (
            ("30%", "10분의 3"), ("50%", "2분의 1"), ("10분의 3", "30퍼센트"), ("4분의 1", "100분의 25"), ("30일", "삼십일 이내"), ("15일", "십오일"),
            ("100만원", "(단위: 만원) 100"), ("250만원", "(단위: 천원) 1차 1,000 2차 2,500"), ("20%", "(단위: %) 20 이하"),
        ):
            self.assertEqual(self.numbers(answer, evidence), [], (answer, evidence))

    def test_slash_fraction_in_the_source(self) -> None:
        """R2-09"""
        for evidence in ("소득의 2/3를 뺀다", "2/3 이상", "정원의 2 / 3", "2/3에 해당하는 금액"):
            self.assertEqual(self.numbers("3분의 2", evidence), [], evidence)
        self.assertEqual(self.numbers("50%", "비용의 1/2"), [])
        for evidence in ("소득의 1/3을 뺀다", "2/3까지 접수", "2/3 접수", "2/3(월) 시작", "제2/3호", "2026/2/3", "2/3분기", "2/3일"):
            self.assertTrue(self.numbers("3분의 2", evidence), evidence)

    def test_another_value_still_fails(self) -> None:
        for answer, evidence in (
            ("30%", "10분의 2"), ("50%", "3분의 1"), ("10분의 2", "30퍼센트"), ("30일", "이십일 이내"), ("30개월", "삼십일"),
            ("100만원", "(단위: 천원) 100"), ("100만원", "100"), ("100만원", "(단위: 만원) 200, 단위: 원 100"), ("30일", "30"),
        ):
            self.assertTrue(self.numbers(answer, evidence), (answer, evidence))


class MeasuredCasesTest(unittest.TestCase):
    """공개 표본 카드에 직접 쓴 정상 답 56개·틀린 답 56개로 헛막음과 놓침이 늘지 않는지 본다."""

    def test_false_blocks_and_misses_do_not_grow(self) -> None:
        cards: dict[str, dict] = {}
        for path in sorted((ROOT / "examples" / "sample_canonical").glob("*/view.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                cards[row["tag_id"]] = row | {"kind": "tag"}
        lines = (Path(__file__).parent / "fixtures" / "citation_cases.jsonl").read_text(encoding="utf-8").splitlines()
        blocked, missed, silent = [], [], []
        for case in map(json.loads, lines):
            row = check(case["sentence"], cards[case["tag_id"]])
            if case["ok"] and not row["ok"]:
                blocked.append(case["sentence"])
            if not case["ok"] and row["ok"]:
                missed.append(case["sentence"])
                if not row.get("warnings"):
                    silent.append(case["sentence"])
        self.assertLessEqual(len(blocked), 13, blocked)
        self.assertLessEqual(len(missed), 8, missed)
        self.assertEqual(silent, [])


class AnswerableWithCanonicalTest(ServeFixture):
    """BB-06"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        _index(cls.root).close()
        uk = "LAW:990201/제5조"
        _promote_tag_batch(
            cls.root / "canonical", "cloud_boat",
            ledger_rows=[_unit(uk, "구름배 안전법", "제5조", DUTY["cite"])],
            view_rows=[_tag("boat#1", uk, "checked", DUTY["cite"], "구름배 안전법 제5조", "deadline")],
        )
        manifest = json.loads((cls.root / "manifest.json").read_text(encoding="utf-8"))
        manifest["batches"]["cloud_boat"] = {"batch": "cloud_boat", "kind": "tags"}
        (cls.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        cls.idx = serve.FTSIndex(versions_dir=cls.root / "versions", canonical_root=cls.root / "canonical", canonical_manifest=cls.root / "manifest.json")
        cls.app = serve.MCPApp(cls.idx)

    def test_answer_in_an_attached_canonical_is_found(self) -> None:
        out = self.app.call_tool("check_answerable", {"query": "구름배 양도신고 기한"})
        self.assertEqual((out["code"], out["next_tool"]), ("answerable_checked", "search_4tier"))
        self.assertEqual([m["unit_key"] for m in out["matched_canonical"]], ["LAW:990201/제5조"])

    def test_partial_match_sends_the_caller_to_search(self) -> None:
        out = self.idx.check_answerable("구름배 야간운항 허가")
        self.assertEqual((out["code"], out["next_tool"]), ("search_required", "search_4tier"))
        self.assertIn("답이 없다고 하지 말고", out["verdict"])

    def test_canonical_cards_are_not_called_missing(self) -> None:
        """R2-10"""
        for query in ("구름배안전법 신고정지", "구름배안전법 과태료 처분", "구름배안전법 잠수로봇"):
            out = self.idx.check_answerable(query)
            self.assertEqual(out["code"], "search_required", (query, out))
        out = self.idx.check_answerable("잠수로봇 20일 이내 구청장")
        self.assertEqual(out["code"], "unanswerable")
        self.assertIn("다른 낱말만 겹치는 카드가 있으니", out["verdict"])

    def test_nothing_found_still_names_what_was_checked(self) -> None:
        out = self.idx.check_answerable("잠수로봇 대여")
        self.assertEqual(out["code"], "unanswerable")
        self.assertIn("붙인 정본", out["verdict"])

    def test_hidden_local_canonical_asks_for_the_region(self) -> None:
        self.assertEqual(self.idx.check_answerable("별빛 산책 지원")["code"], "region_required")
        self.assertEqual(self.idx.check_answerable("별빛 산책 지원", region="경기도 수원시")["code"], "answerable_checked")

    def test_without_canonicals_the_result_is_unchanged(self) -> None:
        idx = serve.FTSIndex(versions_dir=self.root / "versions")
        try:
            out = idx.check_answerable("구름배 양도신고 기한")
        finally:
            idx.close()
        self.assertEqual(out["code"], "unanswerable")
        self.assertNotIn("next_tool", out)


if __name__ == "__main__":
    unittest.main()
