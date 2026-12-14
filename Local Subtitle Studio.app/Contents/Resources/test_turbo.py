import unittest, tempfile, json, sys, wave, os
from pathlib import Path
from unittest.mock import patch
import studio as s

class TurboTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.wav=self.root/'source.wav';self.src=self.root/'video.avi';self.src.touch();self.dest=self.root/'video.ja.srt'
        with wave.open(str(self.wav),'wb') as w:w.setparams((1,2,16000,0,'NONE','not compressed'));w.writeframes(b'\0\0'*16000*240)
        self.state=patch.object(s,'state_dir',return_value=self.root/'state');self.state.start();s.STOP.clear()
    def tearDown(self):self.state.stop();self.tmp.cleanup();s.STOP.clear()
    def good(self):return {'segments':[{'start':90,'end':92,'text':'何の準備?'},{'start':92,'end':94,'text':'旅の準備'}]}
    def bad(self):return {'segments':[{'start':i*30,'end':(i+1)*30,'text':'ご視聴ありがとうございました'} for i in range(3)]+self.good()['segments']}
    def test_cache_safetensors_symlink(self):
        root=self.root/'hub';p=root/'models--mlx-community--whisper-large-v3-turbo'/'snapshots'/'rev';p.mkdir(parents=True);(p/'config.json').touch();external=self.root/'weights';external.write_bytes(b'weight');(p/'weights.safetensors').symlink_to(external)
        with patch.dict(os.environ,{'HF_HUB_CACHE':str(root)}):self.assertEqual(s.mlx_cached_model(s.TURBO_REPO),str(p))
    def test_repeated_outro_not_normal_short_phrase(self):
        self.assertEqual(s.turbo_suspect_spans(self.bad()['segments']),[(0,90)])
        self.assertEqual(s.turbo_suspect_spans([{'start':0,'end':2,'text':'ご視聴ありがとうございました'}]),[])
    def test_speed_no_cpu_or_retry_and_resume(self):
        calls=[]
        def recognize(clip,out,retry=False):
            self.assertFalse(retry);calls.append(clip);return self.bad() if len(calls)==1 else self.good()
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s,'run_cmd',side_effect=AssertionError('no CPU')),patch.object(s.TurboSession,'recognize',side_effect=recognize):
            d,folder=s.turbo_transcribe(self.src,self.dest,self.wav,self.root,s.TURBO_REPO,'dummy',{})
        self.assertEqual(len(calls),2);self.assertEqual([x['start'] for x in d['segments']],[0,30,60,90,92,210,212]);self.assertEqual(d['repair_notes'][0]['end'],90)
        self.assertEqual(len(list(folder.glob('*.json'))),2)
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s.TurboSession,'recognize',side_effect=AssertionError('resume must not decode')):
            d2,_=s.turbo_transcribe(self.src,self.dest,self.wav,self.root,s.TURBO_REPO,'dummy',{})
        self.assertEqual(d,d2)
    def test_real_process_reuse_and_cli_parameters(self):
        (self.root/'mlx_whisper.py').write_text('count=0\ndef transcribe(audio, **kw):\n global count\n count+=1\n assert kw["condition_on_previous_text"] is False and kw["fp16"] is True and kw["word_timestamps"] is False\n assert kw["temperature"]==(0. if count<3 else (0.,.2,.4,.6,.8,1.))\n return {"segments":[{"start":0,"end":1,"text":str(count)}]}\n')
        with patch.dict(os.environ,{'PYTHONPATH':str(self.root)}):
            with s.TurboSession(sys.executable,'fake',{}) as session:
                p=self.root/'r.json';self.assertEqual(session.recognize(self.wav,p)['segments'][0]['text'],'1');pid=session.p.pid
                self.assertEqual(session.recognize(self.wav,p)['segments'][0]['text'],'2');self.assertEqual(session.p.pid,pid)
                self.assertEqual(session.recognize(self.wav,p,retry=True)['segments'][0]['text'],'3');proc=session.p
            self.assertIsNotNone(proc.poll())
    def test_stop_keeps_completed_chunk(self):
        def rec(*args,**kwargs):
            if hasattr(self,'once'):raise s.Stopped()
            self.once=True;return self.good()
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s.TurboSession,'recognize',side_effect=rec):
            with self.assertRaises(s.Stopped):s.turbo_transcribe(self.src,self.dest,self.wav,self.root,s.TURBO_REPO,'dummy',{})
        folder,_=s.asr_checkpoint(self.src,self.dest,s.TURBO_REPO,240.0,policy=s.TURBO_POLICY);self.assertTrue((folder/'00000.json').exists());self.assertFalse((folder/'00001.json').exists())
    def test_cpu_checkpoint_not_mixed(self):
        a,_=s.asr_checkpoint(self.src,self.dest,'standard-cpu:small',240);b,_=s.asr_checkpoint(self.src,self.dest,s.TURBO_REPO,240.0,policy=s.TURBO_POLICY);self.assertNotEqual(a,b)
    def test_unrepaired_span_saved_without_stopping(self):
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s.TurboSession,'recognize',side_effect=[self.bad(),{'segments':[]}]),patch.object(s,'run_cmd',side_effect=AssertionError('no CPU')):
            d,folder=s.turbo_transcribe(self.src,self.dest,self.wav,self.root,s.TURBO_REPO,'dummy',{})
        self.assertEqual(len(d['segments']),5);self.assertTrue((folder/'00001.json').exists());self.assertIn('未复核',d['repair_notes'][0]['status'])
    def test_bad_timestamps_do_not_stop(self):
        d={'segments':[{'start':119,'end':150,'text':'最後'},{'start':120,'end':130,'text':'範囲外'},{'start':1,'end':1,'text':'ゼロ'}]}
        valid,notes=s.turbo_speed_segments(d,120)
        self.assertEqual([(x['start'],x['end']) for x in valid],[(119,120)]);self.assertEqual(len(notes),3)
    def test_live_log_absolute_time_and_number(self):
        (self.root/'mlx_whisper.py').write_text('def transcribe(audio, **kw):\n assert kw["verbose"] is True\n print("[00:02.000 --> 00:04.000] 旅の準備",flush=True)\n return {"segments":[{"start":2,"end":4,"text":"旅の準備"}]}\n')
        with patch.dict(os.environ,{'PYTHONPATH':str(self.root)}),patch.object(s,'log') as logger:
            with s.TurboSession(sys.executable,'fake',{}) as session:
                session.offset=120;session.line_count=50;session.clip_length=120
                session.recognize(self.wav,self.root/'r.json');self.assertEqual(session.live_count,1)
            self.assertTrue(any('识别 #00051 [00:02:02,000 → 00:02:04,000] 旅の準備' in str(c) for c in logger.call_args_list))
if __name__=='__main__':unittest.main()
