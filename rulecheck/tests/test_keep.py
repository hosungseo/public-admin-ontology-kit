import contextlib
import io
import pathlib
import tempfile
import unittest
from unittest import mock

from rulecheck import __main__ as cli
from rulecheck import report
from rulecheck.__main__ import main
from rulecheck.check import Checker
from rulecheck.judge import quoted
from rulecheck.tests.test_carry import Fake

RULE = '제1조(목적) 이 규정은 신고 업무의 처리에 필요한 사항을 정하는 것을 목적으로 하며, 모든 부서의 직원에게 똑같이 적용한다.\n제2조(기한) 신고는 받은 날부터 7일 안에 처리하고 그 결과를 알린다.\n부칙\n이 규정은 2025. 1. 1.부터 시행한다.'
# (statute, number changed)
CHANGED = [('1.5퍼센트', '15퍼센트'), ('15퍼센트', '1.5퍼센트'), ('1.5퍼센트', '5퍼센트'), ('115명', '15명'), ('3.5일 이내', '35일 이내'), ('30일 이내', '60일 이내'), ('1,000만원', '100만원'),
           ('1,500원', '15,000원'), ('12,000제곱미터', '2,000제곱미터'), ('0.05', '0.5'), ('0.05', '005'), ('제3조, 제5조', '제35조'), ('제1호·제2호', '제12호'), ('3, 5', '35'), ('2025. 1. 11.', '2025. 11. 1.'),
           ('2025. 1. 11.', '2025. 1. 1'), ('100분의 5', '100분의 50'), ('100분의 50', '100분의 5'), ('10 20', '1020'), ('5배', '50배')]
SAME = [('1,000만원', '1000만원'), ('1.5퍼센트', '1.5 퍼센트'), ('2025. 1. 1.', '2025.1.1.'), ('제3조, 제5조에', '제3조제5조에'), ('1. 3명 이상', '3명 이상'), ('특별시ㆍ광역시', '특별시·광역시'),
        ('“신고”란', '"신고"란'), ('5일 <개정 2025. 1. 1.> 이내', '5일 이내'), ('제1ㆍ2항', '제1·2항'), ('3명 이상 5명 이하', '3명 이상 5명')]


class T(unittest.TestCase):
    def test_changed_numbers_are_not_quotes(self):
        for a, b in CHANGED:
            self.assertFalse(quoted(f'그 값은 {b}', f'그 값은 {a}으로 한다') or quoted(b, f'그 값은 {a}으로 한다'), (a, b))

    def test_true_quotes_still_pass(self):
        for a, b in SAME:
            self.assertTrue(quoted(b, f'그 값은 {a}으로 한다'), (a, b))
        self.assertFalse(quoted(' ,. ', '글, 글.'))

    def test_second_run_leaves_the_first_alone(self):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / '규정').mkdir()
            (d / '규정' / '신고규정.txt').write_text(RULE, encoding='utf-8')
            # No network: the rule cites no statute, and the agency-name table is left empty.
            old, Checker._load_orgs = Checker._load_orgs, lambda self: setattr(self, 'orgs', [])
            try:
                with contextlib.redirect_stdout(io.StringIO()) as o, contextlib.redirect_stderr(io.StringIO()):
                    run = lambda: main([str(d / '규정'), '--out', str(d / '결과'), '--cache', str(d / 'c')])
                    run()
                    names = sorted(p.name for p in (d / '결과').iterdir())
                    for p in (d / '결과').iterdir():
                        p.write_text('담당자가 적은 글', encoding='utf-8')
                    run()
                    run()
            finally:
                Checker._load_orgs = old
            self.assertEqual(names, ['확인할곳.csv', '확인할곳.html', '확인할곳.json'])
            self.assertTrue(all(p.read_text(encoding='utf-8') == '담당자가 적은 글' for p in (d / '결과').iterdir()))
            for n in ('결과-2', '결과-3'):
                self.assertEqual(sorted(p.name for p in (d / n).iterdir()), names)
            self.assertIn('결과-3', o.getvalue())

    def test_writers_never_replace_a_file(self):
        with tempfile.TemporaryDirectory() as d:
            for w, a in ((report.write_csv, ()), (report.write_html, ({},)), (report.write_json, ({},))):
                p = pathlib.Path(d) / w.__name__
                p.write_text('x')
                with self.assertRaises(FileExistsError):
                    w(p, [], '20261222', *a)
                self.assertEqual(p.read_text(), 'x')

    def test_a_result_saved_under_another_name_also_counts(self):
        with tempfile.TemporaryDirectory() as d:
            o = pathlib.Path(d) / '결과'
            self.assertEqual(report.fresh(o), o)
            self.assertEqual(report.fresh(o), o)  # empty folder is reused
            (o / '확인할곳_메모.csv').write_text('x')
            self.assertEqual(report.fresh(o).name, '결과-2')


class Screen(unittest.TestCase):
    def go(self, files, *more):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / '규정').mkdir()
            for n, t in files.items():
                (d / '규정' / n).write_text(t, encoding='utf-8')
            with mock.patch.object(cli, 'Law', Fake), mock.patch.object(Checker, '_load_orgs', lambda s: setattr(s, 'orgs', [])), \
                    contextlib.redirect_stdout(io.StringIO()) as o, contextlib.redirect_stderr(io.StringIO()) as e:
                n = main([str(d / '규정'), '--out', str(d / '결과'), *more])
            return n, o.getvalue() + e.getvalue(), (d / '결과').exists()

    def test_nothing_to_read(self):
        n, s, made = self.go({})
        self.assertEqual((n, made), (1, False))
        self.assertIn('폴더에 파일이 없습니다', s)
        n, s, made = self.go({'규정.hwp': 'x'})
        self.assertEqual((n, made), (1, False))
        self.assertIn('hwpx로 저장', s)
        self.assertIn('읽을 수 없는 형식', s)

    def test_unknown_law_is_told_on_screen(self):
        t = '제1조(목적) 이 규정은 「없는이름법」 제3조에 따른다.\n부칙\n이 규정은 2025. 6. 1.부터 시행한다.'
        for more in ((), ('--preview',)):
            n, s, _ = self.go({'규정.txt': t}, *more)
            self.assertEqual(n, 0)
            self.assertIn('점검하지 않은 법령 1개: 「없는이름법」', s)


if __name__ == '__main__':
    unittest.main()
