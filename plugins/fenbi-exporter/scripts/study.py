"""Offline entry point shared by the four Fenbi skills."""
import argparse
import json
import random
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

from fenbi_exporter.core import atomic_write, write_json
from fenbi_exporter.study import (answer, fingerprint, history, identities, load, past_identities,
                                  read, stats, summarize, vocabulary)

TEMPLATES = Path(__file__).resolve().parents[1] / 'templates'
TITLES = dict(analyze='分析报告', review='复盘答题卡', retest='复测答题卡', vocabulary='词语辨析卡')


def select_bank(bank, targets, seen, args):
    if not args.history_checked:
        raise ValueError('陌生题需先核对完整历史与既往出题记录，再指定 --history-checked')
    if not isinstance(bank, list):
        raise ValueError('请用 --bank 提供已核验的真题 JSON 数组')
    pool = defaultdict(list)
    allocated = set()
    for q in bank:
        if (q.get('real') is not True or q.get('protected') is not False or
                not q.get('source') or not q.get('module') or not q.get('topic') or
                not q.get('prompt') or None in q['prompt'] or not q.get('solution') or
                not q.get('options') or len(q['options']) < 2 or not answer(q.get('correct')) or
                not set(answer(q['correct'])) <= q['options'].keys()):
            continue
        labels = {b.strip() for b in q['prompt'] if isinstance(b, str)}
        if any(not re.fullmatch('[A-H]', k) or k not in labels for k in q['options']):
            continue
        if any(t in q['module'] + q['topic'] for t in ('政治理论','常识','资料分析')) and not args.deep:
            continue
        if q['topic'] == '待分类' or any(t in q['source'] for t in ('模拟', '自拟')):
            continue
        if '广东' in q['source'] and '选调' in q['source']:
            continue
        if ('数量关系' in q['module'] or any('数量关系' in r['module'] and r['topic'] == q['topic'] for r in targets)) and q.get('exam') != '国考':
            continue
        matching = [r for r in targets if r['topic'] == q['topic'] and
                    (not r.get('cause') or r['cause'] in q.get('causes', []))]
        if not matching and (targets or not args.topic or args.topic != q['topic'] or args.cause):
            continue
        keys = identities(q)
        if not keys or seen.intersection(keys):
            continue
        seen.update(keys)
        # Do not count one old attempt multiple times in paired comparisons.
        original = next((r for r in matching if r['id'] not in allocated), {})
        if original:
            allocated.add(original['id'])
        pool[q['topic']].append(dict(q, id='bank#'+fingerprint(sorted(keys))[:20],
            usable=True, correct=answer(q['correct']), multi=q.get('multi', len(answer(q['correct'])) > 1),
            baseline=original.get('id'), ok=original.get('ok'), seconds=original.get('seconds'),
            cause=matching[0].get('cause') if matching and not original else original.get('cause'), user=None, tags=[]))
    if args.mode == 'similar' and len(pool) > 1:
        raise ValueError('同类复测请用 --topic 指定一个最小题型')
    chosen = []
    while any(pool.values()) and len(chosen) < args.count:
        for group in pool.values():
            if group and len(chosen) < args.count:
                chosen.append(group.pop(0))
    if args.mode == 'mixed' and len({q['topic'] for q in chosen}) < 2:
        raise ValueError('混合复测至少需要两个合规题型')
    if args.mode == 'mixed':
        random.SystemRandom().shuffle(chosen)
    return chosen


def prior_results(paths):
    reviews, attempts, failures, seen, mistakes = {}, [], {}, set(), {}
    has_review = False
    for path in paths:
        data = load(path)
        has_review |= data['kind'] == 'review'
        for q in data.get('questions', []):
            k = q['id']
            item = data['items'].get(k, {})
            if data['kind'] == 'review' and item.get('confirmed'):
                reviews[k] = dict(item, question=q)
                failures.pop(k, None)
            if data['kind'] == 'vocabulary' and item.get('mistake'):
                mistakes.setdefault(k, []).append(item['mistake'])
            if data['kind'] != 'retest':
                continue
            seen.update(identities(q))
            if not data.get('submitted'):
                continue
            ok = answer(item.get('choice')) == q['correct']
            attempts.append(dict(id=k, mode=data['mode'], topic=q['topic'], ok=ok,
                                 seconds=item.get('elapsed'), before=q.get('ok'),
                                 oldSeconds=q.get('seconds'), cause=q.get('cause'),
                                 after=item.get('after'), star=item.get('star')))
            if not ok or item.get('star'):
                failures[k] = dict(q, user=item.get('choice'), seconds=item.get('elapsed'),
                                   ok=ok, tags=['黄标' if ok else '错题'], retry=True)
            else:
                failures.pop(k, None)
    return reviews, attempts, failures, seen, mistakes, has_review


