import csv
import pathlib
import tempfile
import unittest

from rulecheck import report_preview
from rulecheck.check import Rule
from rulecheck.law import Law, dated, parse_page
from rulecheck.preview import Preview, changed, figures, mask, next_month_end, next_year, on_day, order, overlap, ro, show
from rulecheck.tests.test_check import law_text
from rulecheck.units import split_articles

A = '''제1조(목적) 이 법은 신고를 정한다.
제5조(신고 방법) ① 신고하려는 사람은 신청서를 관할 구청장에게 내야 한다.
② 구청장은 신고를 받은 날부터 7일 안에 접수증을 내주어야 한다.
제6조(과태료) 신고하지 않은 사람에게는 과태료를 물린다. 금액은 대통령령으로 정한다.
제7조(위원회) 위원회는 위원장 한 명과 위원 열 명으로 구성하고 임기는 두 해로 한다.
제9조(보고) 구청장은 결과를 기획재정부장관에게 알린다.'''
B = A.replace('7일 안', '10일 안').replace('제6조(과태료) 신고하지 않은 사람에게는 과태료를 물린다. 금액은 대통령령으로 정한다.', '제6조 삭제 <2026. 10. 1.>').replace('제7조(위원회)', '제8조(위원회)').replace('기획재정부장관', '재정경제부장관')
C = A.replace('이 법은', '이 법률은')  # an act promulgated earlier, effective later: it knows nothing of B


class Fake(Law):
    date = '20261222'

    def __init__(self, names=None, texts=None, repeal=None, order2=False):
        self.names = names or {}
        self.t = texts or {'1': A, '2': B}
        self.gone = repeal
        self.order2 = order2
        self._soon, self._settled, self.cut_lists = {}, set(), set()

    def versions(self, n):
        if n != '신고법':
            return None
        v = [dict(ef='20200101', pub='20200101', mst='1', name='신고법', type='')]
        if self.order2:
            v.append(dict(ef='20261201', pub='20261001', mst='3', name='신고법', type=''))
        return dict(name='신고법', abbr='', vers=v, cur=v[-1], gap=None)

    def history_names(self, n):
        return [{'법령명': '신고법', 'MST': '9', '제개정': '타법폐지', '공포일자': '20261101', 'ef_yd': self.gone}] if self.gone and n == '신고법' else []

    def call(self, name, **a):
        if name == 'compare_law_versions' and a.get('law_name') == '신고법':
            return {'법령명': '신고법', '사이에_시행된_개정': [
                {'ef_yd': '20270301', '공포일자': '20260901', 'mst': '2', '공포번호': '100', '제개정구분': '일부개정'},
                {'ef_yd': '20270501', '공포일자': '20270102', 'mst': '7', '공포번호': '101', '제개정구분': '일부개정'},  # not promulgated yet on the day
                {'ef_yd': '20290101', '공포일자': '20260901', 'mst': '8', '공포번호': '102', '제개정구분': '일부개정'}]}  # beyond the window
        return {}

    def at(self, n, d):
        return self.versions(n)['cur']

    def text(self, v):
        return law_text(self.t[v['mst']])

    def future(self, n):
        return None, {}

    def page(self, p, immutable=False):
        m = '2' if 'lsiSeq=2&' in p else ''
        return f'<input id="lsNm" value="{self.names.get(m, "신고법")}" /> 부칙 영역 <p>부 칙 &lt;법률 제100호, 2026. 9. 1.&gt; (새법)</p><p>제2조(과태료에 관한 경과조치) 이 법 시행 전의 행위에는 제6조의 개정규정에도 불구하고 종전에 따른다.</p>'


def run(text, **k):
    p = Preview(Fake(**k))
    return p, p.check(Rule('내규', split_articles(text)[0], date='20240101'))


