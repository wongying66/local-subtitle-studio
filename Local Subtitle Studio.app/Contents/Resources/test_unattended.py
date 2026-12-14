import json, sys, tempfile, time, unittest, wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import studio as s
from test_studio import SRT, CFG

class UnattendedTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)
        self.state=patch.object(s,'state_dir',return_value=self.p/'state');self.state.start()
        self.mac=patch.object(s,'MAC_APP',True);self.mac.start();s.STOP.clear()
        self.cfg=dict(CFG,task_mode='ja',quality='fast')
    def tearDown(self):
        s.STOP.clear();self.mac.stop();self.state.stop();self.tmp.cleanup()
    def video(self,name):
        p=self.p/name;p.write_bytes(name.encode());return p
    def test_space_guard_reserve_and_estimate(self):
        with patch.object(s.shutil,'disk_usage',return_value=SimpleNamespace(free=s.DISK_RESERVE+100)):
            s.guard_space(self.p,100)
            with self.assertRaises(s.SpacePause):s.guard_space(self.p,101)
    def test_low_disk_pauses_entire_queue_and_resume(self):
        a,b=self.video('a.mp4'),self.video('b.mp4');q=s.make_queue([str(a),str(b)],self.cfg)
        with patch.object(s,'guard_job_space',side_effect=s.SpacePause('磁盘空间不足')),patch.object(s,'transcribe') as tr:
            s.worker([],self.cfg,q);tr.assert_not_called()
        self.assertEqual([j['stage'] for j in s.STATE['jobs']],['已暂停','未开始']);self.assertEqual([t['status'] for t in s.read_pending('ja')['tasks']],['paused','pending'])
        s.STOP.clear()
        with patch.object(s,'transcribe',side_effect=lambda p,ja,c,j:ja.write_text(SRT)):
            s.worker([],self.cfg,s.read_pending('ja'))
        self.assertEqual([j['stage'] for j in s.STATE['jobs']],['完成','完成']);self.assertIsNone(s.read_pending('ja'))
    def test_partial_recovery_does_not_block_following_file(self):
        a,b=self.video('a.mp4'),self.video('b.wmv');q=s.make_queue([str(a),str(b)],self.cfg)
        def transcribe(p,ja,c,j):
            ja.write_text(SRT)
            if p==a:s.update(j,audio_warning='音频损坏')
        with patch.object(s,'transcribe',side_effect=transcribe):s.worker([],self.cfg,q)
        self.assertEqual([j['stage'] for j in s.STATE['jobs']],['部分完成','完成']);self.assertIsNone(s.read_pending('ja'))
    def test_legacy_audio_report(self):
        ja=self.p/'a.ja.srt';ja.write_text(SRT);ja.with_suffix('.asr.json').write_text(json.dumps({'repair_notes':[{'status':'音轨解码异常；已容错提取'}]}))
        self.assertTrue(s.inherited_audio_warning(ja))
        ja.with_suffix('.asr.json').write_text(json.dumps({'repair_notes':[{'status':'疑似重复幻觉；原文保留，未复核'}]}))
        self.assertIsNone(s.inherited_audio_warning(ja))
    def test_turbo_stall_restarts_same_model_and_preserves_checkpoint(self):
        src=self.video('a.mp4');dest=self.p/'a.ja.srt';wav=self.p/'speech.wav'
        with wave.open(str(wav),'wb') as f:f.setparams((1,2,16000,0,'NONE',''));f.writeframes(bytes(240*32000))
        valid={'segments':[{'start':1,'end':2,'text':'日本語'}]}
        with patch.object(s,'mlx_interpreter',return_value=sys.executable),patch.object(s,'mlx_cached_model',return_value='fake'),patch.object(s.TurboSession,'recognize',side_effect=[valid,s.ProcessStalled('timeout'),valid]) as recognize,patch.object(s.TurboSession,'close') as close:
            data,folder=s.turbo_transcribe(src,dest,wav,self.p,s.TURBO_REPO,'dummy',{})
        self.assertEqual(recognize.call_count,3);self.assertEqual(close.call_count,2);self.assertEqual([x['start'] for x in data['segments']],[1,121]);self.assertEqual(len(list(folder.glob('*.json'))),2)
    def test_real_child_timeout(self):
        (self.p/'mlx_whisper.py').write_text('import time\ndef transcribe(*a,**kw):\n time.sleep(30)\n')
        import os
        start=time.monotonic()
        with patch.dict(os.environ,{'PYTHONPATH':str(self.p)}),patch.object(s,'TURBO_TIMEOUT',.3):
            with s.TurboSession(sys.executable,'fake',{}) as session:
                with self.assertRaises(s.ProcessStalled):session.recognize(self.p/'dummy.wav',self.p/'result.json')
                proc=session.p
        self.assertIsNotNone(proc.poll());self.assertLess(time.monotonic()-start,10)
if __name__=='__main__':unittest.main()
