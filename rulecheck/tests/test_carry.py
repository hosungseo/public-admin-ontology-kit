import contextlib
import csv
import io
import json
import pathlib
import re
import tempfile
import unittest
import zipfile
from unittest import mock
from xml.sax.saxutils import escape

from rulecheck import carry
from rulecheck import __main__ as cli
from rulecheck.check import Checker
from rulecheck.law import LawError
from rulecheck.tests.test_check import law_text

LAW = '''제1조(목적) 이 법은 신고를 정한다.
제5조(수수료) ① 신고 수수료는 거래 금액의 1.5퍼센트로 하고 미리 알린다.
② 수수료는 받은 날부터 7일 안에 돌려준다.
제6조 삭제 <2025. 1. 1.>
제8조 삭제 <2025. 1. 1.>'''
RULE = '''제1조(목적) 이 규정은 신고 업무에 필요한 사항을 정하는 것을 목적으로 하며 모든 부서에 적용한다.
제2조(과태료) 과태료는 「신고법」 제6조에 따라 1.5배로 물린다.
제3조(보고) 보고는 「신고법」 제8조에 따라 다달이 한다.
제4조(수수료) 수수료는 「신고법」 제5조에 따라 30일 안에 돌려준다.
부칙
이 규정은 2025. 6. 1.부터 시행한다.'''
SAY = [dict(id=0, law='신고법', art='5', kind='기준', rule_quote='30일 안에 돌려준다', law_quote='7일 안에 돌려준다', why='기간이 다를 수 있습니다.')]


class Fake:
    text_now, broken, cut_lists = LAW, False, ()

    def __init__(self, date=None, **k):
        self.date = date or '20261222'

    def versions(self, n):
        if self.broken:
            raise LawError('연결 끊김')
        v = dict(ef='20250101', pub='20250101', mst='2', name='신고법')
        return dict(name='신고법', abbr='', vers=[v], cur=v, gap=None) if n == '신고법' else None

    def history_names(self, n):
        return []

    def at(self, n, d):
        return self.versions(n)['cur']

    def text(self, v):
        return law_text(self.text_now)

    def settle(self, *a):
        return False

    def later_parts(self, *a):
        return []

    ahead_days = later_parts

    def coming(self, n):
        return []

    def future(self, n):
        return None, {}


