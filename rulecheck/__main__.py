"""내규 정비 점검표 command line."""
import argparse
import datetime as dt
import pathlib
import re
import sys

from . import carry, report, report_preview
from .check import Checker
from .docs import EXT, ReadError, from_file, from_law
from .judge import Command, judge
from .law import Law, LawError
from .preview import Preview, next_year
from .preview import order as order_preview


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
    p.add_argument('--preview', action='store_true', help='개정 미리보기: 공포됐지만 아직 시행 전인 개정이 시행되면 새로 확인할 곳만 찾습니다')
    p.add_argument('--until', help='미리보기에서 어느 날까지 시행될 개정을 볼지 YYYYMMDD (기본: 기준일부터 1년)')
    p.add_argument('--prev', help='지난 점검 결과 폴더. 글이 그대로인 곳은 담당자가 적은 판단을 이어받습니다')
    p.add_argument('--judge', help='뜻이 달라진 곳을 물어볼 모델 명령. 내규 글이 그 모델로 전달됩니다')
    p.add_argument('--cache', default=str(pathlib.Path.home() / '.cache' / 'rulecheck'), help='받은 법령을 두는 곳')
    p.add_argument('--gap', type=float, default=0.5, help='법제처 호출 사이 쉬는 시간(초)')
    a = p.parse_args(argv)
    if not (a.folder or a.rule or a.seq):
        p.error('폴더나 --rule 이름을 넣어 주십시오.')
    today = dt.date.today().strftime('%Y%m%d')
    for d in (a.date, a.rule_date, a.until):
        if d and not re.fullmatch(r'(19|20)\d{6}', d):
            p.error('날짜는 YYYYMMDD 로 넣어 주십시오.')
    if a.date and a.date > today:
        p.error('기준일은 오늘까지만 됩니다.')
    if a.until and not a.preview:
        p.error('--until 은 --preview 와 함께 씁니다.')
    if a.preview and a.judge:
        p.error('개정 미리보기는 모델을 쓰지 않습니다. --judge 를 빼 주십시오.')
    if a.until and a.until <= (a.date or today):
        p.error('--until 은 기준일보다 뒤여야 합니다.')
    prev = None
    if a.prev:
        if a.preview:
            p.error('--prev 는 보통 점검에서만 됩니다.')
        try:
            prev = carry.load(a.prev)
        except carry.CarryError as e:
            p.error(str(e))
    law = Law(date=a.date, cache=a.cache, gap=max(a.gap, 0.2))
    say = lambda s: print(s, file=sys.stderr, flush=True)
    ck = Preview(law, a.until or next_year(law.date), log=say) if a.preview else Checker(law, log=say)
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
    if not jobs:  # nothing to read: say why instead of writing an empty result
        for n, why in bad:
            say(f'읽지 못한 파일·규정: {n} - {why}')
        say(f'점검할 내규가 없어 결과를 만들지 않았습니다: {a.folder} ' + (f'(파일 {len(bad)}개가 모두 읽을 수 없는 형식입니다)' if bad else '(폴더에 파일이 없습니다)'))
        say('내규 파일(' + ', '.join(x.lstrip('.') for x in sorted(EXT)) + ')을 이 폴더에 넣고 다시 실행해 주십시오.')
        return 1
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
        if not a.preview:
            carry.stamp(ck, r, x)
        rules.append(r)
        fs += x
        say(f'[{i}/{len(jobs)}] {n}: {"시행되면 확인할 곳" if a.preview else "확인할 곳"} {len(x)}' + ('' if r.date or a.preview else ' (개정일을 몰라 옮겨 간 항·호는 못 봄)'))
    if a.preview:
        return finish_preview(a, law, ck, rules, fs, bad, say)
    stats = dict(ck.stats)
    if a.judge:
        say('모델에 묻습니다. 내규 글이 이 명령으로 전달됩니다: ' + a.judge)
        x, st = judge(ck, rules, fs, Command(a.judge), log=say)
        for r in rules:
            if sum((q.name, q.seq) == (r.name, r.seq) for q in rules) == 1:
                carry.stamp(ck, r, [f for f in x if (f.rule, f.rule_seq) == (r.name, r.seq)])
        fs += x
        stats.update({'모델 ' + k.replace('_', ' '): v for k, v in st.items()})
    fs = report.order([f.dict() for f in fs])
    carry.identify(fs)
    gone = inherit(prev, fs, rules, bad, ck, bool(a.judge) and not stats.get('모델 판정 불가'), law.date, say) if prev else []
    out = report.fresh(a.out)
    if out != pathlib.Path(a.out).expanduser():
        say(f'앞 결과가 있어 새 폴더에 적습니다: {out} (앞 폴더와 적어 두신 글은 그대로 있습니다)')
    nod = [r.name for r in rules if not r.date]
    meta = dict(stats=stats, bad=bad, unresolved=list(ck.unresolved.values()), notes=[f'개정일을 알 수 없는 내규 {len(nod)}개는 옮겨 간 항·호를 찾지 못했습니다: ' + ', '.join(nod[:10])] if nod else [])
    meta['도구판'] = carry.tool_version()
    if prev:
        meta.update(지난_점검=dict(폴더=str(a.prev), 기준일=prev['date'], 도구판=prev['tool'], 센_것=carry.counts(fs, gone), 짝을_못_찾은_글=prev['lost']), 지난_점검에서_남은_것=gone)
        meta['notes'].append(f'지난 점검({prev["date"]})과 견준 결과: ' + ', '.join(f'{k} {n}' for k, n in carry.counts(fs, gone).items()) + '. 내규와 법령의 글이 모두 그대로인 곳만 지난 판단을 이어받았습니다.' + (f' 지난 표에 적힌 글 가운데 {len(prev["lost"])}개는 어느 곳의 것인지 알 수 없어 이어받지 못했습니다. 앞 폴더의 표에서 봐 주십시오.' if prev['lost'] else ''))
        report.write_gone(out / '지난번에_있던_곳.csv', gone)
    report.write_csv(out / '확인할곳.csv', fs, law.date)
    report.write_html(out / '확인할곳.html', fs, law.date, meta)
    report.write_json(out / '확인할곳.json', fs, law.date, meta)
    for n, why in bad:
        say(f'읽지 못한 파일·규정: {n} - {why}')
    unmatched(ck, rules, say)
    print(f'기준일 {law.date} · 내규 {len(rules)}개 · 확인할 곳 {len(fs)}개 · 읽지 못함 {len(bad)}개 → {out}')
    return 0 if rules else 1


