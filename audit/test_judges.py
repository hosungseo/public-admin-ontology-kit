"""Unit tests for audit judge adapters with mocked HTTP responses (no network, no keys)."""
import json, sys, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
import judges  # noqa: E402

ANS = {'N1': {'doc': '예'}}


class Resolve(unittest.TestCase):
    def test_no_key_errors(self):
        with self.assertRaisesRegex(judges.JudgeConfigError, 'No audit judge key'):
            judges.resolve({})

    def test_unknown_judge(self):
        with self.assertRaisesRegex(judges.JudgeConfigError, 'not one of'):
            judges.resolve({'AUDIT_JUDGE': 'gpt', 'GEMINI_API_KEY': 'k'})

    def test_selected_judge_without_key(self):
        with self.assertRaisesRegex(judges.JudgeConfigError, 'needs ANTHROPIC_API_KEY'):
            judges.resolve({'AUDIT_JUDGE': 'claude', 'GEMINI_API_KEY': 'k'})

    def test_auto_picks_available_key(self):
        self.assertEqual(judges.resolve({'UPSTAGE_API_KEY': 'u'}), ('solar', 'u', 'solar-pro2'))

    def test_model_override(self):
        self.assertEqual(judges.resolve({'AUDIT_JUDGE': 'claude', 'ANTHROPIC_API_KEY': 'a', 'CLAUDE_MODEL': 'm'})[2], 'm')


class Adapters(unittest.TestCase):
    def run_judge(self, env, reply):
        with mock.patch.object(judges, '_post', return_value=reply) as p:
            out, label = judges.ask('질문', env)
        return out, label, p.call_args

    def test_gemini(self):
        reply = {'candidates': [{'content': {'parts': [{'text': '```json\n' + json.dumps(ANS) + '\n```'}]}}]}
        out, label, call = self.run_judge({'GEMINI_API_KEY': 'g'}, reply)
        self.assertEqual(out, ANS); self.assertEqual(label, 'gemini:gemini-2.5-flash')
        self.assertIn('generativelanguage.googleapis.com', call.args[0]); self.assertEqual(call.args[1], {'x-goog-api-key': 'g'})

    def test_claude(self):
        reply = {'content': [{'type': 'text', 'text': json.dumps(ANS, ensure_ascii=False)}]}
        out, label, call = self.run_judge({'AUDIT_JUDGE': 'claude', 'ANTHROPIC_API_KEY': 'a'}, reply)
        self.assertEqual(out, ANS); self.assertTrue(label.startswith('claude:'))
        self.assertEqual(call.args[0], 'https://api.anthropic.com/v1/messages'); self.assertEqual(call.args[2]['model'], 'claude-sonnet-5-5')

    def test_solar(self):
        reply = {'choices': [{'message': {'content': '답: ' + json.dumps(ANS, ensure_ascii=False)}}]}
        out, label, call = self.run_judge({'AUDIT_JUDGE': 'solar', 'UPSTAGE_API_KEY': 'u'}, reply)
        self.assertEqual(out, ANS); self.assertEqual(label, 'solar:solar-pro2')
        self.assertEqual(call.args[1], {'Authorization': 'Bearer u'})


if __name__ == '__main__':
    unittest.main()
