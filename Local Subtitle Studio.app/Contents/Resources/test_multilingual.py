import json, os, shutil, sys, tempfile, threading, unittest, wave
from pathlib import Path
from unittest.mock import patch
import studio as s
from test_studio import CFG, SRT

class MultilingualTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)
        self.state=patch.object(s,'state_dir',return_value=self.p/'state');self.state.start()
        self.mac=patch.object(s,'MAC_APP',True);self.mac.start();s.STOP.clear()
        self.cfg=dict(CFG,quality='fast',engine='auto',whisper_model=s.TURBO_REPO,reuse_plain=True)
    def tearDown(self):
        s.STOP.clear();self.mac.stop();self.state.stop();self.tmp.cleanup()
    def media(self,name='a.mp3'):
        p=self.p/name;p.write_bytes(name.encode());return p
    def test_config_and_preflight_no_translation_backend(self):
        p=self.media()
        with patch.object(s,'api',side_effect=AssertionError('Ollama not required')),patch.object(s,'binary',return_value='mlx_whisper'),patch.object(s,'resolve_engine',return_value=('mlx','mlx_whisper')),patch.object(s,'mlx_cached_model',return_value='/cached'),patch.object(s,'simplified_texts',side_effect=lambda x:x):
            for mode in ('zh','yue','en','auto'):
                c=s.model_config({'task_mode':mode,'quality':'fast'});self.assertEqual(c['task_mode'],mode);self.assertEqual(s.preflight([p],c),[])
    def test_distinct_output_paths_and_legacy_queue(self):
        p=self.media();qs={}
        for mode in s.ASR_MODES:qs[mode]=s.make_queue([str(p)],dict(self.cfg,task_mode=mode))
        self.assertEqual(len({q['tasks'][0]['ja'] for q in qs.values()}),5)
        self.assertEqual(len({s.queue_file(mode) for mode in qs}),5)
        for mode,q in qs.items():self.assertEqual(s.read_pending(mode),q)
        self.assertEqual(Path(qs['zh']['tasks'][0]['ja']).name,'a.zh.asr.srt')
        self.assertEqual(Path(qs['zh']['tasks'][0]['zh']).name,'a.zh.srt')
    def test_chinese_batch_ignores_japanese_and_old_translation(self):
        a=self.media();b=self.media('b.mkv');(self.p/'a.ja.srt').write_text(SRT);old=self.p/'a.zh.srt';old.write_text(SRT)
        cfg=dict(self.cfg,task_mode='zh');q=s.make_queue([str(self.p)],cfg)
        with patch.object(s,'api',side_effect=AssertionError('no Ollama')),patch.object(s,'transcribe',side_effect=lambda p,d,c,j:d.write_text(SRT)) as tr,patch.object(s,'translate') as tl:
            s.worker([],cfg,q);self.assertEqual(tr.call_count,2);tl.assert_not_called()
        self.assertTrue((self.p/'a.zh.asr.srt').is_file());self.assertTrue((self.p/'b.zh.asr.srt').is_file());self.assertEqual(old.read_text(),SRT);self.assertIsNone(s.read_pending('zh'))
        self.assertFalse(s.source_srt(self.p/'a.zh.asr.srt'))
    def test_reuse_only_matching_language_output(self):
        p=self.media();(self.p/'a.ja.srt').write_text(SRT);(self.p/'a.zh.srt').write_text(SRT)
        cfg=dict(self.cfg,task_mode='zh');d,_=s.output_paths(p,'','zh')
        self.assertIsNone(s.existing_source(p,d,cfg));self.assertFalse(s.has_source_srt(p,d,cfg));d.write_text(SRT)
        self.assertEqual(s.existing_source(p,d,cfg),d);self.assertTrue(s.has_source_srt(p,d,cfg))
    def test_language_passes_to_real_worker_protocol(self):
        (self.p/'mlx_whisper.py').write_text('def transcribe(audio, **kw):\n assert kw["task"]=="transcribe"\n assert kw["temperature"]==0. and kw["fp16"] is True\n return {"segments":[{"start":0,"end":1,"text":str(kw["language"])}]}\n')
        with patch.dict(os.environ,{'PYTHONPATH':str(self.p)}):
            for mode in s.ASR_MODES:
                with s.TurboSession(sys.executable,'fake',{'asr_language':mode}) as session:
                    r=session.recognize(self.p/'a.wav',self.p/'result.json')
                    self.assertEqual(r['segments'][0]['text'],'None' if mode=='auto' else mode)
    def test_preferred_audio_language(self):
        streams={'streams':[{'index':1,'tags':{'language':'jpn'}},{'index':2,'tags':{'language':'zho'}},{'index':3,'tags':{'language':'eng'}},{'index':4,'tags':{'language':'yue'}}]}
        with patch.object(s,'binary',return_value='ffprobe'),patch.object(s.subprocess,'check_output',return_value=json.dumps(streams).encode()):
            for mode,index in [('ja',1),('zh',2),('en',3),('yue',4)]:self.assertEqual(s.audio_track(self.p/'a.mkv',mode),'0:'+str(index))
            self.assertEqual(s.audio_track(self.p/'a.mkv','auto'),'0:a:0')
    @unittest.skipUnless(sys.platform=='darwin' or shutil.which('uconv'),'system ICU unavailable')
    def test_actual_icu_conversion_preserves_subtitle_boundaries(self):
        self.assertEqual(s.simplified_texts(['繁體中文，這個測試。','廣東話\nHello 世界','']),['繁体中文，这个测试。','广东话\nHello 世界',''])
    @unittest.skipUnless(sys.platform=='darwin' or shutil.which('uconv'),'system ICU unavailable')
    def test_end_to_end_output_uses_simplified_text_preserves_timing(self):
        src=self.media();dest,_=s.output_paths(src,'','zh');cfg=dict(self.cfg,task_mode='zh');job={}
        def extract(src,wav,ff,job,duration):
            self.assertEqual(job['asr_language'],'zh');return []
        def fake_turbo(src,dest,wav,temp,wm,exe,job):
            self.assertEqual(job['asr_language'],'zh');return {'segments':[{'start':1.25,'end':3.5,'text':'這是繁體字。'}]},None
        with patch.object(s,'resolve_engine',return_value=('mlx','fake')),patch.object(s,'binary',side_effect=lambda name:shutil.which(name) or 'fake'),patch.object(s,'media_duration',return_value=4),patch.object(s,'guard_space'),patch.object(s,'extract_audio',side_effect=extract),patch.object(s,'turbo_transcribe',side_effect=fake_turbo),patch.object(s,'api',side_effect=AssertionError('no Ollama')):
            s.transcribe(src,dest,cfg,job)
        self.assertEqual(s.read_srt(dest)[0],[('1','00:00:01,250 --> 00:00:03,500','这是繁体字。')]);self.assertEqual(json.loads(dest.with_suffix('.asr.json').read_text())['language'],'zh')
    def test_queue_eta_in_all_languages(self):
        for mode in s.ASR_MODES:
            job={'stage':'识别'};s.eta_progress(job,'audio',600,120);s.eta_sample(job,'audio',120,12)
            self.assertEqual(s.queue_eta([job],mode,True)['seconds'],48)
    def test_checkpoints_do_not_mix_languages(self):
        src=self.media();dest=self.p/'same.srt';wav=self.p/'speech.wav'
        with wave.open(str(wav),'wb') as f:f.setparams((1,2,16000,0,'NONE',''));f.writeframes(bytes(32000))
        paths=[]
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s.TurboSession,'recognize',return_value={'segments':[{'start':0,'end':1,'text':'test'}]}):
            for mode in s.ASR_MODES:
                _,folder=s.turbo_transcribe(src,dest,wav,self.p,s.TURBO_REPO,'dummy',{'asr_language':mode});paths.append(folder)
        self.assertEqual(len(set(paths)),5)
    def test_new_audio_extensions(self):
        files=[self.media('a'+suffix) for suffix in ('.ogg','.opus','.aiff','.aif','.wma','.mka')]
        self.assertEqual(len(s.collect_for_mode([str(p) for p in files[:1]],dict(self.cfg,task_mode='zh'))),1)
        for p in files:self.assertIn(p.suffix,s.EXT)

if __name__=='__main__':unittest.main()