class T(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = pathlib.Path(t.name)
        (self.d / '규정').mkdir()
        self.n = 0
        for m in (mock.patch.object(cli, 'Law', Fake), mock.patch.object(Checker, '_load_orgs', lambda s: setattr(s, 'orgs', []))):
            m.start()
            self.addCleanup(m.stop)
        self.put(RULE)

    def put(self, t, name='신고규정'):
        (self.d / '규정' / f'{name}.txt').write_text(t, encoding='utf-8')

    def run_(self, prev=None, law=LAW, say=None, broken=False):
        self.n += 1
        o = self.d / f'결과{self.n}'
        a = [str(self.d / '규정'), '--out', str(o)] + (['--prev', str(prev)] if prev else []) + (['--judge', 'x'] if say is not None else [])
        model = lambda cmd: lambda prompt: ([dict(id=i, keep=True, why='기간이 다를 수 있습니다.') for i in range(len(say))] if '반박' in prompt else self._ids(say, prompt))
        with mock.patch.object(Fake, 'text_now', law), mock.patch.object(Fake, 'broken', broken), mock.patch.object(cli, 'Command', model), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            cli.main(a)
        return o

    @staticmethod
    def _ids(say, prompt):
        i = next(m.group(1) for m in re.finditer(r'### id=(\d+) \[[^\n]*\n<규정 원문>\n제\d+조\(수수료\)', prompt))
        return [dict(x, id=int(i)) for x in say]

    def rows(self, o, n='확인할곳.csv'):
        return list(csv.DictReader(io.StringIO((o / n).read_text(encoding='utf-8-sig'), newline='')))

    def fill(self, o, **kw):
        """Write a decision next to every finding, the way an owner would."""
        r = self.rows(o)
        for x in r:
            x['확인 결과(담당자)'], x['메모'] = '문제없음 ' + x['내규 조문'], '김ㅇㅇ, 1.5배 확인'
            x.update(kw)
        with open(o / '확인할곳.csv', 'w', encoding='utf-8-sig', newline='') as h:
            w = csv.DictWriter(h, r[0].keys())
            w.writeheader()
            w.writerows(r)
        return r

    def states(self, o):
        return {(x['내규 조문'], x['종류']): (x['지난 점검과 견줌'], x['확인 결과(담당자)']) for x in self.rows(o)}

    def gone(self, o):
        return {x['내규 조문']: (x['지난 점검과 견줌'], x['확인 결과(담당자)']) for x in self.rows(o, '지난번에_있던_곳.csv')}

    def test_nothing_changed(self):
        a = self.run_()
        self.fill(a)
        b = self.run_(a)
        self.assertEqual(self.states(b), {('제2조', '삭제된 조문'): ('그대로', '문제없음 제2조'), ('제3조', '삭제된 조문'): ('그대로', '문제없음 제3조')})
        self.assertIn('이어받은 판단: 문제없음 제2조', (b / '확인할곳.html').read_text(encoding='utf-8'))
        self.assertEqual(self.states(self.run_(b)), self.states(b))  # and on to the third time

    def test_changed_texts_never_carry(self):
        a = self.run_()
        self.fill(a)
        for old, new in (('1.5배', '15배'), ('1.5배', '1.6배'), ('물린다', '물리지 않는다'), ('제2조(과태료)', '제2조(가산금)'), ('따라 1.5배로', '따라, 다만 예외로 1.5배로')):
            self.put(RULE.replace(old, new))
            s = self.states(self.run_(a))
            self.assertEqual(s['제2조', '삭제된 조문'], ('글이 바뀌어 다시 확인', ''), (old, new))
            self.assertEqual(s['제3조', '삭제된 조문'][0], '그대로')
        self.put(RULE)
        s = self.states(self.run_(a, law=LAW.replace('제6조 삭제 <2025. 1. 1.>', '제6조 삭제\n종전 규정은 1년 더 쓴다.')))
        self.assertEqual(s['제2조', '삭제된 조문'], ('글이 바뀌어 다시 확인', ''))

    def test_unanswered_change_is_asked_again(self):
        a = self.run_()
        self.fill(a)
        self.put(RULE.replace('1.5배', '2배'))
        b = self.run_(a)
        c = self.run_(b)
        r = next(x for x in self.rows(c) if x['내규 조문'] == '제2조')
        self.assertEqual((r['지난 점검과 견줌'], r['확인 결과(담당자)']), ('글이 바뀌어 다시 확인', ''))
        self.assertIn('문제없음 제2조', r['지난 판단(참고)'])

    def test_renumbered_articles(self):
        a = self.run_()
        self.fill(a)
        L = RULE.split('\n')
        # A new 제2조 pushes the rest down: 제2조 -> 제3조, 제3조 -> 제4조
        self.put('\n'.join([L[0], '제2조(정의) 이 규정에서 쓰는 말은 법에서 정한 바와 같다.', L[1].replace('제2조', '제3조', 1), L[2].replace('제3조', '제4조', 1), L[3].replace('제4조', '제5조', 1), *L[4:]]))
        b = self.run_(a)
        self.assertEqual(self.states(b), {('제3조', '삭제된 조문'): ('그대로', '문제없음 제2조'), ('제4조', '삭제된 조문'): ('그대로', '문제없음 제3조')})
        self.assertIn('제2조에서', self.rows(b)[0]['견준 까닭'])
        # Another text moves into the old number: the old decision follows its text, not the number
        self.put('\n'.join([L[0], '제2조(가산금) 가산금은 「신고법」 제6조에 따라 3배로 물린다.', L[1].replace('제2조', '제3조', 1), *L[4:]]))
        s = self.states(self.run_(a))
        self.assertEqual((s['제2조', '삭제된 조문'], s['제3조', '삭제된 조문']), (('새로 생김', ''), ('그대로', '문제없음 제2조')))

    def test_model_findings(self):
        a = self.run_(say=SAY)
        self.fill(a)
        k = ('제4조', '금액·기한·기준이 다를 수 있음')
        s = self.states(self.run_(a, say=[dict(SAY[0], rule_quote='「신고법」 제5조에 따라 30일 안에 돌려준다', why='다른 말')]))
        self.assertEqual(s[k], ('그대로', '문제없음 제4조'))
        # Same two articles, another remark: the earlier decision was not about this
        s = self.states(self.run_(a, say=[dict(SAY[0], rule_quote='수수료는', law_quote='1.5퍼센트로')]))
        self.assertEqual(s[k][1], '')
        self.assertNotEqual(s[k][0], '그대로')
        s = self.states(self.run_(a, say=SAY, law=LAW.replace('7일', '10일').replace('7일 안에', '10일 안에')))
        self.assertNotIn(k, [x for x, v in s.items() if v[1]])
        self.assertEqual(self.gone(self.run_(a))['제4조'][0], '이번에 못 읽음')  # no model this time
        self.assertEqual(self.gone(self.run_(a, say=[]))['제4조'], ('이번에 안 나옴', '문제없음 제4조'))

    def test_spreadsheet_files(self):
        a = self.run_()
        want = {('제2조', '삭제된 조문'): ('그대로', '문제없음 제2조'), ('제3조', '삭제된 조문'): ('그대로', '문제없음 제3조')}
        r = self.fill(a)
        head = list(r[0])
        body = [[x[h] for h in head] for x in reversed(r)]  # sorted another way
        p = a / '확인할곳.csv'
        for enc, sep in (('cp949', ','), ('utf-16', '\t'), ('utf-8', ';')):
            s = io.StringIO()
            csv.writer(s, delimiter=sep, lineterminator='\r\n').writerows([head] + body)
            p.write_bytes(s.getvalue().encode(enc, 'replace'))
            self.assertEqual(self.states(self.run_(a)), want, enc)
        # the id column was deleted by hand: the visible columns still tell
        s = io.StringIO()
        csv.writer(s).writerows([head[:head.index('식별값')]] + [x[:head.index('식별값')] for x in body])
        p.write_bytes(s.getvalue().encode('cp949', 'replace'))
        self.assertEqual(self.states(self.run_(a)), want)
        # saved as .xlsx beside the untouched CSV
        p.unlink()
        with zipfile.ZipFile(a / '확인할곳.xlsx', 'w') as z:
            ss = list(dict.fromkeys(c for x in [head] + body for c in x))
            col = lambda i: (chr(64 + i // 26) if i >= 26 else '') + chr(65 + i % 26)
            z.writestr('xl/sharedStrings.xml', '<sst xmlns="x">' + ''.join(f'<si><t>{escape(c)}</t></si>' for c in ss) + '</sst>')
            z.writestr('xl/worksheets/sheet1.xml', '<worksheet xmlns="x"><sheetData>' + ''.join('<row>' + ''.join(f'<c r="{col(i)}{n}" t="s"><v>{ss.index(c)}</v></c>' for i, c in enumerate(x) if c) + '</row>' for n, x in enumerate([head] + body, 1)) + '</sheetData></worksheet>')
        self.assertEqual(self.states(self.run_(a)), want)

    def test_two_different_decisions_are_asked_again(self):
        a = self.run_()
        self.fill(a)
        (a / '사본.csv').write_text((a / '확인할곳.csv').read_text(encoding='utf-8-sig').replace('문제없음 제2조', '고쳐야 함'), encoding='utf-8-sig')
        r = next(x for x in self.rows(self.run_(a)) if x['내규 조문'] == '제2조')
        self.assertEqual((r['지난 점검과 견줌'], r['확인 결과(담당자)']), ('글이 바뀌어 다시 확인', ''))
        self.assertIn('고쳐야 함', r['지난 판단(참고)'])

    def test_notes_that_match_nothing_are_reported(self):
        a = self.run_()
        self.fill(a, 식별값='', 내규='딴 이름')
        o = json.loads((self.run_(a) / '확인할곳.json').read_text(encoding='utf-8'))
        self.assertEqual(len(o['지난_점검']['짝을_못_찾은_글']), 2)

    def test_unread_is_not_settled_and_comes_back(self):
        a = self.run_()
        self.fill(a)
        b = self.run_(a, broken=True)
        self.assertEqual(self.gone(b), {'제2조': ('이번에 못 읽음', '문제없음 제2조'), '제3조': ('이번에 못 읽음', '문제없음 제3조')})
        self.assertEqual(self.states(self.run_(b))['제2조', '삭제된 조문'], ('그대로', '문제없음 제2조'))
        (self.d / '규정' / '신고규정.txt').rename(self.d / '규정' / '딴 규정.txt')
        self.assertEqual({v[0] for v in self.gone(self.run_(a)).values()}, {'이번에 못 읽음'})
        (self.d / '규정' / '딴 규정.txt').unlink()
        (self.d / '규정' / '신고규정.txt').write_bytes(b'x')
        self.put(RULE, '남은 규정')
        self.assertEqual({v[0] for v in self.gone(self.run_(a)).values()}, {'이번에 못 읽음'})

    def test_place_taken_out_of_the_rule(self):
        a = self.run_()
        self.fill(a)
        self.put(RULE.replace('「신고법」 제6조에 따라 ', ''))
        g = self.rows(self.run_(a), '지난번에_있던_곳.csv')
        self.assertEqual([(x['지난 점검과 견줌'], x['내규 조문']) for x in g], [('이번에 안 나옴', '제2조')])
        self.assertIn('내규 글이 바뀌었거나', g[0]['까닭'])

    def test_another_version_of_the_tool(self):
        with mock.patch.object(carry, 'tool_version', lambda: 'old'):
            a = self.run_()
        self.fill(a)
        self.assertEqual({v[0] for v in self.states(self.run_(a)).values()}, {'그대로'})  # the texts decide, not the version
        self.put(RULE.replace('「신고법」 제6조에 따라 ', ''))
        self.assertIn('도구 판이 다릅니다', self.rows(self.run_(a), '지난번에_있던_곳.csv')[0]['까닭'])
        # results written before fingerprints existed: nothing is taken over
        self.put(RULE)
        o = json.loads((a / '확인할곳.json').read_text(encoding='utf-8'))
        for f in o['findings']:
            f['extra'].pop('fp')
            f.pop('id')
        (a / '확인할곳.json').write_text(json.dumps(o, ensure_ascii=False), encoding='utf-8')
        b = self.run_(a)
        self.assertEqual({v for v in self.states(b).values()}, {('글이 바뀌어 다시 확인', '')})
        self.assertTrue(all('문제없음' in x['지난 판단(참고)'] for x in self.rows(b)))


if __name__ == '__main__':
    unittest.main()
