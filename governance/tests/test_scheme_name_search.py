#!/usr/bin/env python3
"""제도 이름만 말한 신고·이의신청 질문에서 그 제도의 법령과 민원인 쪽 태그가 앞서는지 확인하는 회귀 시험(가상 법령)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import serve  # noqa: E402
from governance.tests.test_autorag_4tier import _promote_tag_batch  # noqa: E402

# (law, article, title, duty_holder, trigger, deadline, target): invented schemes, no real program names
ROWS = [
    ("새봄수당법", "제9조", "신고", "새봄수당 수급자", "지급정지 사유 발생", "30일 이내", "국민·기업"),
    ("새봄수당법", "제7조", "결정 통지", "시장ㆍ군수ㆍ구청장", "수급권 변동 사유 발생 시", "즉시", "기관→국민"),
    ("푸른연금법 시행규칙", "제11조", "변동 신고", "푸른연금을 받는 사람", "변동 신고 사유 발생", "신고 기한 30일 이내", "국민·기업"),
    ("한빛보상 특별법 시행령", "제8조", "변동 신고", "보상을 받는 사람", "변동 신고 사유 발생", "신고 기한 15일 이내", "국민·기업"),
]


def _rows() -> tuple[list[dict], list[dict]]:
    ledger, view = [], []
    for n, (law, art, title, holder, trigger, deadline, target) in enumerate(ROWS, 1):
        uk = f"LAW:90000{n}/{art}"
        text = f"{law} {art}({title}) {holder} {trigger} {deadline}"
        ledger.append({"eid": f"r{n}", "kind": "law_article", "src_type": "LAW", "unit_key": uk, "human_key": f"{law}/{art}",
                       "law_name": law, "article": art, "effective": "2026-01-01", "sha": f"scheme{n:04}", "text": text})
        view.append({"tag_id": f"apply_duty#{n}", "identity": f"apply_duty::{uk}::S1", "category": "apply_duty", "unit_key": uk,
                     "state": "checked", "certified": False, "mech": "pass", "cite": text, "source": f"{law} {art}({title})", "why": [],
                     "fields": {"kind": "신고(의무)" if target == "국민·기업" else "통지", "duty_holder": holder, "trigger": trigger,
                                "deadline": deadline, "target": target}})
    return ledger, view


class TestSchemeNameSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        canon = root / "canonical"
        canon.mkdir()
        ledger, view = _rows()
        _promote_tag_batch(canon, "law_apply_duty", ledger_rows=ledger, view_rows=view)
        manifest = root / "canonical_manifest.json"
        manifest.write_text(json.dumps({"batches": {"law_apply_duty": {
            "batch": "law_apply_duty", "kind": "tags", "schema_version": "apply_duty@1.0"}}}), encoding="utf-8")
        cls.reg = serve.CanonicalBatchRegistry(canonical_root=canon, manifest_path=manifest)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _sources(self, query: str) -> list[str]:
        return [str(it["source"]) for it in self.reg.search_tier2(query, k=4)[0]]

    def test_scheme_name_leads_to_its_own_law(self) -> None:
        self.assertEqual(self._sources("새봄수당 받는 사람 변동 신고 기한")[0], "새봄수당법 제9조(신고)")

    def test_scheme_name_matches_decree_and_rule(self) -> None:
        self.assertTrue(self._sources("푸른연금 받는 사람 변동 신고 기한")[0].startswith("푸른연금법 시행규칙"))

    def test_agency_notice_leads_when_asked_for(self) -> None:
        self.assertEqual(self._sources("새봄수당 변동 결정 통지")[0], "새봄수당법 제7조(결정 통지)")

    def test_scheme_name_rule_has_no_partial_match(self) -> None:
        by = serve._source_named_by_scheme
        self.assertTrue(by("국민건강보험법 제9조", {"건강보험"}))
        self.assertTrue(by("새봄수당법 시행령 제3조(신청)", {"새봄수당"}))
        self.assertFalse(by("한부모가족지원법 제12조", {"가족"}))
        self.assertFalse(by("장애인연금법 제16조", {"인연금"}))
        self.assertFalse(by("새봄수당 및 지원에 관한 법률 제1조", {"새봄수당"}))

    def test_local_source_card_shows_its_region(self) -> None:
        item = {"kind": "source_text", "unit_key": "G24:1/card", "source": "안전보험 card", "text": "안전보험 안내", "region": "가상시"}
        self.assertEqual(serve._build_fact_card(item, "안전보험", tier=1)["region"], "가상시")
        del item["region"]
        self.assertNotIn("region", serve._build_fact_card(item, "안전보험", tier=1))


if __name__ == "__main__":
    unittest.main()
