import unittest,tempfile,json
from pathlib import Path
from unittest.mock import patch
import studio as s
from test_studio import SRT,CFG

class SplitModes(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.p=Path(self.tmp.name)
        self.state=patch.object(s,'state_dir',return_value=self.p/'state');self.state.start()
        self.mac=patch.object(s,'MAC_APP',True);self.mac.start();s.STOP.clear()
        self.cfg=dict(CFG,model='translategemma:4b',quality='fast',review_enabled=False,apply_review=False,review_model=None,batch=6,reuse_plain=True)
    def tearDown(self):
        s.STOP.clear();self.mac.stop();self.state.stop();self.tmp.cleanup()
    def video(self,name='a.avi'):
        p=self.p/name;p.write_bytes(name.encode());return p
    def source(self,name='a.ja.srt'):
        p=self.p/name;p.write_text(SRT,encoding='utf8');return p
    def test_ja_config_and_preflight_offline(self):
        p=self.video()
        with patch.object(s,'api',side_effect=AssertionError('Ollama not needed')),patch.object(s,'binary',return_value='mlx_whisper'),patch.object(s,'resolve_engine',return_value=('mlx','mlx_whisper')),patch.object(s,'mlx_cached_model',return_value='/cached'):
            cfg=s.model_config({'task_mode':'ja','quality':'fast'});self.assertEqual(cfg['task_mode'],'ja');self.assertEqual(s.preflight([p],cfg),[])
    def test_ja_queue_batch_no_translation(self):
        a=self.video();b=self.video('b.avi');cfg=dict(self.cfg,task_mode='ja');q=s.make_queue([str(self.p)],cfg)
        def fake(p,ja,c,j):ja.write_text(SRT,encoding='utf8')
        with patch.object(s,'api',side_effect=AssertionError('no Ollama')),patch.object(s,'transcribe',side_effect=fake) as tr,patch.object(s,'translate') as tl:
            s.worker([],cfg,q);self.assertEqual(tr.call_count,2);tl.assert_not_called()
        self.assertTrue((self.p/'a.ja.srt').exists());self.assertTrue((self.p/'b.ja.srt').exists());self.assertFalse((self.p/'a.zh.srt').exists());self.assertFalse(s.queue_file('ja').exists())
    def test_translate_only_existing_sources(self):
        a=self.video();self.video('b.avi');self.source();cfg=dict(self.cfg,task_mode='translate');q=s.make_queue([str(self.p)],cfg)
        self.assertEqual([Path(t['file']) for t in q['tasks']],[a]);
        with patch.object(s,'api',return_value={'models':[{'name':cfg['model']}]}),patch.object(s,'transcribe',side_effect=AssertionError('no ASR')),patch.object(s,'translate_batch',side_effect=lambda m,ts,*a,**kw:['中文']*len(ts)):
            self.assertEqual(s.preflight([a],cfg),[]);s.worker([],cfg,q)
        self.assertTrue((self.p/'a.zh.srt').exists());self.assertTrue((self.p/'a.zh.bilingual.srt').exists());self.assertFalse((self.p/'b.ja.srt').exists())
    def test_two_independent_queues_preserve_old(self):
        a=self.video();b=self.source('old.ja.srt');old=s.make_queue([str(b)],self.cfg);q=s.make_queue([str(a)],dict(self.cfg,task_mode='ja'))
        self.assertEqual(s.read_pending('translate'),old);self.assertEqual(s.read_pending('ja'),q)
        q['tasks'][0]['status']='complete';s.save_pending(q);self.assertIsNone(s.read_pending('ja'));self.assertEqual(s.read_pending('translate'),old)
    def test_translate_missing_input_never_recognizes(self):
        a=self.video();cfg=dict(self.cfg,task_mode='translate')
        with self.assertRaisesRegex(ValueError,'日语 SRT'):s.make_queue([str(a)],cfg)
        with patch.object(s,'api',return_value={'models':[{'name':cfg['model']}]}),patch.object(s,'resolve_engine',side_effect=AssertionError('no ASR')):
            with self.assertRaisesRegex(ValueError,'缺少日语字幕'):s.preflight([a],cfg)