class T(unittest.TestCase):
    def test_deletion_ahead(self):
        p, f = run('제1조(목적) 목적이다.\n제2조(과태료) 「신고법」 제6조에 따라 물린다.')
        self.assertEqual([(x['kind'], x['tier'], x['law_at'], x['law_date']) for x in f], [('삭제', 1, '제6조', '20270301')])
        self.assertIn('경과조치', f[0]['supp'][0])
        self.assertEqual(f[0]['by'], '새법')

    def test_move_ahead(self):
        _, f = run('제1조(목적) 목적이다.\n제2조(위원회) 「신고법」 제7조에 따른 위원회를 말한다.')
        self.assertEqual([(x['kind'], x.get('now')) for x in f], [('이동', '제8조')])

    def test_changed_words_used_by_the_rule_are_kept_apart(self):
        _, f = run('제1조(목적) 목적이다.\n제2조(기한) 「신고법」 제5조제2항에 따라 7일 안에 내준다.\n제3조(방법) 「신고법」 제5조에 따라 신청한다.')
        self.assertEqual([(x['art'], x['kind'], x['tier']) for x in f], [('2', '내용 변경', 2), ('3', '내용 변경', 3)])
        self.assertIn('7일', f[0]['before'])
        self.assertIn('10일', f[0]['after'])

    def test_untouched_unit_and_already_off_today_are_silent(self):
        _, f = run('제1조(목적) 목적이다.\n제2조(방법) 「신고법」 제5조제1항에 따라 신청한다.\n제3조(옛) 「신고법」 제44조에 따른다.')
        self.assertEqual(f, [])

    def test_names(self):
        _, f = run('제1조(목적) 「신고법」을 따른다.', names={'2': '신고와 접수에 관한 법률'})
        self.assertEqual([(x['kind'], x['after']) for x in f], [('이름 변경', '「신고와 접수에 관한 법률」')])
        self.assertIn('법률」로', f[0]['why'])
        _, f = run('제1조(목적) 「신고법」을 따른다.\n제2조(과태료) 「신고법」 제6조에 따른다.', repeal='20270201')
        self.assertEqual([(x['kind'], x['law_date'], x['arts']) for x in f], [('폐지', '20270201', ['1', '2'])])

    def test_act_promulgated_earlier_but_effective_later_does_not_undo_newer_text(self):
        # today's text (mst 3) already has 10일; the coming act (mst 2) was written against mst 1
        _, f = run('제1조(목적) 목적이다.\n제2조(기한) 「신고법」 제5조제2항에 따른다.', texts={'1': A, '2': C, '3': B}, order2=True)
        self.assertEqual(f, [])

    def test_figures_of_the_rule_article_count(self):
        # 6개월 is still in another paragraph of the new text, but the one that changed had it too
        a = A.replace('7일 안', '6개월 안').replace('내야 한다', '6개월 안에 내야 한다')
        b = a.replace('받은 날부터 6개월', '받은 날부터 1년')
        _, f = run('제1조(목적) 목적이다.\n제2조(수습) 「신고법」 제5조에 따른다. 기간은 6개월로 한다.', texts={'1': a, '2': b})
        self.assertEqual([(x['tier'], x['hit']) for x in f], [(2, ['6개월'])])
        self.assertEqual(figures('제6조에 따라 2026년 7월 1일부터 1,000만원의 10% 이내'), {'1000만원', '10퍼센트'})

    def test_act_that_takes_effect_in_parts(self):
        """The first day's page already prints the part that only takes effect later: believe the day's own list."""
        class Parts(Fake):
            def call(self, name, **a):
                if name == 'get_law_as_of_date':
                    late = a['date'] >= '20270801'
                    return {'적용버전': {'mst': '2', 'ef_yd': a['date']}, '조문_원문': {'본문': '제5조(신고 방법)', '항': [{'내용': '② 구청장은 신고를 받은 날부터 %s일 안에 접수증을 내주어야 한다.' % (10 if late else 7)}]}}
                if a.get('law_name') != '신고법':
                    return {}
                if a.get('from_date'):
                    return {'법령명': '신고법', '사이에_시행된_개정': [{'ef_yd': d, '공포일자': '20260901', 'mst': '2', '공포번호': '100', '제개정구분': '일부개정'} for d in ('20270301', '20270801')]}
                return {'대비': {'변경조문': [{'조문': '제5조(신고 방법)' if a['date'] == '20270801' else '제6조(과태료)'}]}}

            def text(self, v):
                return self.kept.setdefault((v['mst'], v['ef']), law_text(self.t[v['mst']]))
        law = Parts()
        law.kept = {}
        p = Preview(law)
        f = p.check(Rule('내규', split_articles('제1조(목적) 목적이다.\n제2조(기한) 「신고법」 제5조제2항에 따른다.')[0], date='20240101'))
        self.assertEqual([(x['law_date'], x['law_at']) for x in f], [('20270801', '제5조제2항')])

    def test_part_shown_in_advance_is_listed_apart(self):
        note = '② 구청장은 신고를 받은 날부터 7일 안에 접수증을 내주어야 한다.'
        t = A.replace(note, note + '\n[시행일: 2027. 3. 1.] 제5조제2항')
        p, f = run('제1조(목적) 목적이다.\n제2조(기한) 「신고법」 제5조제2항에 따른다.', texts={'1': t, '2': t})
        self.assertEqual((f, [k[2:] for k in p.part]), ([], [('신고법', '제5조제2항', '20270301')]))

    def test_only_a_name_inside_the_cited_text_is_put_aside(self):
        p, f = run('제1조(목적) 목적이다.\n제2조(보고) 「신고법」 제9조에 따라 알린다.')
        self.assertEqual([(x['kind'], x['tier']) for x in f], [('내용 변경', 4)])
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            report_preview.write(d, f, '20261222', p.until, dict(stats={}, bad=[], unread=[]))
            self.assertEqual([len(list(csv.reader(open(d / n, encoding='utf-8-sig')))) for n in ('시행전확인.csv', '시행전확인_이름만바뀜.csv')], [1, 2])
            self.assertIn('<b>0</b>시행되면 확인할 곳', (d / '시행전확인.html').read_text(encoding='utf-8'))

    def test_agency_names(self):
        p = Preview(Fake())
        p._org = [(dict(ef='20270301', pub='20260901', mst='2'), ['기획재정부'], ['기획예산처', '재정경제부'])]
        f = p.check(Rule('내규', split_articles('제1조(목적) 목적이다.\n제2조(보고) 기획재정부장관에게 알린다.\n제3조(근거) 「기획재정부 직제」와 기획재정부 훈령을 따른다.')[0], date='20240101'))
        self.assertEqual([(x['kind'], x['tier'], x['arts']) for x in f], [('이름 변경', 1, ['2'])])
        p._org = [(dict(ef='20270301', pub='20260901', mst='2'), ['검찰청'], ['공소청'])]
        f = p.check(Rule('내규', split_articles('제1조(목적) 목적이다.\n제2조(보고) 관할지방검찰청 검사장에게 보고한다.\n제3조(이름) 새검찰청에 간다.')[0], date='20240101'))
        self.assertEqual([x['arts'] for x in f], [['2']])

    def test_page_that_already_holds_what_a_later_act_changed(self):
        # mst 3, promulgated after mst 2 but effective before it, made the change; the page of mst 2 shows it as well
        _, f = run('제1조(목적) 목적이다.\n제2조(기한) 「신고법」 제5조제2항에 따른다.', texts={'1': A, '2': B, '3': B}, order2=True)
        self.assertEqual(f, [])

    def test_branch_articles_of_a_page(self):
        # 행정규칙 pages anchor 제3조의2 as J3-0:2, statutes as J3:2
        page = lambda *a: ''.join(f'<a name="{n}" id="{n}"></a><div class="lawcon">{t}</div>' for n, t in a) + '<p></p>'
        for n in ('J3-0:2', 'J3:2', 'J3-2:0'):
            a = parse_page(page(('J3-0:0', '제3조(가) 나'), (n, '제3조의2(다) 라'), ('J4-0:0', '제4조(마) 바')))
            self.assertEqual({k: v['title'] for k, v in a.items()}, {'3': '가', '3의2': '다', '4': '마'})

    def test_small_parts(self):
        self.assertEqual(next_year('20240229'), '20250228')
        self.assertEqual([next_month_end(x) for x in ('20261222', '20261130', '20260105')], ['20270131', '20261231', '20260231'])
        rows = [dict(law_date=d, tier=t, org='', rule='', art='1') for d, t in (('20270301', 1), ('20270110', 3), ('20270201', 1), ('20261230', 3))]
        self.assertEqual([x['law_date'] for x in order(rows, '20261222')], ['20261230', '20270110', '20270201', '20270301'])
        self.assertEqual((ro('시행령'), ro('법률'), ro('제8조')), ('으로', '로', '로'))
        self.assertEqual(mask('기획재정부장관은 제5조에 따라'), mask('재정경제부장관은 제6조의2에 따라'))
        self.assertEqual(overlap('접수 후 7일 이내에', changed('7일 안에 준다', '10일 안에 준다')[0]), ['7일'])
        self.assertEqual(show('① 가나다라.\n② 마바사아.', '① 새로 넣음.\n② 가나다라.\n③ 마바사아.'), ('(지금은 없음. 새로 들어가는 글)', '① 새로 넣음.'))
        self.assertEqual(dated({'본문': '제5조(가)', '항': [{'내용': '① 나', '호': [{'내용': '1. 다', '목': [{'내용': '가. 라'}]}]}]}), '제5조(가)\n① 나\n1. 다\n가. 라')
        self.assertEqual(dated({'본문': '제5조(가)', '항': [{'내용': '<16> 나'}, {'내용': '<20>다'}]}), '제5조(가)\n⑯ 나\n⑳다')

    def test_files(self):
        p, f = run('제1조(목적) =목적이다.\n제2조(과태료) <b>「신고법」 제6조에 따라 물린다.')
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            report_preview.write(d, order(f, '20261222'), '20261222', p.until, dict(stats=dict(p.stats), bad=[], unread=[]))
            r = list(csv.DictReader(open(d / '시행전확인.csv', encoding='utf-8-sig')))
            self.assertEqual((r[0]['시행일'], r[0]['달라지는 것']), ('2027. 3. 1.', '삭제'))
            h = (d / '시행전확인.html').read_text(encoding='utf-8')
            self.assertIn('입법예고', h)
            self.assertNotIn('<b>「신고법」 제6조', h)


