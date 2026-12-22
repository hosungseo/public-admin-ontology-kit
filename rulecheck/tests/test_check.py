import unittest
from rulecheck.check import Checker, Rule, _meant, _nearer
from rulecheck.law import Law, moves
from rulecheck.units import split_articles, title_of, is_deleted


def law_text(s):
    a, _ = split_articles(s)
    return {k: dict(title=title_of(x['text']), text=x['text'], deleted=is_deleted(x['text']), moved=moves(x['text'])) for k, x in a.items()}


OLD = law_text('''제1조(목적) 이 법은 통계를 정한다.
제4조(정의) 신고란 관청에 알리는 일을 말한다.
제4조의2(기본계획) 시장은 오 년마다 신고 기본계획을 세운다.
제5조(신고 방법) ① 신고하려는 사람은 신청서를 관할 구청장에게 내야 한다.
② 구청장은 신고를 받은 날부터 칠 일 안에 접수증을 내주어야 한다.
③ 신고자의 비밀은 누구도 정당한 까닭 없이 다른 사람에게 알려서는 안 된다.
제6조(과태료) 신고하지 않은 사람에게는 과태료를 물린다. 금액은 대통령령으로 정한다.
제7조(위원회) 위원회는 위원장 한 명과 위원 열 명으로 구성하고 임기는 두 해로 한다.''')
NEW = law_text('''제1조(목적) 이 법은 통계를 정한다.
제4조(정의) 신고란 관청에 알리는 일을 말한다.
제4조의2(기본계획) 시장은 오 년마다 신고 기본계획을 세운다.
제5조(신고 방법) ① 신고하려는 사람은 신청서를 관할 구청장에게 내야 한다.
② 구청장은 신고 내용이 모자라면 기간을 정하여 고치도록 요구할 수 있다.
③ 구청장은 신고를 받은 날부터 칠 일 안에 접수증을 내주어야 한다.
④ 신고자의 비밀은 누구도 정당한 까닭 없이 다른 사람에게 알려서는 안 된다.
제6조 삭제 <2025. 1. 1.>
제7조(교육) 시장은 해마다 공무원에게 신고 업무 교육을 하여야 한다.
제8조(위원회) 위원회는 위원장 한 명과 위원 열 명으로 구성하고 임기는 두 해로 한다.''')


class Fake:
    date = '20261222'

    def versions(self, n):
        v = [dict(ef='20200101', pub='20200101', mst='1', name='신고법'), dict(ef='20250101', pub='20250101', mst='2', name='신고법')]
        if n in ('신고법', '옛신고법', '딴신고법'):  # the last one is a wrong answer of the lookup
            return dict(name='신고법', abbr='', vers=v, cur=v[-1], gap=None)
        return None

    def history_names(self, n):
        return [{'법령명': n, 'ef_yd': '20100101', '제개정': '일부개정', 'MST': '1' if n == '옛신고법' else '77'}] if n in ('옛신고법', '딴신고법') else []

    def at(self, n, d):
        return [x for x in self.versions(n)['vers'] if x['ef'] <= d][-1]

    def text(self, v):
        return OLD if v['mst'] == '1' else NEW

    def settle(self, *a):
        return False

    def later_parts(self, *a):
        return []

    ahead_days = later_parts

    def future(self, n):
        return None, {}


def run(body, date='20220101'):
    ck = Checker(Fake())
    ck.orgs = [dict(old='환경부', new=['기후에너지환경부'], law='정부조직법', cur=dict(ef='20261002', mst='9'), hit=[('기후에너지환경부', '29', '14. 기후에너지환경부')])]
    a, _ = split_articles('제1조(목적) 이 규정은 「신고법」(이하 "법"이라 한다)에 따른다.\n' + body)
    return [(f.kind, f.law_at, f.now, f.sure) for f in ck.check(Rule('규정', a, date=date))]


class Parts(Fake):
    """The act in force today has a last part next July. Another act repeals 제5조 in March, and today's page shows that already."""
    def __init__(self):
        self._settled, self.kept = set(), {}

    later_parts = Law.later_parts
    ahead_days = Law.ahead_days
    settle = Law.settle

    def coming(self, n):
        return [dict(ef='20270301', pub='20260901', mst='3', name='신고법'), dict(ef='20270701', pub='20250101', mst='2', name='신고법')]

    def day_list(self, n, ef):
        return {'5'} if ef == '20270301' else {'9'}

    def call(self, name, **a):
        return {'적용버전': {'mst': '2', 'ef_yd': '20250101'}, '조문_원문': {'본문': NEW['5']['text']}}

    def text(self, v):
        return self.kept.setdefault(v['mst'], dict(Fake.text(self, v), **({'5': dict(title='', text='제5조 삭제 <2025. 1. 1.>', deleted=True, moved=[])} if v['mst'] == '2' else {})))


