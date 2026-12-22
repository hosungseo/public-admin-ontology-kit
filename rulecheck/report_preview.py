"""CSV, single-file HTML and JSON for 개정 미리보기."""
import csv
import html
import json
from collections import Counter

from .check import ymd
from .preview import SURE, next_month_end
from .report import UNOFFICIAL, safe
from .units import unit_label

TITLE = '개정 미리보기: 시행되면 확인할 곳'
NOTE = '이미 공포됐지만 아직 시행 전인 법령 개정 때문에, 시행일이 되면 담당 부서가 새로 확인할 곳입니다. 지금 내규가 잘못되었다는 뜻이 아닙니다.'
ASIDE = '가리킨 글에서 기관·법령 이름이나 조 번호만 바뀌는 곳'
ASIDE_HINT = '재 보니 볼 까닭이 있는 곳은 기관 이름이 바뀌는 곳으로 위에서 이미 알린 조문뿐이어서, 위 숫자에 넣지 않았습니다. 앞뒤 글은 시행전확인_이름만바뀜.csv에 있습니다.'
LIMIT = ['입법예고 중이거나 국회에 있는 개정안은 다루지 않습니다. 오늘 뒤에 공포될 개정도 나오지 않습니다. 가끔 다시 돌려 주십시오.',
         '오늘 이미 확인할 곳은 여기서 뺐습니다. 그것은 보통 점검표에서 보십시오.',
         '한 법이 여러 날로 나뉘어 시행되거나 부칙에 경과조치·적용례가 있으면, 시행일 뒤에도 옛 조문을 따르는 경우가 있습니다. 부칙은 원문에서 확인해 주십시오.',
         '별표와 별지 서식, 훈령·예규·고시·조례 인용은 보지 못합니다. 목록에 없다고 해서 바뀌는 것이 없다는 뜻은 아닙니다.']
HEAD = {0: '곧 시행되는 곳', 1: '조문 번호나 이름이 달라지는 곳', 2: '글이 바뀌고, 빠지는 말이 내규에도 적혀 있거나 크게 달라지는 곳', 3: '가리킨 조문의 글이 바뀌는 곳'}
HINT = {0: '기준일이 든 달과 그다음 달에 시행되는 곳입니다. 먼저 봐 주십시오.',
        1: '가리킨 조문이 삭제되거나 옮겨 가고, 법령·기관 이름이 바뀌는 곳입니다.',
        2: '내규가 옮겨 적은 말이나 기대는 내용이 달라질 수 있습니다.',
        3: '조문 번호는 그대로이고 글이 바뀌는 곳입니다. 재 보니 절반쯤은 내규가 기대는 부분과 상관없는 변경이었습니다. 앞뒤 글을 견줘 보고 넘겨도 됩니다.'}
COLS = ['번호', '시행일', '기관', '내규', '내규 조문', '바뀌는 법령', '법령 조문', '달라지는 것', '구분', '확인할 까닭', '내규에 적힌 글', '지금 글', '바뀔 글', '개정한 법', '부칙(시행일·적용례·경과조치)', '공포일', '기준일', '법제처 주소', '확인 결과(담당자)', '메모']


def arts(f):
    return ', '.join(unit_label(k) for k in f.get('arts') or [f['art']])


def write(out, fs, date, until, meta):
    main, aside = [f for f in fs if f['tier'] < 4], [f for f in fs if f['tier'] == 4]
    table(out / '시행전확인.csv', main, date)
    if aside:
        table(out / '시행전확인_이름만바뀜.csv', aside, date)
    with open(out / '시행전확인.json', 'w', encoding='utf-8') as h:
        json.dump(dict(기준일=date, 언제까지=until, 안내=[NOTE, UNOFFICIAL, *LIMIT], findings=main, 따로_둔_곳=aside, **meta), h, ensure_ascii=False, indent=1)
    (out / '시행전확인.html').write_text(page(main, aside, date, until, meta), encoding='utf-8')


def table(path, fs, date):
    with open(path, 'w', encoding='utf-8-sig', newline='') as h:
        w = csv.writer(h)
        w.writerow(COLS)
        for i, f in enumerate(fs, 1):
            w.writerow([safe(x) for x in [i, ymd(f['law_date']), f['org'], f['rule'], arts(f), f['law'], f['law_at'], f['kind'], SURE[f['tier']], f['why'], f['rule_quote'], f['before'], f['after'],
                                          f.get('by', ''), '\n'.join(f.get('supp') or []), ymd(f['pub']), ymd(date), f['url'], '', '']])


