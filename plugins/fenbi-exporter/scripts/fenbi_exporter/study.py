"""Read immutable Fenbi snapshots. Unknown evidence stays unknown."""
import base64
import hashlib
import json
import mimetypes
import re
from collections import defaultdict
from pathlib import Path
from statistics import mean


def read(path):
    return Path(path).read_text(encoding='utf-8-sig')


def load(path):
    return json.loads(read(path)) if path else {}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def answer(value):
    s = re.sub(r'[,，、\s]', '', value or '')
    return ''.join(sorted(s)) if re.fullmatch('[A-H]+', s) else None


def local(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f'越界路径 {name}')
    return path


def blocks(root, items):
    out = []
    for b in items:
        if b['type'] != 'image':
            out.append(b.get('text', ''))
            continue
        name = b.get('asset')
        path = local(root, name) if name else None
        mime = mimetypes.guess_type(name)[0] if name else None
        if not path or not path.is_file() or not (mime or '').startswith('image/'):
            out.append(None)
            continue
        data = path.read_bytes()
        if b.get('sha256') and hashlib.sha256(data).hexdigest() != b['sha256']:
            out.append(None)
            continue
        out.append({'image': f'data:{mime};base64,' + base64.b64encode(data).decode()})
    return out


def split(q):
    items = q['blocks']
    end = q.get('prompt_count')
    # Legacy captures store the result strip immediately after the options.
    for i, b in enumerate(items):
        text = re.sub(r'\s', '', b.get('text', ''))
        if re.fullmatch(r'(?:[A-H,，、]*正确答案|正确答案[：:]?[A-H,，、]*|你的答案|解析)', text):
            end = min(i, end) if end is not None else i
            break
    if not end or end > len(items) or any(
            re.search(r'正确答案|你的答案|全站正确率|答题用时|易错项|^解析[：:]?', b.get('text', ''))
            for b in items[:end]):
        return [], items
    return items[:end], items[end:]


def normalize(root, r, q, snapshot, notes, slow):
    key = f"{r['id']}#{q['number']}"
    extra = notes.get(key, {})
    sections = {s['title']: s['text'].removeprefix(s['title']).strip()
                for s in q.get('sections', [])}
    body, solution = split(q)
    strip = '\n'.join(b.get('text', '') for b in solution).split('解析')[0]

    def stat(pattern):
        m = re.search(pattern, strip)
        return m[1] if m else None

    seconds = q.get('seconds')
    if seconds is None:
        time = re.search(r'(?m)^\s*(?:(\d+)\s*分(?:钟)?\s*)?(\d+)\s*秒\s*答题用时', strip)
        if time:
            seconds = int(time[1] or 0)*60 + int(time[2])
    site = q.get('site_rate')
    if site is None:
        rate = stat(r'(\d+(?:\.\d+)?)\s*%\s*全站正确率')
        site = float(rate) if rate else None
    correct = answer(q.get('correct_answer'))
    user = answer(q.get('user_answer'))
    state = q.get('correctness')
    ok = {'correct': True, 'wrong': False, 'unanswered': False}.get(state)
    if ok is None and user and correct:
        ok = user == correct
    tags = []
    if state == 'unanswered':
        tags.append('空题')
    elif ok is False:
        tags.append('错题')
    if q.get('uncertain_marked') is True:
        tags.append('黄标')
    if extra.get('confidence') in ('猜对', '犹豫', '不确定'):
        tags.append(extra['confidence'])
    if seconds is not None and seconds > slow:
        tags.append('慢题' if ok else '超时')
        if site is not None and site <= 40:
            tags.append('难题超时')
    if ok is False and site is not None and site >= 80:
        tags.append('简单失分')
    if ok is False and correct and answer(extra.get('initial_answer')) == correct and user:
        tags.append('改错')
    meta = r.get('list_metadata', {})
    options = {o['label']: o['text'].removeprefix(o['label']).strip() for o in q.get('options', [])}
    prompt = blocks(root, body)
    detail = blocks(root, solution)
    # Reject truncated legacy captures rather than displaying labels without option content.
    labels = [b.strip() for b in prompt if isinstance(b, str)]
    complete = all(label in labels or any(t.startswith(label + ' ') for t in labels)
                   for label in options)
    usable = bool(complete and prompt and correct and len(options) >= 2 and set(correct) <= options.keys()
                  and all(re.fullmatch('[A-H]', x) for x in options)
                  and None not in prompt + detail)
    return dict(id=key, qid=q.get('question_id'), record=r['id'], number=q['number'],
                date=r.get('date'), category=r.get('category') or '未知', snapshot=snapshot,
                title=meta.get('sheetName') or r.get('title'), score=meta.get('score'),
                full=meta.get('fullScore'), url=r.get('source_url'), source=sections.get('来源'),
                raw_topic=sections.get('考点'), topic=extra.get('topic') or sections.get('考点') or '待分类',
                module=extra.get('module') or q.get('module') or next((m for m in
                    ('政治理论','常识','资料分析','逻辑填空','数量关系')
                    if r.get('category') == '练习' and m in (meta.get('sheetName') or '')), ''), tags=tags, seconds=seconds, site=site,
                trap=q.get('easy_wrong') or stat(r'([A-H]+)\s*易错项'), ok=ok,
                user=user, correct=correct, prompt=prompt, solution=detail,
                options=options, usable=usable, multi=q.get('multiple', len(correct or '') > 1),
                analysis=extra.get('analysis'), marked=q.get('uncertain_marked'))


