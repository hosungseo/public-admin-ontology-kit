"""CSV and single-file HTML output."""
import csv
import html
import json
import pathlib
from collections import Counter

from .check import ymd
from .units import unit_label

NOTE = '담당 부서가 확인할 곳을 찾은 목록입니다. 내규가 잘못되었다는 뜻이 아닙니다.'
UNOFFICIAL = '개인이 만든 실험 도구의 결과이며 공식 자료가 아닙니다. 고치기 전에 법제처 국가법령정보센터 원문을 확인해 주십시오.'
LIMIT = '별표와 별지 서식은 보지 못합니다. 조번호를 적지 않은 문장, 훈령·예규·고시·조례 인용, 「」 없이 쓴 옛 법령 이름도 찾지 못합니다. 목록에 없다고 해서 맞다는 뜻은 아닙니다.'
COLS = ['번호', '기관', '내규', '내규 조문', '구분', '종류', '확실한 정도', '법령', '법령 조문', '확인할 까닭', '지금 위치·이름', '내규 원문', '법령 원문', '법령 시행일', '기준일', '법제처 주소', '확인 결과(담당자)', '메모', '식별값']
PREV = ['지난 점검과 견줌', '지난 판단(참고)', '견준 까닭']


def fresh(out):
    """A folder that holds no earlier result: `out` itself, or `out`-2, `out`-3 ... The owner's notes in an earlier one stay as they are."""
    out = pathlib.Path(out).expanduser()
    p, n = out, 1
    while p.exists() and (not p.is_dir() or any(x.suffix.lower() in ('.csv', '.html', '.json') and not x.name.startswith('.') for x in p.iterdir())):
        n += 1
        p = out.with_name(f'{out.name}-{n}')
    p.mkdir(parents=True, exist_ok=True)
    return p


def rows(fs, date):
    for i, f in enumerate(fs, 1):
        yield [i, f['org'], f['rule'], unit_label(f['art']), '번호·이름' if f['group'] == '규칙' else '뜻', f['sure'], f['kind'], f['law'], f['law_at'], f['why'], f['now'], f['rule_quote'], f['law_quote'], ymd(f['law_date']), ymd(date), f['url']]


def safe(v):
    """Keep spreadsheet programs from running a cell as a formula."""
    s = str(v)
    return "'" + s if s and s[0] in '=+-@\t' else s


def write_csv(p, fs, date):
    with open(p, 'x', encoding='utf-8-sig', newline='') as h:
        w = csv.writer(h)
        more = any('carry' in f for f in fs)
        w.writerow(COLS + PREV if more else COLS)
        for f, r in zip(fs, rows(fs, date)):
            r[5], r[6] = r[6], r[5]
            c = f.get('carry') or {}
            w.writerow([safe(x) for x in r + [c.get('done', ''), c.get('memo', ''), f.get('id', '')] + ([c['state'], c['last'], c['why']] if more else [])])


def write_gone(p, gone):
    """Earlier findings that did not come back, with what the owner had written."""
    with open(p, 'x', encoding='utf-8-sig', newline='') as h:
        w = csv.writer(h)
        w.writerow(['지난 점검과 견줌', '까닭', '내규', '내규 조문', '종류', '법령', '법령 조문', '내규 원문', '확인 결과(담당자)', '메모', '식별값'])
        for o in gone:
            w.writerow([safe(x) for x in (o['state'], o['gone_why'], o['rule'], unit_label(o['art']), o['kind'], o['law'], o['law_at'], o['rule_quote'], o['done'], o['memo'], o['id'])])


def order(fs):
    s = {'높음': 0, '보통': 1}
    return sorted(fs, key=lambda f: (f['group'] != '규칙', s.get(f['sure'], 2), f['org'], f['rule'], int(f['art'].split('의')[0].split('#')[0] or 0)))


def carried(f):
    c = f.get('carry')
    if not c:
        return ''
    t = ' · '.join(x for x in (c['state'], c['why'], '이어받은 판단: ' + ' | '.join(x for x in (c['done'], c['memo']) if x) if c['done'] or c['memo'] else '', '지난 판단(참고만): ' + c['last'] if c['last'] else '') if x)
    return f'<p class="prev">{html.escape(t)}</p>'


