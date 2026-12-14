import json, shutil, sys, tempfile, unittest, wave
from pathlib import Path
from unittest.mock import patch
import studio as s
import tuning as t
from test_studio import SRT

class TuningTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.state=self.root/'state';self.p=patch.object(s,'state_dir',return_value=self.state);self.p.start();s.STOP.clear();s.TUNING_LOCAL.config={}
    def tearDown(self):
        self.p.stop();self.tmp.cleanup();s.STOP.clear();s.TUNING_LOCAL.config={}
    def test_saved_config(self):
        self.assertEqual(s.saved_tuning(),t.DEFAULTS);cfg=t.validate({'chunk':180,'previous':True});s.atomic(s.tuning_path(),json.dumps(cfg));self.assertEqual(s.saved_tuning(),cfg)
    def test_reject_invalid(self):
        for d in ({'batch':0},{'chunk':True},{'previous':1},{'unknown':1},{'temperature':float('nan')}):
            with self.assertRaises(ValueError):t.validate(d)
        self.assertIs(type(t.validate({'batch':6.0})['batch']),int)
    def test_one_factor(self):
        c=t.trials(t.DEFAULTS,'chunk',[60,120,180]);self.assertEqual(len(c),3);self.assertEqual({t.fingerprint(x) for x in c}.__len__(),3);self.assertEqual({x['batch'] for x in c},{6})
        with self.assertRaises(ValueError):t.trials(t.DEFAULTS,'chunk',[60,60])
    def test_cer(self):
        self.assertAlmostEqual(t.cer('你好，世界！','你好世外'),.25);self.assertEqual(t.cer('ABC','abc'),0);self.assertIsNone(t.cer('','abc'))
    def test_cache_identity(self):
        p=self.root/'a.zh.srt';a=s.translation_cache(p,'translategemma:4b',{});b=s.translation_cache(p,'translategemma:4b',{'batch':9});self.assertNotEqual(a,b);self.assertIn('.v22.progress.json',a.name)
    def test_worker_tuned_params(self):
        s.TUNING_LOCAL.config=t.validate({'temperature':.2,'previous':True,'no_speech':.4})
        (self.root/'mlx_whisper.py').write_text('def transcribe(audio,**kw):\n assert kw["temperature"]==.2 and kw["condition_on_previous_text"] and kw["no_speech_threshold"]==.4\n return {"segments":[{"start":0,"end":1,"text":"ok"}]}\n')
        import os
        with patch.dict(os.environ,{'PYTHONPATH':str(self.root)}),s.TurboSession(sys.executable,'fake',{}) as session:
            self.assertEqual(session.recognize(self.root/'input.wav',self.root/'r.json')['segments'][0]['text'],'ok')
    def test_ollama_tuned_params(self):
        s.TUNING_LOCAL.config=t.validate({'num_ctx':8192,'keep_alive':5})
        with patch.object(s,'api',return_value={'message':{'content':'中文'}}) as api:
            s.ask('x','日本語');payload=api.call_args.args[1];self.assertEqual(payload['options']['num_ctx'],8192);self.assertEqual(payload['keep_alive'],'5m')
    def test_translation_bench_isolated(self):
        p=self.root/'source.ja.srt';p.write_text(SRT);prod=self.root/'source.zh.srt';prod.write_text('original');spec=dict(source=str(p),mode='translate',factor='batch',configs=t.trials(t.DEFAULTS,'batch',[3,6]),minutes=1,offset=0,lines=20,reference='',exe='',model='translategemma:4b')
        with patch.object(s,'release_model'),patch.object(s,'guard_space'),patch.object(s,'translate_batch',side_effect=lambda model,texts,*a,**k:['中文']*len(texts)) as tr:
            s.benchmark_worker(spec)
        report=s.benchmark_history()[0];self.assertEqual(report['status'],'结束');self.assertEqual(len(report['trials']),2);self.assertTrue(all(Path(x['output']).is_file() for x in report['trials']));self.assertGreaterEqual(tr.call_count,2);self.assertEqual(prod.read_text(),'original');self.assertFalse(s.history_store().path.exists())
    @unittest.skipUnless(shutil.which('ffmpeg'),'FFmpeg unavailable')
    def test_asr_bench_real_ffmpeg_mock_model(self):
        p=self.root/'input.wav';out=self.root/'input.ja.srt';out.write_text('original')
        with wave.open(str(p),'wb') as w:w.setparams((1,2,16000,0,'NONE',''));w.writeframes(b'\x01\x00'*16000*2)
        spec=dict(source=str(p),mode='ja',factor='chunk',configs=t.trials(t.DEFAULTS,'chunk',[60,120]),minutes=1,offset=0,lines=20,reference='日本語',exe='fake',model='fake')
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s,'guard_space'),patch.object(s.TurboSession,'recognize',return_value={'segments':[{'start':0,'end':1,'text':'日本語'}]}) as rec:
            s.benchmark_worker(spec)
        r=s.benchmark_history()[0];self.assertEqual(r['status'],'结束');self.assertEqual(rec.call_count,2);self.assertEqual(r['sample_seconds'],2);self.assertTrue(all(x['cer']==0 and x['rate']>0 for x in r['trials']));self.assertEqual(out.read_text(),'original');self.assertFalse(s.history_store().path.exists())
    def test_invalid_bench_input(self):
        p=self.root/'x.srt';p.write_text(SRT)
        with self.assertRaises(ValueError):s.benchmark_spec({'source':str(p),'mode':'ja','factor':'chunk','values':[60,120]})
    def test_disk_failure_releases_busy(self):
        p=self.root/'x.srt';p.write_text(SRT);spec=dict(source=str(p),mode='translate',factor='batch',configs=t.trials(t.DEFAULTS,'batch',[3,6]),minutes=1,offset=0,lines=20,reference='',exe='',model='x')
        with patch.object(s,'guard_space',side_effect=s.SpacePause('low')):s.benchmark_worker(spec)
        self.assertFalse(s.STATE['busy']);self.assertEqual(s.benchmark_history()[0]['status'],'已暂停')