def history(root, notes, slow, warnings):
    result = []
    for key, entry in load(root / 'index.json')['records'].items():
        if not key.startswith('xingce:'):
            continue
        r = load(local(root, entry['latest']))
        warnings.extend(f'{key} {issue}' for issue in r.get('issues', []))
        for q in r['questions']:
            row = normalize(root, r, q, entry['latest'], notes, slow)
            if not row['usable']:
                warnings.append(row['id'] + ' 答题区、选项、答案或图片不完整，禁用答题')
            result.append(row)
    return sorted(result, key=lambda x: x['date'] or '')


def average(values):
    vals = [v for v in values if v is not None]
    return round(mean(vals), 1) if vals else None


def stats(rows):
    known = [r for r in rows if r['ok'] is not None]
    paired = [r for r in known if r['site'] is not None]
    return dict(n=len(rows), known=len(known), rate=average(100*r['ok'] for r in known),
                paired=len(paired), site=average(r['site'] for r in paired),
                gap=average(100*r['ok']-r['site'] for r in paired),
                right=average(r['seconds'] for r in known if r['ok']),
                wrong=average(r['seconds'] for r in known if not r['ok']))


def summarize(rows, history_rows, frequency):
    groups = defaultdict(list)
    for r in rows:
        groups[r['category'], r['topic']].append(r)
    result = []
    for (category, topic), group in groups.items():
        attempts = defaultdict(list)
        for r in history_rows:
            if (r['category'], r['topic']) == (category, topic) and r['date'] and group[-1]['date'] and r['date'] <= group[-1]['date']:
                attempts[r['record']].append(r)
        series = [dict(date=g[0]['date'], record=k, **stats(g)) for k, g in attempts.items()]
        trend = '不足两次'
        if len(series) >= 2 and topic != '待分类':
            a, b = [v['rate'] for v in series[-2:]]
            if None not in (a, b):
                trend = ('持续错误' if a < 100 and b < 100 else '新增错误' if b < 100
                         else '已改善' if a < 100 else '连续全对')
                if a < b < 100:
                    trend += ' · 有改善'
        result.append(dict(category=category, topic=topic, trend=trend, series=series,
                           frequency=frequency.get(topic), **stats(group)))
    return result


def past_identities(root):
    # A partial latest snapshot must not erase older evidence of exposure.
    for key, entry in load(root / 'index.json')['records'].items():
        if not key.startswith('xingce:'):
            continue
        for snapshot in set(entry.get('versions', [])) - {entry['latest']}:
            r = load(local(root, snapshot))
            for q in r['questions']:
                yield from identities(normalize(root, r, q, snapshot, {}, 90))


def identities(r):
    # Ignore option order and punctuation. Keep images in the identity.
    text = []
    for b in r['prompt']:
        if isinstance(b, dict):
            text.append(fingerprint(b))
        elif b and b.strip() not in r['options']:
            text.append(b)
        else:
            if b and b.strip() in r['options']:
                break
    stem = re.sub(r'[\W_]', '', ''.join(text)).lower()
    ids = {'stem:' + fingerprint(stem)} if stem else set()
    if r.get('qid'):
        ids.add('qid:' + str(r['qid']))
    if r.get('source'):
        ids.add('source:' + re.sub(r'\s', '', r['source']))
    return ids


def vocabulary(rows, library, notes, warnings):
    for r in rows:
        if '逻辑填空' not in r['module'] + r['topic']:
            continue
        for label, value in r['options'].items():
            words = notes.get(r['id'], {}).get('words', {}).get(label)
            if not words:
                words = re.split(r'[\s、，,；;/]+', value.strip())
            if not any(words):
                warnings.append(f"{r['id']} {label} 缺词，需人工核对")
            for word in filter(None, words):
                item = library.setdefault(word, {'definition': {}, 'contexts': {}})
                key = r['id'] + '/' + label
                context = item['contexts'].setdefault(key, {})
                context.update(prompt=r['prompt'], source=r['source'], date=r['date'],
                               options=r['options'], user=r['user'], correct=r['correct'],
                               snapshot=r['snapshot'])
    return library