def page(fs, aside, date, until, meta):
    e = lambda x: html.escape(str(x))
    body, i, soon = '', 0, next_month_end(date)
    for t in (0, 1, 2, 3):
        g = [f for f in fs if (0 if f['law_date'] <= soon else f['tier']) == t]
        rows = ''
        for f in g:
            i += 1
            link = f'<a href="{e(f["url"])}" target="_blank" rel="noopener">법제처 원문</a>' if f['url'].startswith('https://www.law.go.kr/') else ''
            sup = ''.join(f'<p class="sup">부칙: {e(x)}</p>' for x in f.get('supp') or [])
            rows += f'''<tr data-r="{e(f['rule'])}" data-d="{e(f['law_date'])}"><td class="d"><b>{e(ymd(f['law_date']))}</b><small>{i}번</small></td><td><b>{e(f['rule'])}</b><br>{e(arts(f))}<blockquote>{e(f['rule_quote'])}</blockquote></td>
<td><b>{e(f['law'])}</b><br>{e(f['law_at'])}<br>{link}</td><td class="t">{e(f['before'])}</td><td class="t">{e(f['after'])}</td><td><span class="k">{e(f['kind'])}</span><p>{e(f['why'])}</p>{sup}</td></tr>'''
        body += f'<h2>{e(HEAD[t])} <span>{len(g)}곳</span></h2><p class="hint">{e(HINT[t])}</p>' + (f'<div class="w"><table><thead><tr><th>시행일</th><th>내규와 조문</th><th>바뀌는 법령 조문</th><th>지금 글</th><th>바뀔 글</th><th>무엇이 달라지나</th></tr></thead><tbody>{rows}</tbody></table></div>' if g else '<p>없습니다.</p>')
    bad = ''.join(f'<li>{e(a)}: {e(b)}</li>' for a, b in meta.get('bad') or [])
    un = ''.join(f'<li>{e(a)}: {e(b)} - {e(c)}</li>' for a, b, c in meta.get('unread') or [])
    pt = ''.join(f'<li>{e(ymd(d))} {e(a)} {e(unit_label(b))} → {e(c)} {e(at)}: {e(w)}</li>' for a, b, c, at, d, w in meta.get('part') or [])
    sd = ''.join(f'<li>{e(ymd(f["law_date"]))} {e(f["rule"])} {e(arts(f))} → {e(f["law"])} {e(f["law_at"])}</li>' for f in aside)
    tail = (f'<h2>{e(ASIDE)} <span>{len(aside)}곳</span></h2><p>{e(ASIDE_HINT)}</p><ul>{sd}</ul>' if sd else '') + (f'<h2>앞뒤 글을 나눠 보여 드리지 못하는 곳</h2><p>법제처 글에 바뀔 내용이 미리 들어 있고 시행일 안내만 따로 있는 조문입니다. 위 숫자에 넣지 않았습니다.</p><ul>{pt}</ul>' if pt else '') + (f'<h2>읽지 못한 내규</h2><ul>{bad}</ul>' if bad else '') + (f'<h2>확인하지 못한 법령</h2><ul>{un}</ul>' if un else '')
    c = Counter(SURE[f['tier']] for f in fs)
    head = ''.join(f'<li><b>{c[k]}</b>{e(k)}</li>' for t, k in SURE.items() if t < 4)
    opt = ''.join(f'<option>{e(x)}</option>' for x in sorted({f['rule'] for f in fs}))
    scope = ' · '.join(f'{e(k)} {v:,}' for k, v in (meta.get('stats') or {}).items())
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(TITLE)}</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#fff;color:#1b1f24;font:16px/1.6 "Apple SD Gothic Neo","Malgun Gothic",sans-serif;word-break:keep-all;overflow-wrap:anywhere}}
main{{max-width:1480px;margin:0 auto;padding:28px 20px 80px}}h1{{font-size:28px;margin:0 0 4px}}h2{{font-size:21px;margin:40px 0 4px}}h2 span{{font-size:17px;font-weight:400;color:#5a6470}}.hint,.scope{{color:#5a6470;margin:0 0 10px;font-size:15px}}
.note{{border:1px solid #d8dde3;background:#f5f7f9;padding:12px 16px;margin:14px 0 18px}}.note p{{margin:4px 0}}.sum{{display:flex;flex-wrap:wrap;gap:8px 22px;list-style:none;padding:0;margin:0 0 8px}}.sum b{{font-size:22px;margin-right:6px}}
.w{{overflow-x:auto}}table{{border-collapse:collapse;width:100%;min-width:1100px;font-size:14.5px;table-layout:fixed}}th{{text-align:left;border-bottom:2px solid #1b1f24;padding:8px}}td{{vertical-align:top;border-bottom:1px solid #d8dde3;padding:10px 8px}}
th:nth-child(1){{width:108px}}th:nth-child(2){{width:23%}}th:nth-child(3){{width:14%}}.d small{{display:block;color:#5a6470}}.t{{white-space:pre-line}}blockquote{{margin:6px 0 0;padding:6px 9px;background:#f5f7f9;white-space:pre-line}}td p{{margin:4px 0}}.k{{border:1px solid #0b5a46;color:#0b5a46;border-radius:3px;padding:1px 8px;font-size:13px}}.sup{{color:#7a4b00}}a{{color:#0a4fa3}}
.bar{{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}}select,input{{font:inherit;font-size:15px;padding:6px 8px;border:1px solid #9aa4af;border-radius:4px;background:#fff;color:inherit;max-width:100%}}#n{{align-self:center;color:#5a6470}}@media print{{.bar{{display:none}}tr{{break-inside:avoid}}}}
</style></head><body><main><h1>{e(TITLE)}</h1><p><b>기준일 {e(ymd(date))}</b> · {e(ymd(until))}까지 시행될 개정을 보았습니다.</p>
<div class="note">{''.join(f'<p>{e(x)}</p>' for x in [NOTE, UNOFFICIAL, *LIMIT])}</div><ul class="sum"><li><b>{len(fs)}</b>시행되면 확인할 곳</li>{head}</ul><p class="scope">{scope}</p>
<div class="bar"><select id="r" aria-label="내규"><option value="">모든 내규</option>{opt}</select><input id="q" type="search" placeholder="낱말 찾기" aria-label="낱말 찾기"><span id="n"></span></div>{body}{tail}</main>
<script>const A=[...document.querySelectorAll('tbody tr')],$=i=>document.getElementById(i);function f(){{let n=0;const q=$('q').value.trim();for(const a of A){{const v=(!$('r').value||a.dataset.r===$('r').value)&&(!q||a.textContent.includes(q));a.hidden=!v;n+=v}}$('n').textContent=n+'곳 표시'}}for(const i of['r','q'])$(i).addEventListener('input',f);f()</script></body></html>'''
