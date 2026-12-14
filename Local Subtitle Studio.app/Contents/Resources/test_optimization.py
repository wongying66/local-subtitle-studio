"""Regression coverage for v2.2.5 queue, direct input, preflight, and soft terminology hints."""
import hashlib,json,os,tempfile,unittest,threading,urllib.request,urllib.error
from pathlib import Path
from unittest.mock import patch
import studio as s
from test_studio import SRT,CFG

class Optimizations(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name);self.store=self.p/'AppState';self.store.mkdir()
        self.state=patch.object(s,'state_dir',return_value=self.store);self.state.start()
        s.STOP.clear();self.cfg=dict(CFG,model='translategemma:4b',review_enabled=False,apply_review=False,whisper_model='small',batch=1,quality='auto')
    def tearDown(self):self.state.stop();s.STOP.clear();self.tmp.cleanup()
    def source(self,name='movie.ja.srt'):
        p=self.p/name;p.write_text(SRT,encoding='utf8');return p
    def models(self,*a,**kw):return {'models':[{'name':self.cfg['model']}]}
    def test_resume_fixed_retranslate_target_and_no_recognition(self):
        src=self.source();old=self.p/'movie.zh.srt';old.write_text(SRT,encoding='utf8');q=s.make_queue([str(src)],dict(self.cfg,retranslate=True));target=Path(q['tasks'][0]['zh']);self.assertNotEqual(target,old)
        def interrupted(m,t):
            if t=='ありがとう。':raise s.Stopped()
            if t.startswith('[['):raise ValueError('force per-cue')
            return '测试字幕'
        with patch.object(s,'api',side_effect=self.models),patch.object(s,'ask',side_effect=interrupted):s.worker([],q['config'],q)
        summary=s.pending_summary();self.assertEqual(summary['tasks'][0]['done'],1);self.assertEqual(summary['tasks'][0]['total'],3)
        reopened=s.read_pending();self.assertEqual(reopened['tasks'][0]['zh'],str(target))
        with patch.object(s,'api',side_effect=self.models),patch.object(s,'translate_batch',side_effect=lambda m,ts:['继续字幕']*len(ts)),patch.object(s,'transcribe') as tr:s.worker([],reopened['config'],reopened);tr.assert_not_called()
        self.assertEqual(old.read_text(),SRT);self.assertTrue(target.exists());self.assertEqual(s.read_srt(target)[0][0][2],'测试字幕');self.assertFalse(s.queue_file().exists())
    def test_changed_source_refused_and_preserved(self):
        p=self.source();q=s.make_queue([str(p)],self.cfg);p.write_text(SRT+'\n',encoding='utf8')
        with patch.object(s,'api',side_effect=self.models),patch.object(s,'translate') as tr:s.worker([],self.cfg,q);tr.assert_not_called()
        self.assertEqual(s.read_pending()['tasks'][0]['status'],'failed');self.assertIn('原文件已变化',s.STATE['jobs'][0]['error'])
    def test_queue_skips_completed_and_recovers_remaining(self):
        a=self.source('a.ja.srt');b=self.source('b.ja.srt');q=s.make_queue([str(a),str(b)],self.cfg)
        q['tasks'][0]['status']='complete';s.save_pending(q)
        with patch.object(s,'api',side_effect=self.models),patch.object(s,'translate_batch',side_effect=lambda m,ts:['中文']*len(ts)):s.worker([],self.cfg,s.read_pending())
        self.assertFalse((self.p/'a.zh.srt').exists());self.assertTrue((self.p/'b.zh.srt').exists());self.assertFalse(s.queue_file().exists())
    def test_srt_preflight_does_not_require_whisper(self):
        p=self.source()
        with patch.object(s,'api',side_effect=self.models),patch.object(s,'resolve_engine',side_effect=AssertionError('not needed')):self.assertEqual(s.preflight([p],self.cfg),[])
    def test_video_preflight_missing_ffmpeg(self):
        p=self.p/'movie.mp4';p.write_bytes(b'video')
        with patch.object(s,'api',side_effect=self.models),patch.object(s,'resolve_engine',return_value=('whisper','dummy')),patch.object(s,'binary',return_value=None):
            with self.assertRaisesRegex(RuntimeError,'FFmpeg'):s.preflight([p],self.cfg)
    def test_cache_sha_and_warning_before_recognition(self):
        p=self.p/'movie.mp4';p.touch();cache=self.p/'cache'/'whisper';cache.mkdir(parents=True);ck=cache/'small.pt';ck.write_bytes(b'incomplete')
        with patch.dict(os.environ,{'XDG_CACHE_HOME':str(cache.parent)}),patch.object(s,'api',side_effect=self.models),patch.object(s,'resolve_engine',return_value=('whisper','dummy')),patch.object(s,'binary',return_value='ffmpeg'):
            self.assertIn('未通过完整性校验',s.preflight([p],self.cfg)[0]);ck.unlink();self.assertIn('首次使用',s.preflight([p],self.cfg)[0]);ck.write_bytes(b'valid')
            with patch.dict(s.WHISPER_SHA256,{'small':hashlib.sha256(b'valid').hexdigest()}):self.assertEqual(s.preflight([p],self.cfg),[])
    def test_scratch_cleanup_only_owned_directories(self):
        root=self.store/'Scratch';root.mkdir();own=root/'lss-work-dead';own.mkdir();(own/'speech.wav').write_bytes(b'pcm');external=self.p/'movie.mp4';external.write_bytes(b'keep');other=root/'other';other.mkdir();(root/'lss-work-link').symlink_to(other,target_is_directory=True)
        s.cleanup_scratch();self.assertFalse(own.exists());self.assertTrue(other.exists());self.assertTrue((root/'lss-work-link').is_symlink());self.assertEqual(external.read_bytes(),b'keep')
    def test_terms_and_hints_are_grounded_and_optional(self):
        rows=[('1','', 'フードさんは強い'),('2','','フードさんと対戦'),('3','','ボンチャンさん'),('4','','ボンチャンさんもいる')]
        terms=s.recurring_terms(rows);self.assertIn('フード',terms);self.assertIn('ボンチャン',terms)
        response={'message':{'content':json.dumps({'terms':[{'ja':'フード','zh':'Fuudo'},{'ja':'幻の名前','zh':'虚构'},{'ja':'ボンチャン','zh':'ボンチャン'}]})}}
        with patch.object(s,'api',return_value=response):g=s.film_glossary('qwen2.5:3b',rows,terms)
        self.assertEqual(g,{'フード':'Fuudo'});hint=s.translation_hints(rows,['Fuudo很强'],1,1,terms,g);self.assertIn('Fuudo',hint);self.assertIn('Fuudo很强',hint)
        self.assertEqual(s.film_glossary(None,rows,terms),{})
    def test_hints_failure_falls_back_to_regular_context(self):
        rows=[(str(i),'',str(i)) for i in range(3)]
        def batch(m,ts,hints=None):
            if hints:raise ValueError('invalid hinted format')
            return ['中文']*len(ts)
        with patch.object(s,'translate_batch',side_effect=batch):self.assertEqual(s.translate_context('model',rows,1,1,hints='hint'),['中文'])
    def test_mac_no_large_optional_model(self):
        with patch.object(s,'MAC_APP',True),patch.object(s,'api',return_value={'models':[{'name':x} for x in ['translategemma:4b','translategemma:12b','qwen2.5:7b']]}),patch.object(s,'binary',return_value=None):
            cfg=s.model_config({'quality':'auto'});self.assertIsNone(cfg['review_model']);self.assertIsNone(cfg['glossary_model']);self.assertEqual(cfg['model'],'translategemma:4b')
    def test_worker_releases_only_used_translation_model_and_source_unchanged(self):
        p=self.source();original=p.read_bytes();q=s.make_queue([str(p)],self.cfg)
        with patch.object(s,'MAC_APP',True),patch.object(s,'api',side_effect=self.models),patch.object(s,'release_model') as rel,patch.object(s,'translate_batch',side_effect=lambda m,ts:['中文']*len(ts)):s.worker([],self.cfg,q);rel.assert_called_once_with(self.cfg['model'])
        self.assertEqual(p.read_bytes(),original);self.assertTrue((p.parent/'movie.zh.bilingual.srt').exists());self.assertFalse(s.queue_file().exists())
    def test_http_recovery_and_upload_rejection(self):
        p=self.source();q=s.make_queue([str(p)],self.cfg)
        server=s.ThreadingHTTPServer(('127.0.0.1',0),s.Handler);t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        url='http://127.0.0.1:'+str(server.server_port);headers={'X-Studio-Token':s.TOKEN,'Content-Type':'application/json'}
        op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def request(path,data=None):
            req=urllib.request.Request(url+path,data=None if data is None else json.dumps(data).encode(),headers=headers)
            with op.open(req,timeout=3) as r:return json.load(r)
        try:
            with patch.object(s,'MAC_APP',True),patch.object(s,'api',side_effect=self.models),patch.object(s,'translate_batch',side_effect=lambda m,ts:['中文']*len(ts)):
                s.STATE.update(busy=False,jobs=[],log=[],message='准备就绪')
                self.assertEqual(request('/status')['recovery']['count'],1)
                with self.assertRaises(urllib.error.HTTPError):request('/upload?group=1&name=a.mp4',{})
                self.assertTrue(request('/resume',{})['ok'])
                import time
                for _ in range(100):
                    if not request('/status')['busy']:break
                    time.sleep(.05)
                self.assertTrue((self.p/'movie.zh.srt').exists());self.assertFalse(s.queue_file().exists());self.assertIsNone(request('/status')['recovery'])
        finally:server.shutdown();server.server_close();t.join(timeout=2)

if __name__=='__main__':unittest.main()
