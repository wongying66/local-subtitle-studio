import hashlib, json, shutil, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
import studio as s
from task_history import History
from test_studio import CFG,SRT

class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)
        self.state=patch.object(s,'state_dir',return_value=self.p/'state');self.state.start()
        self.mac=patch.object(s,'MAC_APP',True);self.mac.start();s.STOP.clear()
        self.duration=patch.object(s,'media_duration',return_value=120);self.duration.start()
        self.cfg=dict(CFG,task_mode='ja',quality='fast',review_enabled=False,review_model=None)
    def tearDown(self):
        s.STOP.clear();self.duration.stop();self.mac.stop();self.state.stop();self.tmp.cleanup()
    def video(self,name='a.mp4',content=b'video'):
        p=self.p/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(content);return p
    def runjob(self,p,mode='ja',**kw):
        cfg=dict(self.cfg,task_mode=mode,**kw);q=s.make_queue([str(p)],cfg);s.worker([],cfg,q);return s.STATE['jobs'][0]
    def fake(self,p,out,cfg,j):
        out.write_text(SRT);s.update(j,media_seconds=120);s.eta_sample(j,'audio',120,10)
    def test_same_path_and_renamed_copy_restore_missing_output(self):
        p=self.video();q=self.p/'renamed'/'b.mp4'
        with patch.object(s,'transcribe',side_effect=self.fake) as tr:
            self.assertEqual(self.runjob(p)['stage'],'完成');self.assertEqual(self.runjob(p)['stage'],'已存在，跳过')
            (self.p/'a.ja.srt').unlink();q.parent.mkdir();p.rename(q)
            with patch.object(s,'resolve_engine',side_effect=AssertionError('no ASR needed')):self.assertEqual(s.preflight([q],self.cfg),[])
            self.assertEqual(self.runjob(q)['stage'],'已存在，跳过');self.assertEqual(tr.call_count,1)
        self.assertEqual(q.with_suffix('.ja.srt').read_text(),SRT)
        t=History(self.p/'state').summary()['totals'];self.assertEqual((t['complete'],t['media_count'],t['reused'],t['audio_seconds']),(1,1,2,120))
    def test_different_languages_not_deduped(self):
        p=self.video()
        with patch.object(s,'transcribe',side_effect=self.fake) as tr:
            self.runjob(p);self.runjob(p,'zh');self.assertEqual(tr.call_count,2)
        t=s.history_store().summary()['totals'];self.assertEqual((t['complete'],t['media_count']),(2,1))
    def test_same_name_changed_content_protects_old_srt(self):
        p=self.video()
        with patch.object(s,'transcribe',side_effect=self.fake) as tr:
            self.runjob(p);p.write_bytes(b'other');j=self.runjob(p)
            self.assertEqual(j['stage'],'失败');self.assertIn('原始内容已变化',j['error']);self.assertEqual(tr.call_count,1)
        self.assertEqual(p.with_suffix('.ja.srt').read_text(),SRT)
    def test_partial_retained_even_after_backup_restore(self):
        p=self.video()
        def partial(p,d,c,j):self.fake(p,d,c,j);s.update(j,audio_warning='音轨损坏')
        with patch.object(s,'transcribe',side_effect=partial) as tr:
            self.assertEqual(self.runjob(p)['stage'],'部分完成');self.assertEqual(self.runjob(p)['stage'],'部分完成');p.with_suffix('.ja.srt').unlink();self.assertEqual(self.runjob(p)['stage'],'部分完成');self.assertEqual(tr.call_count,1)
        t=s.history_store().summary()['totals'];self.assertEqual((t['complete'],t['partial']),(0,1))
    def test_legacy_import_counts_separately(self):
        p=self.video();p.with_suffix('.ja.srt').write_text(SRT)
        with patch.object(s,'transcribe') as tr:self.assertEqual(self.runjob(p)['stage'],'已存在，跳过');tr.assert_not_called()
        t=s.history_store().summary()['totals'];self.assertEqual((t['imported'],t['complete']),(1,1));self.assertIsNone(s.history_store().rate('ja'))
    def test_failed_attempt_can_retry(self):
        p=self.video()
        with patch.object(s,'transcribe',side_effect=RuntimeError('test')):self.assertEqual(self.runjob(p)['stage'],'失败')
        with patch.object(s,'transcribe',side_effect=self.fake):self.assertEqual(self.runjob(p)['stage'],'完成')
        t=s.history_store().summary()['totals'];self.assertEqual((t['failed'],t['complete']),(1,1))
    def test_translation_history_from_same_srt_content(self):
        p=self.p/'a.ja.srt';p.write_text(SRT);q=self.p/'b.ja.srt';q.write_text(SRT)
        with patch.object(s,'api',return_value={'models':[{'name':self.cfg['model']}]}),patch.object(s,'translate_batch',side_effect=lambda m,ts,*a,**kw:['中文']*len(ts)) as tr:
            self.assertEqual(self.runjob(p,'translate')['stage'],'完成');calls=tr.call_count
            self.assertGreater(calls,0)
            with patch.object(s,'api',side_effect=AssertionError('no translation model needed')):
                self.assertEqual(s.preflight([q],dict(self.cfg,task_mode='translate')),[])
                self.assertEqual(self.runjob(q,'translate')['stage'],'已存在，跳过')
            self.assertEqual(tr.call_count,calls)
        self.assertTrue((self.p/'b.zh.bilingual.srt').exists())
    def test_translate_config_offline_for_history(self):
        with patch.object(s,'api',side_effect=OSError('offline')):
            self.assertEqual(s.model_config({'task_mode':'translate','quality':'fast'})['model'],'translategemma:4b')
    def test_history_rate_only_until_live_measurement(self):
        p=self.video()
        with patch.object(s,'transcribe',side_effect=self.fake):self.runjob(p)
        rate=s.history_store().rate('ja');self.assertEqual(rate,(120,10));self.assertIsNone(s.history_store().rate('zh'))
        j={'stage':'排队','eta_kind':'audio','eta_total':600,'eta_done':0}
        r=s.queue_eta([j],'ja',True,historical=rate);self.assertEqual(r['seconds'],50);self.assertTrue(r['historical'])
        s.eta_sample(j,'audio',120,20);r=s.queue_eta([j],'ja',True,historical=rate);self.assertEqual(r['seconds'],100);self.assertFalse(r['historical'])
    def test_search_and_filter_persistent(self):
        p=self.video('中文测试.mp4')
        with patch.object(s,'transcribe',side_effect=self.fake):self.runjob(p,'zh');self.runjob(p,'ja')
        h=History(self.p/'state');self.assertEqual(h.summary('中文测试','zh')['count'],1);self.assertEqual(h.summary('不存在')['count'],0)
    def test_restore_does_not_overwrite(self):
        p=self.p/'a.srt';p.write_text('keep')
        with self.assertRaises(FileExistsError):History.restore(p,b'other')
        self.assertEqual(p.read_text(),'keep')
    def test_fingerprint_content_not_name_and_invalidated(self):
        a=self.video('a.mp4',b'one');b=self.video('b.mp4',b'one');h=s.history_store();d=h.fingerprint(a);self.assertEqual(d,h.fingerprint(b));a.write_bytes(b'two');self.assertNotEqual(h.fingerprint(a),d)
