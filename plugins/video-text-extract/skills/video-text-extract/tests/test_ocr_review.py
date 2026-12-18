from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import ocr_review as ocr
import video_extract as wf


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.report = {'cues': [dict(start=1, end=2, text='亭战前', review=True)],
                       'map': {'labels': [dict(start=1, end=3, text='第40军', review=False,
                                               box=[2, 3, 4, 5], sample=1.5)]}}
        self.items = [dict(id=i, kind=kind, raw=r['text'], corrected=r['text'],
                           source_sha256=wf.digest(r['text']), corrected_sha256=wf.digest(r['text']))
                      for i, (kind, r) in enumerate(ocr.entries(self.report), 1)]
        self.job = dict(mode='ocr', id='123', chunks=self.items)
        self.review = dict(model='gpt-6-luna', reasoning_effort='max', job_id='123',
                           chunks=[dict(id=i['id'], text=i['raw'], complete=True,
                                        checked_numbers_negations=True, checked_frame=False,
                                        source_sha256=i['source_sha256'], corrected_sha256=i['corrected_sha256'])
                                   for i in self.items])

    def test_batch_types_and_protected_edits(self):
        self.assertEqual(len(list(ocr.batches(self.items))), 2)
        model = Mock()
        model.correct.return_value = '2\t第41军'
        ocr.correct_batch(model, self.items[1:], '')
        self.assertEqual(self.items[1]['corrected'], '第40军')
        self.assertTrue(self.items[1]['rejected_local_edit'])
        self.assertNotEqual(ocr.protected('不得撤退'), ocr.protected('得撤退'))
        self.assertNotEqual(ocr.protected('2.5万'), ocr.protected('25万'))

    def test_local_misalignment_fails(self):
        model = Mock()
        for result in ('2\t错行', '1\t停战前\n2\t新增'):
            model.correct.return_value = result
            with self.assertRaises(wf.WorkflowError):
                ocr.correct_batch(model, self.items[:1], '')

    def test_frame_required_and_no_multiline_output(self):
        row = self.review['chunks'][0]
        row['text'] = '停战前'
        with self.assertRaises(ValueError):
            wf.validate_review(self.job, self.review)
        row.update(checked_frame=True, text='停战前\n另一句')
        with self.assertRaises(ValueError):
            wf.validate_review(self.job, self.review)

    def test_encoding_loss_rejected_even_with_frame_confirmation(self):
        row = self.review['chunks'][0]
        for damaged in ('???', '亭??', '亭\ufffd前'):
            row.update(checked_frame=True, text=damaged)
            with self.assertRaises(ValueError):
                wf.validate_review(self.job, self.review)
        self.assertTrue(ocr.safe_text('何时', '何时?'))
        self.assertTrue(ocr.safe_text('??', '??'))

    def test_job_binding(self):
        self.review['job_id'] = 'other'
        with self.assertRaises(wf.WorkflowError):
            wf.validate_review(self.job, self.review)

    def test_ordered_publication_preserves_timestamps_boxes_and_stages(self):
        self.review['chunks'][0].update(checked_frame=True, text='停战前')
        self.review['chunks'].reverse()
        wf.validate_review(self.job, self.review)
        ocr.apply_review(self.report, self.items, self.review, 'Qwen')
        cue = self.report['cues'][0]
        self.assertEqual((cue['start'], cue['end'], cue['ocr_text'], cue['local_text'], cue['text']),
                         (1, 2, '亭战前', '亭战前', '停战前'))
        label = self.report['map']['labels'][0]
        self.assertTrue(label['review'])
        self.assertFalse(label['verified'])
        self.assertEqual(label['box'], [2, 3, 4, 5])
        self.assertEqual(label['sample'], 1.5)