class T(unittest.TestCase):
    def test_part_that_is_not_in_force_yet(self):
        ck = Checker(Parts())
        ck.orgs = []
        r = lambda: Rule('규정', split_articles('제1조(목적) 이 규정은 「신고법」에 따른다.\n제2조(가) 「신고법」 제5조에 따른다.')[0], date='20220101')
        self.assertEqual([f.kind for f in ck.check(r())], [])
        ck.law.settle = lambda *a: False
        ck.law.kept = {}
        self.assertEqual([f.kind for f in ck.check(r())][:1], ['삭제된 조문'])

    def test_same_paragraph_is_quiet(self):
        self.assertEqual(run('제2조(가) 법 제5조제1항에 따른다.'), [])

    def test_moved_paragraph(self):
        self.assertEqual(run('제2조(가) 법 제5조제3항에 따라 비밀을 지킨다.'), [('옮겨 간 항·호·목', '제5조제3항', '제5조제4항', '높음')])

    def test_deleted_moved_missing(self):
        self.assertEqual(run('제2조(가) 법 제6조에 따른다.')[0][0], '삭제된 조문')
        self.assertEqual(run('제2조(가) 법 제7조에 따른다.')[0][:3], ('옮겨 간 조문', '제7조', '제8조'))
        self.assertEqual(run('제2조(가) 법 제9조에 따른다.')[0][0], '없는 조문')
        self.assertEqual(run('제2조(가) 법 제5조제9항에 따른다.')[0][0], '없는 항·호·목')

    def test_fits_current_title(self):
        self.assertEqual(run('제2조(가) 법 제7조에 따른 교육을 말한다.')[0][0], '옮겨 간 조문')  # title too short to decide

    def test_each_item_words(self):
        self.assertEqual(run('제2조(가) 법 제5조제1항 각 호 및 각 목에 따른다.'), [])

    def test_written_after_change_is_quiet(self):
        self.assertEqual(run('제2조(가) 법 제5조제3항에 따른다.', '20260101'), [])

    def test_names(self):
        self.assertEqual(run('제2조(가) 「옛신고법」에 따른다.')[0][0], '법령 이름이 바뀜')
        self.assertEqual(run('제2조(가) 환경부장관과 협의한다.')[0][0], '기관 이름이 바뀜')
        self.assertEqual(run('제2조(가) 기후에너지환경부장관, 구 환경부, 환경부고시 제3호, 환경부문'), [])

    def test_renamed_act_links_to_the_act_not_its_decree(self):
        class Decree(Fake):
            def versions(self, n):
                if n != '옛신고법':
                    return super().versions(n)
                v = [dict(ef='20260101', pub='20260101', mst='9', name='신고법 시행령')]
                return dict(name='신고법 시행령', abbr='', vers=v, cur=v[0], gap=None)
        ck = Checker(Decree())
        ck.orgs = []
        a, _ = split_articles('제1조(목적) 이 규정은 「옛신고법」에 따른다.')
        f = ck.check(Rule('규정', a, date='20220101'))[0]
        self.assertEqual((f.kind, f.law, f.law_date), ('법령 이름이 바뀜', '신고법', '20250101'))
        self.assertIn('lsiSeq=2&', f.url)

    def test_old_law_named_on_purpose(self):
        self.assertEqual(run('제2조(가) 구「옛신고법」에 따른다.'), [])
        self.assertEqual(run('제2조(가) 「옛신고법」 폐지 법률 부칙에 따른다.'), [])

    def test_missing_ui_in_number(self):
        for d in ('20220101', '20260101', ''):
            self.assertEqual(run('제2조(가) 법 제4조2에 따른다.', d)[0][:3], ('조 번호 표기가 다름', '제4조', '제4조의2'))

    def test_unrelated_lookup_answer_is_ignored(self):
        self.assertEqual(run('제2조(가) 「딴신고법」 제9조에 따른다.'), [])

    def test_rule_written_for_a_part_about_to_take_effect(self):
        then, coming = '보호책임자는 필요하면 처리 현황을 수시로 조사할 수 있다.', '보호책임자는 다음 각 호의 업무를 수행한다.'
        self.assertTrue(_meant('법 제31조제3항에 따른 보호책임자의 업무에 준하여 다음 각 호의 업무를 수행한다.', then, coming))
        self.assertFalse(_meant('법 제31조제3항에 따라 처리 현황을 수시로 조사할 수 있다.', then, coming))

    def test_nearer(self):
        now, to = '타당성재조사를 실시하지 아니할 수 있다.', '국회가 의결로 요구하는 사업의 결과를 보고한다.'
        self.assertTrue(_nearer('에 따라 타당성재조사를 실시하지 않은 경우', now, to))
        self.assertFalse(_nearer(' 및 제4항에 따라 타당성재조사를 실시하지 않은 경우', now, to))


if __name__ == '__main__':
    unittest.main()