class Twins(unittest.TestCase):
    """Two acts that take effect on one day: each place is shown with the act that changes it."""

    class Law(Fake):
        SUPP = {'2': ('100', '제1조(시행일) 이 법은 2027년 3월 1일부터 시행한다.'), '5': ('105', '제1조(시행일) 이 법은 공포한 날부터 시행한다. 다만, 제7조의 개정규정은 2027년 3월 1일부터 시행한다.')}

        def __init__(self, **k):
            b = A.replace('7일 안에 접수증을 내주어야 한다.', '10일 안에 접수증을 내주어야 한다. <개정 2026. 9. 1.>')
            c = b.replace('임기는 두 해로 한다.', '임기는 세 해로 한다. <개정 2026. 11. 1.>')
            super().__init__(texts={'1': A, '2': b, '5': c}, **k)

        def call(self, name, **a):
            if name == 'compare_law_versions' and a.get('law_name') == '신고법' and 'date' not in a:
                return {'법령명': '신고법', '사이에_시행된_개정': [{'ef_yd': '20270301', '공포일자': p, 'mst': m, '공포번호': n, '제개정구분': '일부개정'} for p, m, n in (('20260901', '2', '100'), ('20261101', '5', '105'), ('20261101', '5', '105'))]}
            return {}

        def page(self, p, immutable=False):
            m = '5' if 'lsiSeq=5&' in p else '2'
            n, s = self.SUPP[m]
            return f'<input id="lsNm" value="신고법" /> 부칙 영역 <p>부 칙 &lt;법률 제{n}호, 2026. 9. 1.&gt;</p><p>{s}</p>'

    def test_each_place_names_its_own_act(self):
        fs = Preview(self.Law()).check(Rule('내규', split_articles('제1조(목적) 「신고법」 제5조제2항에 따른다.\n제2조(위원) 「신고법」 제7조에 따른다.')[0], date='20240101'))
        self.assertEqual([(f['law_at'], f['pub'], 'lsiSeq=2&' in f['url']) for f in fs], [('제5조제2항', '20260901', True), ('제7조', '20261101', False)])

    def test_which_day(self):
        c = '제1조(시행일) 이 영은 공포한 날부터 시행한다. 다만, 다음 각 호의 개정규정은 해당 호에서 정하는 날부터 시행한다.\n1. 제9조, 부칙 제3조의 개정규정: 2026년 8월 1일\n2. 제5조제2항, 제50조의3의 개정규정: 2027년 1월 1일'
        self.assertEqual([on_day(c, '20270101', x) for x in ('5', '50의3', '50', '9', '3')], [True, True, False, False, False])
        c = '제1조(시행일) 이 영은 2027년 1월 1일부터 시행한다. 다만, 제9조의 개정규정은 공포한 날부터, 제8조제2항의 개정규정은 2026년 8월 1일부터 시행한다.'
        self.assertEqual([on_day(c, '20270101', x) for x in ('5', '9', '8')], [True, False, True])
        self.assertIsNone(on_day('제1조(시행일) 이 법은 공포 후 1년이 경과한 날부터 시행한다.', '20270101', '5'))

    def test_a_supplementary_article_of_the_same_number_is_not_the_place(self):
        docs = {'2': '제9조 중 “가”를 “나”로 한다.\n부 칙\n제2조(적용례) 제9조의 개정규정은 이 법 시행 이후부터 적용한다.', '5': '부 칙\n제3조(다른 법률의 개정) 신고법 일부를 다음과 같이 개정한다.\n제2조제3호를 삭제한다.'}
        p = Preview(Fake())
        p.law.page = lambda u, immutable=False: '【제정·개정문】\n' + docs['5' if 'lsiSeq=5&' in u else '2'].replace('\n', '<br>')
        f = lambda m, t: [p.names(dict(mst=m, ef='20270301', type=t), x) for x in ('2', '9')]
        self.assertEqual((f('2', '일부개정'), f('5', '타법개정')), ([False, True], [True, False]))


if __name__ == '__main__':
    unittest.main()