def write_html(p, fs, date, meta, title='내규 정비 점검표'):
    e = html.escape
    c = Counter(f['kind'] for f in fs)
    head = ''.join(f'<li><b>{n}</b>{e(k)}</li>' for k, n in c.most_common())
    body = []
    for i, f in enumerate(fs, 1):
        cls = {'높음': 'hi', '보통': 'mid'}.get(f['sure'], 'ask')
        link = f'<a href="{e(f["url"])}" target="_blank" rel="noopener">법제처 원문</a>' if f['url'].startswith('https://www.law.go.kr/') else ''
        body.append(f'''<article data-k="{e(f['kind'])}" data-s="{e(f['sure'])}" data-r="{e(f['rule'])}">
<header><span class="no">{i}</span><h3>{e(f['rule'])} {e(unit_label(f['art']))}</h3><span class="tag {cls}">{e(f['sure'])}</span><span class="kind">{e(f['kind'])}</span></header>
<p class="why">{e(f['why'])}</p>{carried(f)}
<div class="two"><section><h4>내규 원문</h4><blockquote>{e(f['rule_quote'])}</blockquote></section>
<section><h4>{e(f['law'])} {e(f['law_at'])} <small>{e(ymd(f['law_date']))} 시행 {link}</small></h4><blockquote>{e(f['law_quote'])}</blockquote></section></div></article>''')
    un = meta.get('unresolved') or []
    bad = meta.get('bad') or []
    extra = ''
    gone = meta.get('지난_점검에서_남은_것') or []
    if gone:
        extra += f'<h2>지난번에 있었으나 이번 목록에 없는 곳 {len(gone)}개</h2><p>「이번에 못 읽음」은 고쳐졌다는 뜻이 아닙니다. 적어 두신 판단은 다음 점검까지 이어집니다.</p><table><tr><th>견준 결과</th><th>내규</th><th>종류</th><th>까닭</th><th>지난 판단</th></tr>' + ''.join(
            f'<tr><td>{e(o["state"])}</td><td>{e(o["rule"])} {e(unit_label(o["art"]))}</td><td>{e(o["kind"])}</td><td>{e(o["gone_why"])}</td><td>{e(" | ".join(x for x in (o["done"], o["memo"]) if x))}</td></tr>' for o in gone) + '</table>'
    if bad:
        extra += '<h2>읽지 못한 내규</h2><ul>' + ''.join(f'<li>{e(a)}: {e(b)}</li>' for a, b in bad) + '</ul>'
    if un:
        extra += f'<h2>맞춰 보지 못한 인용 {len(un)}개</h2><table><tr><th>내규</th><th>조문</th><th>적힌 이름</th><th>까닭</th></tr>' + ''.join(
            f'<tr><td>{e(u["rule"])}</td><td>{e(unit_label(u["art"]))}</td><td>{e(u["name"])} {e(u["at"])}</td><td>{e(u["why"])}</td></tr>' for u in un) + '</table>'
    st = meta.get('stats') or {}
    scope = ' · '.join(f'{e(str(k))} {v:,}' if isinstance(v, int) else f'{e(str(k))} {e(str(v))}' for k, v in st.items())
    opts = lambda key: ''.join(f'<option>{e(x)}</option>' for x in sorted({f[key] for f in fs}))
    doc = f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)}</title><style>
