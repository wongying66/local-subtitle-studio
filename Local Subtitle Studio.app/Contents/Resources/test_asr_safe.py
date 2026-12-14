import json, os, sys, tempfile, unittest, wave, subprocess
from pathlib import Path
from unittest.mock import patch
import studio as s

class SafeASR(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.src=self.root/'movie.avi';self.src.write_bytes(b'source');self.dest=self.root/'movie.ja.srt';self.wav=self.root/'speech.wav'
        with wave.open(str(self.wav),'wb') as f:f.setparams((1,2,16000,0,'NONE','not compressed'));f.writeframes(b'\0\0'*16000*5)
        self.job={};s.STOP.clear();self.state=patch.object(s,'state_dir',return_value=self.root/'state');self.state.start();self.chunk=patch.object(s,'ASR_CHUNK',2);self.chunk.start()
    def tearDown(self):self.state.stop();self.chunk.stop();s.STOP.clear();self.tmp.cleanup()
    def good(self):return {'segments':[{'start':0,'end':.8,'text':'こんにちは。'}]}
    def repeated(self):return {'segments':[{'start':i/10,'end':(i+1)/10,'text':'ん'} for i in range(10)]}
    def test_repeated_single_character_and_phrase(self):
        for data in [self.repeated(),{'segments':[{'start':0,'end':1,'text':'この車は、'+'スタッフの'*20}]}]:
            with self.assertRaisesRegex(ValueError,'重复|相同|占比'):s.validate_asr_chunk(data,2)
        self.assertEqual(len(s.validate_asr_chunk({'segments':[{'start':0,'end':.4,'text':'ん'}]},2)),1)
    def test_zero_time_rejected_and_silence_allowed(self):
        with self.assertRaisesRegex(ValueError,'时间戳'):s.validate_asr_chunk({'segments':[{'start':0,'end':0,'text':'ん'}]},2)
        self.assertEqual(s.validate_asr_chunk({'segments':[]},2),[])
    def test_cache_prefers_local_snapshot(self):
        repo=self.root/'models--mlx-community--whisper-small-mlx';snap=repo/'snapshots'/'rev';snap.mkdir(parents=True);(repo/'refs').mkdir();(repo/'refs'/'main').write_text('rev');(snap/'config.json').touch();(snap/'weights.npz').touch()
        with patch.dict(os.environ,{'HF_HUB_CACHE':str(self.root)}):self.assertEqual(s.mlx_cached_model('mlx-community/whisper-small-mlx'),str(snap))
    def test_retry_precision_and_global_time(self):
        calls=[]
        def fake(args,*a,**kw):
            calls.append(args[-1]);Path(args[-2]).write_text(json.dumps(self.repeated() if len(calls)==1 else self.good()))
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s,'binary',return_value=None),patch.object(s,'run_cmd',side_effect=fake):
            data,folder=s.safe_mlx_transcribe(self.src,self.dest,self.wav,self.root,'small','dummy',self.job)
        self.assertEqual(calls,['fp16','fp32','fp16','fp16']);self.assertEqual([x['start'] for x in data['segments']],[0,2,4]);self.assertEqual(len(list(folder.glob('*.json'))),3)
    def test_resume_and_fail_closed(self):
        calls=[]
        def fail(args,*a,**kw):
            calls.append(args[-1]);Path(args[-2]).write_text(json.dumps(self.good() if len(calls)==1 else self.repeated()))
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s,'binary',return_value=None),patch.object(s,'run_cmd',side_effect=fail):
            with self.assertRaisesRegex(RuntimeError,'未|不进入翻译'):s.safe_mlx_transcribe(self.src,self.dest,self.wav,self.root,'small','dummy',self.job)
        self.assertFalse(self.dest.exists());self.assertEqual(len(calls),3)
        def good(args,*a,**kw):Path(args[-2]).write_text(json.dumps(self.good()))
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s,'binary',return_value=None),patch.object(s,'run_cmd',side_effect=good) as run:
            data,_=s.safe_mlx_transcribe(self.src,self.dest,self.wav,self.root,'small','dummy',self.job);self.assertEqual(run.call_count,2)
        self.assertEqual([x['start'] for x in data['segments']],[0,2,4])
    def test_helper_uses_real_tuple_and_no_context(self):
        fake=self.root/'mlx_whisper.py';fake.write_text('def transcribe(audio, **kw):\n assert kw["temperature"]==(0.0,0.2,0.4,0.6,0.8,1.0)\n assert kw["condition_on_previous_text"] is False\n assert kw["word_timestamps"] is False\n assert kw["fp16"] is False\n return {"segments":[{"start":0,"end":1,"text":"日本語"}]}\n')
        out=self.root/'out.json';env=dict(os.environ,PYTHONPATH=str(self.root));r=subprocess.run([sys.executable,str(Path(s.__file__).with_name('mlx_safe.py')),str(self.wav),'fake',str(out),'fp32'],env=env,capture_output=True,text=True)
        self.assertEqual(r.returncode,0,r.stderr);self.assertEqual(json.loads(out.read_text())['segments'][0]['text'],'日本語')
    def test_source_identity_invalidates_checkpoint(self):
        a,_=s.asr_checkpoint(self.src,self.dest,'small',5);self.src.write_bytes(b'new content');b,_=s.asr_checkpoint(self.src,self.dest,'small',5);self.assertNotEqual(a,b)

    def test_mac_auto_prefers_turbo_and_normalizes_legacy_model(self):
        cfg={'engine':'auto','whisper_model':'mlx-community/whisper-small-mlx','whisper_path':''}
        with patch.object(s,'MAC_APP',True),patch.object(s,'binary',side_effect=lambda n:'/fake/'+n),patch.object(s,'checkpoint_valid',return_value=True):
            self.assertEqual(s.resolve_engine(cfg),('mlx','/fake/mlx_whisper'))
            self.assertEqual(s.engine_model(cfg,'mlx'),s.TURBO_REPO)
            self.assertEqual(s.engine_model(cfg,'whisper'),'small')
        with patch.object(s,'MAC_APP',True),patch.object(s,'binary',side_effect=lambda n:'/fake/'+n),patch.object(s,'checkpoint_valid',return_value=False):
            self.assertEqual(s.resolve_engine(cfg),('mlx','/fake/mlx_whisper'))

    def test_standard_first_and_resume_without_mlx(self):
        calls=[]
        def fake(args,*a,**kw):
            calls.append(args)
            if len(calls)==2:raise s.Stopped()
            (self.root/'clip.json').write_text(json.dumps(self.good()))
        with patch.object(s,'checkpoint_valid',return_value=True),patch.object(s,'mlx_interpreter',side_effect=AssertionError('MLX must not run')),patch.object(s,'run_cmd',side_effect=fake):
            with self.assertRaises(s.Stopped):s.safe_mlx_transcribe(self.src,self.dest,self.wav,self.root,'small','standard-whisper',self.job,primary='whisper')
        def finish(args,*a,**kw):
            calls.append(args);(self.root/'clip.json').write_text(json.dumps(self.good()))
        with patch.object(s,'checkpoint_valid',return_value=True),patch.object(s,'mlx_interpreter',side_effect=AssertionError('MLX must not run')),patch.object(s,'run_cmd',side_effect=finish) as run:
            data,folder=s.safe_mlx_transcribe(self.src,self.dest,self.wav,self.root,'small','standard-whisper',self.job,primary='whisper')
        self.assertEqual(run.call_count,2)
        self.assertEqual([x['start'] for x in data['segments']],[0,2,4])
        self.assertTrue(all(a[0]=='standard-whisper' and '--device' in a and 'cpu' in a and '--model_dir' in a for a in calls))
        self.assertEqual(len(list(folder.glob('*.json'))),3)
        old,_=s.asr_checkpoint(self.src,self.dest,'small',5);self.assertNotEqual(old,folder)

    def test_standard_rejects_invalid_cache_without_running(self):
        with patch.object(s,'checkpoint_valid',return_value=False),patch.object(s,'run_cmd') as run:
            with self.assertRaisesRegex(RuntimeError,'缓存缺失或校验失败'):
                s.safe_mlx_transcribe(self.src,self.dest,self.wav,self.root,'small','standard-whisper',self.job,primary='whisper')
            run.assert_not_called()

if __name__=='__main__':unittest.main()
