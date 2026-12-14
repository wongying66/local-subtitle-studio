import unittest,tempfile
from pathlib import Path
from unittest.mock import patch
import studio as s

class SpeedTests(unittest.TestCase):
    def test_default_and_old_queue(self):
        with patch.object(s,'MAC_APP',True),patch.object(s,'binary',return_value='dummy'),patch.object(s,'api',return_value={'models':[{'name':'translategemma:4b'},{'name':'qwen2.5:3b'}]}):
            for c in (s.model_config({}),s.speed_queue_config({'quality':'auto','review_model':'qwen2.5:3b','review_enabled':True})):
                self.assertEqual(c['quality'],'fast');self.assertIsNone(c['review_model']);self.assertFalse(c['use_terms']);self.assertFalse(c['review_enabled']);self.assertEqual(c['whisper_model'],s.TURBO_REPO)
    def test_missing_mlx_does_not_switch_cpu(self):
        with patch.object(s,'MAC_APP',True),patch.object(s,'binary',side_effect=lambda name:'whisper' if name=='whisper' else None):
            with self.assertRaisesRegex(RuntimeError,'不自动切换 CPU'):s.resolve_engine({'engine':'auto'})
    def test_translation_logs_both_languages_and_no_context_or_review(self):
        with tempfile.TemporaryDirectory() as t:
            a=Path(t)/'a.srt';b=Path(t)/'b.srt';a.write_text('1\n00:00:01,000 --> 00:00:02,000\n旅の準備\n\n2\n00:00:03,000 --> 00:00:04,000\n何年前?\n',encoding='utf8');s.STOP.clear()
            with patch.object(s,'translate_batch',return_value=['旅途的准备','几年前？']) as batch,patch.object(s,'translate_context',side_effect=AssertionError('no overlap')),patch.object(s,'review_batch',side_effect=AssertionError('no review')),patch.object(s,'log') as logger:
                s.translate(a,b,'translategemma:4b',6,{},review_enabled=False,speed_first=True)
            batch.assert_called_once_with('translategemma:4b',['旅の準備','何年前?'],strict=False);self.assertTrue(any('旅の準備' in str(c) and '旅途的准备' in str(c) for c in logger.call_args_list));self.assertEqual(len(s.read_srt(b)[0]),2)
    def test_bad_group_one_attempt_each_no_alternate_model(self):
        with tempfile.TemporaryDirectory() as t:
            a=Path(t)/'a.srt';b=Path(t)/'b.srt';a.write_text('1\n00:00:01,000 --> 00:00:02,000\n旅の準備\n\n2\n00:00:03,000 --> 00:00:04,000\n何年前?\n',encoding='utf8');s.STOP.clear()
            with patch.object(s,'translate_batch',side_effect=[ValueError('invalid group'),ValueError('invalid line'),['几年前？']]) as batch,patch.object(s,'rescue_translation',side_effect=AssertionError('no alternate')):
                s.translate(a,b,'translategemma:4b',6,{},review_enabled=False,speed_first=True)
            self.assertEqual(batch.call_count,3);self.assertEqual(s.read_srt(b)[0][0][2],s.PENDING_ZH)

    def test_speed_keeps_mixed_language_for_later_review(self):
        with patch.object(s,'ask',return_value='アンコールバット') as ask:
            self.assertEqual(s.translate_batch('model',['アンコールバット'],strict=False),['アンコールバット']);ask.assert_called_once()
