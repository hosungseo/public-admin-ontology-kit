"""Unit test for the OpenAI-compatible lane (mocked HTTP, no key or network)."""
import json, os, sys, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lanes  # noqa: E402


class OaiLane(unittest.TestCase):
    def test_oai_uses_base_url_and_key(self):
        reply = {'choices': [{'message': {'content': json.dumps({'N1': {'items': []}})}}], 'usage': {}}
        env = {'OPENAI_API_KEY': 'k', 'OPENAI_BASE_URL': 'http://example.test/v1/'}
        with mock.patch.dict(os.environ, env), mock.patch.object(lanes, '_post', return_value=reply) as p:
            out, usd = lanes.call_api('oai:some-model', 'text')
        self.assertEqual(out, {'N1': {'items': []}}); self.assertEqual(usd, 0.0)
        self.assertEqual(p.call_args.args[0], 'http://example.test/v1/chat/completions')
        self.assertEqual(p.call_args.args[1], 'k'); self.assertEqual(p.call_args.args[2]['model'], 'some-model')

    def test_missing_key_is_clear(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, 'OPENAI_API_KEY not set'):
                lanes.call_api('oai:m', 'text')


if __name__ == '__main__':
    unittest.main()
