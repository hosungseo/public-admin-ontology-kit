import unittest
from rulecheck.cite import cites
from rulecheck.units import split_articles, units, unit_label
from rulecheck.law import moves


def run(*lines):
    arts, _ = split_articles('\n'.join(lines))
    return [(c.art, c.name, c.jo, c.unit, c.how) for c in cites(arts)[0]]


class T(unittest.TestCase):
    def test_alias_and_units(self):
        r = run('제1조(목적) 이 규정은 「통계법」(이하 "법"이라 한다) 및 같은 법 시행령(이하 "영"이라 한다)에 따른다.',
                '제2조(정의) 법 제6조제2항 및 제3항제1호가목, 영 제3조의2에 따른다.')
        self.assertEqual(r, [('2', '통계법', '6', ('2', '', ''), '약칭'), ('2', '통계법', '6', ('3', '1', '가'), '약칭'), ('2', '통계법 시행령', '3의2', ('', '', ''), '약칭')])

    def test_alias_after_comma(self):
        r = run('제1조(목적) 「지방공무원 임용령」(이하 "임용령"이라 한다)에 따른다.', '제2조(x) 휴직하는 공무원, 임용령 제3조에 따른다.')
        self.assertEqual(r, [('2', '지방공무원 임용령', '3', ('', '', ''), '약칭')])

    def test_alias_in_quotes(self):
        r = run('제1조(목적) 「국가공무원 복무규칙」(이하 ‘복무규칙’이라 한다)에 따른다.', '제2조(x) ‘복무규칙’ 제23조 제2항에 따른다.')
        self.assertEqual(r, [('2', '국가공무원 복무규칙', '23', ('2', '', ''), '약칭')])

    def test_own_article_is_not_law(self):
        self.assertEqual(run('제1조(목적) 「통계법」을 따른다.', '제2조(x) 제1조제2항에 따른다. 이 규정 제3조에 따른다.'), [])

    def test_same_article(self):
        r = run('제2조(x) 「민법」 제5조제1항 및 같은 조 제3항에 따르며 같은 항 제2호를 본다. 같은 법 제7조도 본다.')
        self.assertEqual([x[2:4] for x in r], [('5', ('1', '', '')), ('5', ('3', '', '')), ('5', ('3', '2', '')), ('7', ('', '', ''))])

    def test_old_law_context_skipped(self):
        self.assertEqual(run('제2조(x) 종전의 「민법」 제5조에 따른다.', '제3조(y) 「민법」(법률 제1호로 개정되기 전의 것을 말한다) 제5조에 따른다.'), [])

    def test_bare_name(self):
        self.assertEqual([x[1:3] for x in run('제2조(x) 국가공무원법 제33조 각 호의 어느 하나')], [('국가공무원법', '33')])

    def test_decree_outside_brackets(self):
        self.assertEqual([x[1:3] for x in run('제2조(x) 「전자정부법」 시행령 제59조와 같은 법 제56조')], [('전자정부법 시행령', '59'), ('전자정부법', '56')])

    def test_group_alias_unused(self):
        self.assertEqual(run('제1조(x) 「가나법」 및 「다라법」(이하 "관계법령"이라 한다)에 따른다.', '제2조(y) 관계법령 제3조에 따른다.'), [])

    def test_units(self):
        u = units('제7조(가) ① 첫째다. 다음 각 호와 같다.\n1. 하나\n가. 작은 것\n2. 둘\n② 둘째다.')
        self.assertIn(('1', '1', '가'), u)
        self.assertIn(('2', '', ''), u)
        self.assertNotIn(('2', '1', ''), u)
        self.assertEqual(unit_label('7의2', ('1', '2', '가')), '제7조의2제1항제2호가목')

    def test_units_plain_items(self):
        u = units('제2조(정의) 이 법에서 뜻은 다음과 같다.\n1. “가”란 것\n2. “나”란 것')
        self.assertIn(('', '2', ''), u)
        self.assertFalse(any(k[0] for k in u))

    def test_moves(self):
        self.assertEqual(moves('제12조 [종전 제12조는 제8조의2로 이동 <2025. 12. 31.>]'), [('12', '8의2', '20251231')])

    def test_split_stops_at_addenda(self):
        a, tail = split_articles('규정\n제1조(목적) 가\n제2조(나) 다\n부칙 <제1호>\n제1조(시행일) 라')
        self.assertEqual(list(a), ['1', '2'])
        self.assertIn('시행일', tail)


if __name__ == '__main__':
    unittest.main()
