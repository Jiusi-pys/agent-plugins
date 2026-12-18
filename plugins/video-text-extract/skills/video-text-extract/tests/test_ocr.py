from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import video_ocr as ocr
import map_ocr


class CaptionTests(unittest.TestCase):
    def test_map_labels_keep_concurrent_names_and_reappearances(self):
        a = ('地名及其他', '大连', .97, [20, 30, 54, 60])
        b = ('部队', '第40军', .91, [70, 80, 98, 99])
        c = ('部队', '第40军', .99, [74, 81, 99, 97])
        labels = map_ocr.intervals([(0, [a, b, c]), (.5, [b]), (3, [a])], .5, 3.2)
        self.assertEqual(len(labels), 3)
        unit = next(x for x in labels if x['category'] == '部队')
        self.assertEqual(unit['samples'], 2)
        self.assertEqual(unit['box'], c[3])
        self.assertEqual(labels[-1]['end'], 3.2)
        self.assertTrue(labels[-1]['review'])

    def test_map_classification(self):
        self.assertEqual(map_ocr.kind('大连'), '地名及其他')
        self.assertEqual(map_ocr.kind('美第31团级战斗队'), '部队')
        self.assertEqual(map_ocr.kind('第135团6连'), '部队')
        self.assertEqual(map_ocr.kind('上甘岭战役第3天'), '战役')

    def test_calendar_changes_are_not_merged(self):
        rows = [(i / 2, [('日期', text, .98, [0, 0, 20, 20])])
                for i, text in enumerate(['1950年6月25日', '1950年6月26日', '1950年6月25日'])]
        result = map_ocr.intervals(rows, .5, 1.5)
        self.assertEqual(len(result), 3)
        self.assertEqual(result[1]['end'], 1.0)

    def test_offline_index_escapes_caption_text(self):
        from unittest.mock import patch
        report = dict(duration=1, cues=[], map=dict(labels=[], interval=.5))
        with patch.object(map_ocr, 'thumbnails', return_value=[]):
            page = map_ocr.render_index(None, report, '</script><b>')
        self.assertNotIn('</script><b>', page)
        self.assertIn(r'\u003c/script>', page)

    def test_adjacent_frames_vote_but_keep_later_repetition(self):
        rows = [(0, '这里是第一行字幕', .96, None), (.25, '这里是第一行字墓', .78, None),
                (.50, '这里是第一行字幕', .98, None), (2, '这里是第一行字幕', .99, None)]
        cues = ocr.merge(rows, .25, 2.1)
        self.assertEqual([c['text'] for c in cues], ['这里是第一行字幕'] * 2)
        self.assertEqual(cues[0]['start'], 0)
        self.assertEqual(cues[-1]['end'], 2.1)

    def test_numbers_negation_and_background(self):
        rows = [(0, '部队于10日到达', .99, None), (.25, '部队于11日到达', .99, None),
                (.5, '部队于11日未到达', .99, None), (.75, 'English subtitle', .99, None),
                (1, '标签', .4, None)]
        self.assertEqual(len(ocr.merge(rows, .25, 2)), 3)

    def test_srt_rounding(self):
        self.assertEqual(ocr.timestamp(3599.9999), '01:00:00,000')

    def test_existing_srt_rolls_back_new_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt = root / '片名.srt'
            srt.write_text('original')
            with self.assertRaises(FileExistsError):
                ocr.publish({'cues': [{'start': 0, 'end': 1, 'text': '测试'}]}, root, '片名')
            self.assertEqual(srt.read_text(), 'original')
            self.assertEqual(list(root.iterdir()), [srt])