def build(args):
    root = args.root
    out = args.output or root / 'study' / args.kind
    warnings = []
    notes = load(args.notes)
    all_rows = history(root, notes, args.slow, warnings)
    reviews, attempts, failures, seen, mistakes, has_review = prior_results(args.results)
    rows = [r for r in all_rows
            if (not args.record or r['record'] in args.record)
            and (not args.start or (r['date'] or '')[:10] >= args.start)
            and (not args.end or r['date'] and r['date'][:10] <= args.end)
            and (not args.category or r['category'] == args.category)
            and (not args.topic or args.topic in (r['topic'], r['module']))]
    if args.latest:
        rows = [r for r in rows if r['date']]
        ids = list(dict.fromkeys(r['record'] for r in rows))[-args.latest:]
        rows = [r for r in rows if r['record'] in ids]
    if args.queue:
        queue = set(load(args.queue))
        rows = [r for r in rows if r['id'] in queue]
    if args.kind == 'review' and args.retry:
        rows = [q for q in failures.values() if not args.topic or q['topic'] == args.topic]
    if args.kind in ('review', 'retest'):
        existing = {r['id'] for r in rows}
        for k, item in reviews.items():
            if k.startswith('bank#') and k not in existing and args.kind == 'retest':
                q = item.get('question')
                if q and not (args.start or args.end or args.record or args.category or args.latest or args.queue) and (not args.topic or args.topic == q['topic']):
                    rows.append(q)
        rows = [r for r in rows if r['usable'] and (args.include_all or r['tags'] or r['id'] in reviews)
                and (args.deep or not any(t in r['module'] + r['topic']
                     for t in ('政治理论', '常识', '资料分析')))]
    data = dict(kind=args.kind, mode=args.mode, warnings=warnings, slow=args.slow)
    if args.kind == 'review':
        for r in rows:
            r['analysis'] = notes.get(r['id'], {}).get('analysis', r.get('analysis'))
    if args.kind == 'analyze':
        data['groups'] = summarize(rows, all_rows, load(args.frequency))
        data['attempts'] = attempts
        records = defaultdict(list)
        for r in rows:
            records[r['record']].append(r)
        data['papers'] = [dict(id=k, title=g[0]['title'], category=g[0]['category'],
                               date=g[0]['date'], score=g[0]['score'], full=g[0]['full'], **stats(g))
                          for k, g in records.items()]
        write_json(out/'review.json', [r['id'] for r in rows if r['tags'] and r['usable']])
        rows = [{k:v for k,v in r.items() if k not in ('prompt','solution','options')} for r in rows]
    elif args.kind == 'retest':
        for r in rows:
            reviewed = reviews.get(r['id'], {})
            r['cause'] = reviewed.get('cause')
            if reviewed.get('question', {}).get('retry'):
                r.update({k:reviewed['question'].get(k) for k in ('user','seconds','ok')})
        if has_review and not args.include_all:
            rows = [r for r in rows if r['id'] in reviews]
            if not rows:
                raise ValueError('所选范围没有本人已确认的复盘记录')
        if args.cause:
            rows = [r for r in rows if r['cause'] == args.cause]
        if args.mode == 'original':
            if args.count:
                rows = rows[:args.count]
        else:
            args.count = args.count or 10
            seen.update(past_identities(root))
            for r in all_rows:
                seen.update(identities(r))
            ledger = root/'study'/'issued.json'
            issued = set(load(ledger)) if ledger.exists() else set()
            rows = select_bank(load(args.bank), rows, seen | issued, args)
            if len(rows) < args.count:
                warnings.append(f'合规陌生题仅 {len(rows)} 道，目标 {args.count}')
            for r in rows:
                issued.update(identities(r))
            if rows:
                write_json(ledger, sorted(issued))
    elif args.kind == 'vocabulary':
        previous = args.library or out/'library.json'
        library = vocabulary(rows, load(previous) if args.library or previous.exists() else {}, notes, warnings)
        for word, values in mistakes.items():
            if word in library:
                old = library[word].get('mistakes', [])
                library[word]['mistakes'] = list(dict.fromkeys(old + values))
        if library:
            write_json(out/'library.json', library)
        rows = [dict(id=k, **v) for k,v in library.items()]
    if not rows:
        raise ValueError('范围内没有可用条目，请检查筛选、快照、分类与题源。' + ' '.join(warnings[:3]))
    data['questions'] = rows
    data['deck'] = fingerprint(dict(kind=args.kind, mode=args.mode, session=args.session, retry=args.retry,
        questions=[(r['id'], r.get('prompt'), r.get('correct'), r.get('cause'), r.get('user'), r.get('seconds')) for r in rows]))
    title = TITLES[args.kind]
    html = read(TEMPLATES/(title+'.html')).replace('/*STYLE*/', read(TEMPLATES/'study.css'))
    html = html.replace('/*SCRIPT*/', read(TEMPLATES/'study.js'))
    payload = json.dumps(data, ensure_ascii=False).replace('<', r'\u003c')
    write_json(out/'data.json', data)
    atomic_write(out/(title+'.html'), html.replace('/*DATA*/', payload).encode())
    print(out, len(rows), '条，缺口', len(warnings))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('kind', choices=TITLES)
    p.add_argument('--root', type=Path, default=Path.home()/'Documents/FenbiExports')
    for key in ('output','bank','notes','library','frequency','queue'):
        p.add_argument('--'+key, type=Path)
    p.add_argument('--results', action='append', default=[], type=Path)
    p.add_argument('--record', action='append')
    for name in ('topic','category','cause','session'):
        p.add_argument('--'+name)
    p.add_argument('--from', dest='start', type=lambda s: date.fromisoformat(s).isoformat())
    p.add_argument('--to', dest='end', type=lambda s: date.fromisoformat(s).isoformat())
    p.add_argument('--latest', type=int)
    p.add_argument('--count', type=int)
    p.add_argument('--slow', type=int, default=90)
    p.add_argument('--mode', choices=['original','similar','mixed'], default='original')
    for key in ('include-all','deep','retry','history-checked'):
        p.add_argument('--'+key, action='store_true')
    args = p.parse_args()
    if min(args.count if args.count is not None else 1, args.slow, args.latest if args.latest is not None else 1) <= 0:
        p.error('数量和时间阈值必须为正数')
    try:
        build(args)
    except (ValueError, OSError, KeyError) as exc:
        p.error(str(exc))


if __name__ == '__main__':
    main()