:root{{--ink:#1b1f24;--sub:#5a6470;--line:#d8dde3;--bg:#fff;--soft:#f5f7f9}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:16px/1.65 "Apple SD Gothic Neo","Malgun Gothic",sans-serif;word-break:keep-all;overflow-wrap:anywhere}}
main{{max-width:1120px;margin:0 auto;padding:28px 20px 80px}}h1{{font-size:28px;margin:0 0 4px}}h2{{font-size:20px;margin:40px 0 10px}}h3{{font-size:17px;margin:0}}h4{{font-size:14px;margin:0 0 4px;color:var(--sub)}}small{{font-weight:400}}
.base{{font-size:17px;margin:0 0 14px}}.note{{border:1px solid var(--line);background:var(--soft);padding:12px 16px;margin:0 0 18px}}.note p{{margin:4px 0}}
.sum{{display:flex;flex-wrap:wrap;gap:8px 22px;list-style:none;padding:0;margin:0 0 8px}}.sum b{{font-size:22px;margin-right:6px}}.scope{{color:var(--sub);font-size:14px}}
.bar{{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);padding:10px 0;display:flex;flex-wrap:wrap;gap:8px;z-index:1}}select,input{{font:inherit;font-size:15px;padding:6px 8px;border:1px solid #9aa4af;border-radius:4px;background:#fff;color:inherit;max-width:100%}}#n{{align-self:center;color:var(--sub);font-size:14px}}
article{{border-bottom:1px solid var(--line);padding:18px 0}}article header{{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:baseline}}.no{{color:var(--sub);min-width:26px}}.kind{{color:var(--sub);font-size:14px}}
.tag{{font-size:13px;padding:1px 8px;border-radius:3px;border:1px solid}}.hi{{color:#0b5a46}}.mid{{color:#7a4b00}}.ask{{color:#3d3f8f}}.why{{margin:6px 0 10px}}.prev{{margin:0 0 10px;padding:4px 10px;border-left:3px solid #9aa4af;color:#3a424c}}
.two{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}blockquote{{margin:0;padding:10px 12px;background:var(--soft);white-space:pre-line;font-size:15px}}table{{border-collapse:collapse;width:100%;font-size:14px}}td,th{{border-bottom:1px solid var(--line);text-align:left;padding:6px 8px;vertical-align:top}}a{{color:#0a4fa3}}
@media(max-width:700px){{.two{{grid-template-columns:1fr}}h1{{font-size:24px}}select,input{{width:100%}}.bar{{position:static}}}}@media print{{.bar{{display:none}}article{{break-inside:avoid}}}}
</style></head><body><main><h1>{e(title)}</h1><p class="base"><b>기준일 {e(ymd(date))}</b> 현재 시행 중인 법령과 맞춰 보았습니다.</p>
<div class="note"><p>{e(NOTE)}</p><p>{e(UNOFFICIAL)}</p><p>{e(LIMIT)}</p>{''.join(f'<p>{e(x)}</p>' for x in meta.get('notes', []))}</div>
<ul class="sum"><li><b>{len(fs)}</b>확인할 곳</li>{head}</ul><p class="scope">{scope}</p>
<div class="bar"><select id="r" aria-label="내규"><option value="">모든 내규</option>{opts('rule')}</select><select id="k" aria-label="종류"><option value="">모든 종류</option>{opts('kind')}</select><select id="s" aria-label="확실한 정도"><option value="">확실한 정도 모두</option>{opts('sure')}</select><input id="q" type="search" placeholder="낱말 찾기" aria-label="낱말 찾기"><span id="n"></span></div>
{''.join(body) or '<p>확인할 곳을 찾지 못했습니다. 위의 한계를 함께 봐 주십시오.</p>'}{extra}</main>
<script>const A=[...document.querySelectorAll('article')],$=i=>document.getElementById(i);function f(){{let n=0;const q=$('q').value.trim();for(const a of A){{const v=(!$('r').value||a.dataset.r===$('r').value)&&(!$('k').value||a.dataset.k===$('k').value)&&(!$('s').value||a.dataset.s===$('s').value)&&(!q||a.textContent.includes(q));a.hidden=!v;n+=v}}$('n').textContent=n+'곳 표시'}}for(const i of['r','k','s','q'])$(i).addEventListener('input',f);f()</script></body></html>'''
    with open(p, 'x', encoding='utf-8') as h:
        h.write(doc)


def write_json(p, fs, date, meta):
    with open(p, 'x', encoding='utf-8') as h:
        json.dump(dict(기준일=date, 안내=[NOTE, UNOFFICIAL, LIMIT], findings=fs, **meta), h, ensure_ascii=False, indent=1)