def inherit(prev, fs, rules, bad, ck, judged, date, say):
    seen = {}
    for r in rules:
        seen.setdefault(r.name, set()).update(carry.rule_print(x) for x in r.arts.values())
    lost = {re.sub(r'\.(hwpx|docx|txt|md|pdf)$', '', n, flags=re.I): w for n, w in bad}
    gone = carry.compare(prev, fs, seen, {**{n: w for n, w in bad}, **lost}, {k[0]: v for k, v in ck.unread.items()}, judged, date)
    say('지난 점검과 견줌: ' + ', '.join(f'{k} {n}' for k, n in carry.counts(fs, gone).items()))
    if prev['lost']:
        say(f'지난 표의 글 {len(prev["lost"])}개는 어느 곳의 것인지 알 수 없어 이어받지 못했습니다')
    return gone


def unmatched(ck, rules, say):
    """Law names 법제처 does not know were not checked; say so on screen, not only in the report."""
    if not rules:
        say('읽은 내규가 하나도 없습니다. 위에 적힌 까닭을 봐 주십시오.')
    names = {}
    for u in ck.unresolved.values():
        names[u['name']] = names.get(u['name'], 0) + 1
    if names:
        say(f'이름을 맞춰 보지 못해 점검하지 않은 법령 {len(names)}개: ' + ', '.join(f'「{n}」' for n in list(names)[:10]) + (f' 밖에 {len(names) - 10}개' if len(names) > 10 else '') + '. 이름을 잘못 적었거나 법령이 아닌 것일 수 있습니다. 어느 내규에 적혔는지는 HTML 맨 아래에 있습니다.')


def finish_preview(a, law, ck, rules, fs, bad, say):
    fs = order_preview(fs, law.date)
    out = report.fresh(a.out)
    if out != pathlib.Path(a.out).expanduser():
        say(f'앞 결과가 있어 새 폴더에 적습니다: {out} (앞 폴더는 그대로 있습니다)')
    report_preview.write(out, fs, law.date, ck.until, dict(stats=dict(ck.stats), bad=bad, unread=[(*k, v) for k, v in ck.unread.items()], part=[(*k, v) for k, v in sorted(ck.part.items(), key=lambda x: x[0][4])]))
    for n, why in bad:
        say(f'읽지 못한 파일·규정: {n} - {why}')
    unmatched(ck, rules, say)
    n = [sum(f['tier'] == t for f in fs) for t in (1, 2, 3, 4)]
    print(f'기준일 {law.date} · {ck.until}까지 시행 예정 · 내규 {len(rules)}개 · 시행되면 확인할 곳 {sum(n[:3])}개(번호·이름 {n[0]}, 내규에 적힌 말 {n[1]}, 가리킨 글 {n[2]}) · 따로 둔 곳 {n[3]}개 · 읽지 못함 {len(bad)}개 → {out}')
    return 0 if rules else 1


if __name__ == '__main__':
    sys.exit(main())
