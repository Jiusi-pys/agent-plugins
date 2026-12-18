import io
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from study import TITLES, main, prior_results, select_bank
from fenbi_exporter.study import identities, load, normalize, stats, summarize
from fenbi_exporter.core import write_json


def record():
    return dict(id='r1', category='练习', date='2026-10-01', title='专项', questions=[dict(
        number=1, question_id='q1', user_answer='B', correct_answer='A', correctness='wrong',
        uncertain_marked=True, options=[dict(label='A', text='A 山河 海洋'), dict(label='B', text='B 山川 海洋')],
        sections=[dict(title='考点', text='考点逻辑填空'), dict(title='来源', text='来源试题1')],
        blocks=[dict(type='text', text=s) for s in [
            '题干</script>', 'A', '山河 海洋', 'B', '山川 海洋', 'A正确答案', 'B你的答案',
            '85 %全站正确率', '1分 42 秒答题用时', 'B易错项', '解析', '隐藏内容']])])


class StudyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.record = record()
        write_json(self.root/'record.json', self.record)
        write_json(self.root/'index.json', {'records': {'xingce:r1': {'latest': 'record.json'}}})

    def build(self, kind, *args):
        with patch.object(sys, 'argv', ['study', kind, '--root', str(self.root), *map(str,args)]):
            main()
        return self.root/'study'/kind

    def row(self):
        return normalize(self.root, self.record, self.record['questions'][0], 'record.json',
                         {'r1#1': {'initial_answer': 'A'}}, 90)

    def test_legacy_boundary_stats_and_missing(self):
        r = self.row()
        self.assertEqual((r['site'], r['seconds'], r['trap']), (85, 102, 'B'))
        self.assertIn('改错', r['tags'])
        self.assertIn('简单失分', r['tags'])
        self.assertNotIn('隐藏内容', r['prompt'])
        rows = [r, dict(r, ok=None), dict(r, site=None, ok=True)]
        self.assertEqual(stats(rows), dict(n=3, known=2, rate=50, paired=1, site=85,
                                           gap=-85, right=102, wrong=102))
        newer = dict(r, record='r2', date='2026-10-02', ok=True)
        groups = summarize([newer], [r, dict(r,category='试卷'), newer], {})
        self.assertEqual(groups[0]['trend'], '已改善')
        self.assertEqual(len(groups[0]['series']), 2)
        self.record['questions'][0]['blocks'].insert(0, dict(type='image', asset='missing.png'))
        self.assertFalse(self.row()['usable'])
        self.record['questions'][0]['blocks'] = [dict(type='text', text='未知布局')]
        self.assertFalse(self.row()['usable'])

    def test_bank_protection_history_and_mixed(self):
        r = dict(self.row(), cause='审题', module='数量关系')
        args = Namespace(deep=False, history_checked=True, mode='similar', count=5, topic=None, cause='审题')
        q = dict(real=True, protected=False, exam='国考', module='数量关系', source='国考第1题',
                 prompt=['新题','A','甲','B','乙'], options={'A':'甲','B':'乙'}, correct='B',
                 topic=r['topic'], solution=['解析'], causes=['审题'])
        pool = [dict(q, **v) for v in [dict(protected=True),dict(real=False),dict(exam='省考'),
                dict(source='广东选调真题'),dict(causes=[]),dict(qid='q1'),dict(prompt=r['prompt'])]]
        self.assertFalse(select_bank(pool,[r],identities(r),args))
        self.assertEqual(len(select_bank([q,q],[r],set(),args)),1)
        args.mode = 'mixed'
        with self.assertRaises(ValueError):
            select_bank([q],[r],set(),args)
        second = dict(q,source='国考第2题',prompt=['另一题','A','甲','B','乙'],topic='另一类')
        self.assertEqual(len(select_bank([q,second],[r,dict(r,topic='另一类')],set(),args)),2)

    def bank_args(self):
        bank = self.root/'bank.json'
        write_json(bank, [dict(real=True, protected=False, exam='国考', module='逻辑填空',
            source='新来源', prompt=['新题','A','甲','B','乙'], options={'A':'甲','B':'乙'},
            correct='A', topic='逻辑填空', solution=['解析'], qid='new')])
        return ['--bank',bank,'--mode','similar','--history-checked','--count','1']

    def test_previously_issued_is_not_fresh(self):
        args = self.bank_args()
        out = self.build('retest', *args)
        self.assertEqual(load(out/'data.json')['questions'][0]['qid'], 'new')
        with patch('sys.stderr', new_callable=io.StringIO) as err, self.assertRaisesRegex(SystemExit, '2'):
            self.build('retest', *args)
        self.assertIn('合规陌生题仅 0 道', err.getvalue())

    def test_superseded_snapshot_excludes_bank_question(self):
        past = record()
        past['questions'][0]['question_id'] = 'new'
        write_json(self.root/'past.json', past)
        write_json(self.root/'index.json', {'records': {'xingce:r1': {
            'latest':'record.json','versions':['past.json','record.json']}}})
        with patch('sys.stderr', new_callable=io.StringIO) as err, self.assertRaisesRegex(SystemExit, '2'):
            self.build('retest', *self.bank_args())
        self.assertIn('合规陌生题仅 0 道', err.getvalue())
        self.assertFalse((self.root/'study/issued.json').exists())

    def test_vocabulary_incremental(self):
        out = self.build('vocabulary')
        lib = load(out/'library.json')
        self.assertEqual(set(lib), {'山河','山川','海洋'})
        self.assertEqual(len(lib['海洋']['contexts']), 2)
        lib['山河']['definition']['基本释义'] = '已有内容'
        write_json(out/'library.json', lib)
        self.build('vocabulary')
        self.assertEqual(load(out/'library.json'), lib)

    def test_browser_roundtrip(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.set_default_timeout(3000)
            errors = []
            page.on('pageerror', lambda err: errors.append(str(err)))

            def visit(kind, *args):
                path = self.build(kind, *args)/(TITLES[kind]+'.html')
                page.goto(path.as_uri())
                self.assertTrue(page.inner_text('section'), errors)

            def export(name):
                path = self.root/name
                with page.expect_download() as dl:
                    page.click('#export')
                dl.value.save_as(path)
                return path

            visit('analyze')
            page.check('#flag')
            self.assertIn('简单失分',page.inner_text('#list'))
            visit('review','--queue',self.root/'study/analyze/review.json')
            self.assertNotIn('正确答案',page.inner_text('body'))
            page.click('[data-option=A]')
            page.click('#lock')
            page.click('#reveal')
            self.assertNotIn('隐藏内容',page.inner_text('body'))
            self.assertFalse(load(export('draft.json'))['questions'])
            page.fill('[data-field=reason]','理由')
            page.fill('[data-field=exclude]','未排除')
            page.reload()
            page.click('#reveal')
            self.assertIn('隐藏内容',page.inner_text('body'))
            page.fill('[data-field=cause]','审题')
            page.fill('[data-field=rule]','核对限定')
            page.click('#confirm')
            result = export('review.json')
            self.assertEqual(load(result)['retest'], ['r1#1'])
            visit('retest','--results',result,'--cause','审题')
            self.assertNotIn('隐藏内容',page.inner_text('body'))
            page.click('[data-option=B]')
            page.once('dialog',lambda dialog:dialog.accept())
            page.click('#submit')
            self.assertIn('0 / 1',page.inner_text('body'))
            retry = export('retry.json')
            self.assertIn('r1#1',prior_results([result,retry])[2])
            visit('review','--results',retry,'--retry')
            self.assertNotIn('隐藏内容',page.inner_text('body'))
            visit('vocabulary')
            page.click('#flip')
            self.assertIn('语义侧重',page.inner_text('body'))
            self.assertFalse(errors)
            browser.close()
