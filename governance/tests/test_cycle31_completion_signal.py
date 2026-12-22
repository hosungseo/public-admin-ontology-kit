"""Cycle 31: completion signal that stops reworded re-searches."""
import unittest

from governance import serve


def _payload(keys):
    return {"results": [{"tier": 2, "ref": f"e{i}", "unit_key": k, "source": f"청년기본법 시행령 제{i}조"} for i, k in enumerate(keys, 1)]}


class Cycle31CompletionSignalTest(unittest.TestCase):
    def test_scope_line_always_present(self):
        txt = serve.format_fact_cards_text(_payload(["A", "B"]))
        self.assertIn("[매칭 범위]", txt)
        self.assertIn("청년기본법 시행령", txt)
        self.assertNotIn("[완결]", txt)

    def test_repeat_overlap_line(self):
        txt = serve.format_fact_cards_text(_payload(["A"]), repeat_overlap=0.75)
        self.assertIn("[완결]", txt)
        self.assertIn("75%", txt)

    def test_empty_results_no_scope(self):
        self.assertNotIn("[매칭 범위]", serve.format_fact_cards_text({"results": []}))

    def test_signature(self):
        self.assertEqual(serve._result_signature(_payload(["A", "B"])), {"A", "B"})


if __name__ == "__main__":
    unittest.main()
