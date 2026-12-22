"""Split Korean legal text into articles, and an article into 항/호/목 units."""
import re

HEAD = re.compile(r'^\s*제\s*(\d+)\s*조(?:\s*의\s*(\d+))?(?=\s*(?:[(（\[【①]|삭\s*제|<|$)|\s+\S)')
CIRC = {c: i + 1 for i, c in enumerate('①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳㉑㉒㉓㉔㉕㉖㉗㉘㉙㉚')}
MOK = '가나다라마바사아자차카타파하거너더러머버서어저처커터퍼허'
TAG = re.compile(r'[<\[〈](?:개정|신설|전문개정|본조신설|제목개정|종전|삭제|타법개정|전부개정|일부개정|시행|제\s*\d+\s*[조항]|각\s*목)[^>\]〉]*[>\]〉]')


def art_key(a, b=None):
    return f'{int(a)}' + (f'의{int(b)}' if b and int(b) else '')


def strip_tags(t):
    return TAG.sub('', t)


def squash(t):
    """Comparison form: no revision tags, spaces, middle dots or quote marks."""
    return re.sub(r'[\s·ㆍ・･‧∙"“”\'‘’「」『』｢｣,.]', '', strip_tags(t))


def split_articles(text):
    """Plain text -> (articles, tail). tail = 부칙 and everything after it (별표·서식 included)."""
    lines = text.replace('\r', '').split('\n')
    cut = len(lines)
    for i, l in enumerate(lines):
        if re.match(r'^\s*부\s*칙\s*(?:[<(（\[].*|제\s*\d+\s*호.*)?$', l) and i > 2:
            cut = i
            break
    arts, cur = {}, None
    for l in lines[:cut]:
        m = HEAD.match(l)
        # A wrapped sentence may start with "제5조에 따라"; headings carry a title, 항 mark or 삭제.
        if m and re.match(r'^\s*제\s*\d+\s*조(?:\s*의\s*\d+)?\s*(?:[(（\[【①]|삭\s*제|$)', l):
            k = art_key(*m.groups())
            while k in arts:
                k += '#2'
            cur = k
            arts[k] = [l.strip()]
        elif re.match(r'^\s*제\s*\d+\s*(?:장|절|편|관)(?:의\s*\d+)?\s', l):
            cur = None
        elif re.match(r'^\s*[\[<【(]?\s*(?:별표|별지)\s*(?:제?\s*\d+)', l) and not re.search(r'(따른|따라|의한|같다|에|를|을)\s*\S*$', l):
            cur = None
        elif cur and l.strip():
            arts[cur].append(l.strip())
    out = {}
    for k, ls in arts.items():
        t = '\n'.join(ls)
        out[k] = dict(title=title_of(t), text=t)
    return out, '\n'.join(lines[cut:])


def title_of(t):
    m = re.match(r'\s*제\s*\d+\s*조(?:\s*의\s*\d+)?\s*[(（\[【]([^)）\]】]*)[)）\]】]', t)
    return m.group(1).strip() if m else ''


def is_deleted(t):
    return bool(re.match(r'\s*제\s*\d+\s*조(?:\s*의\s*\d+)?\s*(?:[(（][^)）]*[)）])?\s*(?:<[^>]*>)?\s*삭\s*제', t))


def body_of(t):
    t = re.sub(r'^\s*제\s*\d+\s*조(?:\s*의\s*\d+)?\s*(?:[(（\[【][^)）\]】]*[)）\]】])?', '', t)
    return t.strip()


def units(t):
    """{(항,호,목): text}; 항/호/목 are '' when that level is absent. ('','','') is the whole article."""
    out = {('', '', ''): t}
    h = o = ''
    order = []
    # Put every 항 mark that starts a sentence on its own line first.
    b = re.sub(r'(?<=[.>\])다])\s*(?=[①-⑳㉑-㉚]\s*\S)', '\n', body_of(t))
    last_ho = 0
    for l in b.split('\n'):
        l = l.strip()
        if not l:
            continue
        if l[0] in CIRC:
            h, o, last_ho = str(CIRC[l[0]]), '', 0
            key = (h, '', '')
            l = l[1:].strip()
            m = re.match(r'(?:의\s*)(\d+)\s', l)
        else:
            m = re.match(r'(\d{1,3})(?:의\s*(\d+))?\s*\.\s*(?!\d+\.)(\S.*)$', l) or re.match(r'(\d{1,3})(?:의\s*(\d+))?\s*\.\s*()$', l)
            g = re.match(r'([가-힣])\s*\.\s*(\S.*)$', l)
            if m and (int(m.group(1)) in (last_ho, last_ho + 1) or int(m.group(1)) > last_ho and last_ho):
                o = art_key(m.group(1), m.group(2))
                last_ho = int(m.group(1))
                key = (h, o, '')
                l = m.group(3)
            elif g and g.group(1) in MOK and o:
                key = (h, o, g.group(1))
                l = g.group(2)
            else:
                key = order[-1] if order else None
                if key is None:
                    out[('', '', '')] = t
                    continue
                for k in chain_keys(key):
                    out[k] = out[k] + '\n' + l
                continue
        if key in out:
            continue
        order.append(key)
        out[key] = l
        for k in chain_keys(key)[1:]:
            if k in out:
                out[k] += '\n' + l
    return out


def chain_keys(k):
    """A unit and its parents below article level."""
    h, o, m = k
    r = [k]
    if m:
        r.append((h, o, ''))
    if o and h:
        r.append((h, '', ''))
    return r


def unit_label(art, k=('', '', '')):
    a = art.split('#')[0]
    if a == '0':
        return '본문'
    s = '제' + (a.replace('의', '조의', 1) if '의' in a else a + '조')
    h, o, m = k
    if h:
        s += f'제{h}항'
    if o:
        s += '제' + (o.replace('의', '호의', 1) if '의' in o else o + '호')
    if m:
        s += m + '목'
    return s


def grams(t):
    s = squash(t)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def sim(a, b):
    """Dice similarity over character bigrams."""
    x, y = grams(a), grams(b)
    return 2 * len(x & y) / (len(x) + len(y)) if x and y else 0.0
