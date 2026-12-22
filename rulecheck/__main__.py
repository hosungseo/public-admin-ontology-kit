"""내규 정비 점검표 command line."""
import argparse
import datetime as dt
import pathlib
import re
import sys

from . import report
from .check import Checker
from .docs import EXT, ReadError, from_file, from_law
from .judge import Command, judge
from .law import Law, LawError


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, 'reconfigure'):
            s.reconfigure(encoding='utf-8')
    p = argparse.ArgumentParser(prog='rulecheck', description='내규가 가리키는 법령 조문이 지금도 맞는지 확인할 곳을 찾습니다. 개인 실험 도구이며 공식 자료가 아닙니다.')
    p.add_argument('folder', nargs='?', help='내규 파일 폴더 또는 파일 하나 (hwpx, docx, txt, md, 글자 있는 pdf)')
    p.add_argument('--rule', action='append', default=[], help='법제처 행정규칙 이름 (여러 번 쓸 수 있음)')
    p.add_argument('--seq', action='append', default=[], help='법제처 행정규칙 일련번호')
    p.add_argument('--out', default='점검결과', help='결과 폴더. 앞 결과가 있으면 덮지 않고 이름 뒤에 -2, -3을 붙인 새 폴더에 적습니다')
    p.add_argument('--date', help='기준일 YYYYMMDD (기본: 오늘)')
    p.add_argument('--rule-date', help='파일로 넣은 내규의 마지막 개정일 YYYYMMDD (기본: 부칙에서 읽음)')
    p.add_argument('--judge', help='뜻이 달라진 곳을 물어볼 모델 명령. 내규 글이 그 모델로 전달됩니다')
    p.add_argument('--cache', default=str(pathlib.Path.home() / '.cache' / 'rulecheck'), help='받은 법령을 두는 곳')
    p.add_argument('--gap', type=float, default=0.5, help='법제처 호출 사이 쉬는 시간(초)')
    a = p.parse_args(argv)
    if not (a.folder or a.rule or a.seq):
        p.error('폴더나 --rule 이름을 넣어 주십시오.')
    today = dt.date.today().strftime('%Y%m%d')
    for d in (a.date, a.rule_date):
        if d and not re.fullmatch(r'(19|20)\d{6}', d):
            p.error('날짜는 YYYYMMDD 로 넣어 주십시오.')
    if a.date and a.date > today:
        p.error('기준일은 오늘까지만 됩니다.')
    law = Law(date=a.date, cache=a.cache, gap=max(a.gap, 0.2))
    say = lambda s: print(s, file=sys.stderr, flush=True)
    ck = Checker(law, log=say)
    jobs, bad = [], []
    if a.folder:
        f = pathlib.Path(a.folder).expanduser()
        if not f.exists():
            p.error(f'찾을 수 없음: {f}')
        for x in [f] if f.is_file() else sorted(f.rglob('*')):
            if not x.is_file() or x.name.startswith(('.', '~$')):
                continue
            if x.suffix.lower() in EXT:
                jobs.append((x.name, lambda x=x: from_file(x, law.date, a.rule_date)))
            else:
                bad.append((x.name, 'hwp는 한글에서 hwpx로 저장한 뒤 넣어 주십시오' if x.suffix.lower() == '.hwp' else '지원하지 않는 형식'))
    jobs += [(n, lambda n=n: from_law(law, n)) for n in a.rule] + [(q, lambda q=q: from_law(law, seq=q)) for q in a.seq]
    rules, fs = [], []
    for i, (n, get) in enumerate(jobs, 1):
        try:
            r = get()
            x = ck.check(r)
        except (ReadError, LawError) as e:
            bad.append((n, str(e)))
            if '멈춤' in str(e):
                break
            continue
        rules.append(r)
        fs += x
        say(f'[{i}/{len(jobs)}] {n}: 확인할 곳 {len(x)}' + ('' if r.date else ' (개정일을 몰라 옮겨 간 항·호는 못 봄)'))
    stats = dict(ck.stats)
    if a.judge:
        say('모델에 묻습니다. 내규 글이 이 명령으로 전달됩니다: ' + a.judge)
        x, st = judge(ck, rules, fs, Command(a.judge), log=say)
        fs += x
        stats.update({'모델 ' + k.replace('_', ' '): v for k, v in st.items()})
    fs = report.order([f.dict() for f in fs])
    out = report.fresh(a.out)
    if out != pathlib.Path(a.out).expanduser():
        say(f'앞 결과가 있어 새 폴더에 적습니다: {out} (앞 폴더와 적어 두신 글은 그대로 있습니다)')
    nod = [r.name for r in rules if not r.date]
    meta = dict(stats=stats, bad=bad, unresolved=list(ck.unresolved.values()), notes=[f'개정일을 알 수 없는 내규 {len(nod)}개는 옮겨 간 항·호를 찾지 못했습니다: ' + ', '.join(nod[:10])] if nod else [])
    report.write_csv(out / '확인할곳.csv', fs, law.date)
    report.write_html(out / '확인할곳.html', fs, law.date, meta)
    report.write_json(out / '확인할곳.json', fs, law.date, meta)
    for n, why in bad:
        say(f'읽지 못한 파일·규정: {n} - {why}')
    print(f'기준일 {law.date} · 내규 {len(rules)}개 · 확인할 곳 {len(fs)}개 · 읽지 못함 {len(bad)}개 → {out}')
    return 0 if rules else 1


if __name__ == '__main__':
    sys.exit(main())
