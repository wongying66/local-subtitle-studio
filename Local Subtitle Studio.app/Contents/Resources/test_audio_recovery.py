import json, shutil, subprocess, tempfile, unittest, wave
from pathlib import Path
from unittest.mock import patch
import studio as s

FF=shutil.which('ffmpeg'); PROBE=shutil.which('ffprobe')

class AudioRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.p=Path(self.tmp.name); self.src=self.p/'sample.mp4';self.src.touch();self.wav=self.p/'speech.wav';s.STOP.clear()
    def tearDown(self):
        s.STOP.clear();self.tmp.cleanup()
    def pcm(self,signal=True):
        with wave.open(str(self.wav),'wb') as f:
            f.setnchannels(1);f.setsampwidth(2);f.setframerate(16000);f.writeframes((b'\x01\x00' if signal else b'\x00\x00')*16000)
    def test_clean_no_retry(self):
        def run(*a,**k):self.pcm();return {'audio_errors':0}
        with patch.object(s,'audio_track',return_value='0:a:0'),patch.object(s,'run_cmd',side_effect=run) as r:
            self.assertEqual(s.extract_audio(self.src,self.wav,'ffmpeg',{},1),[]);self.assertEqual(r.call_count,1)
    def test_decode_failure_retries_once_and_notes(self):
        def run(args,*a,**k):
            if '-err_detect' not in args:raise s.CommandFailure('ffmpeg',234,'invalid data',True)
            self.assertIn('aresample=16000:async=1:first_pts=0',args);self.pcm();return {'audio_errors':4}
        job={}
        with patch.object(s,'audio_track',return_value='0:a:0'),patch.object(s,'run_cmd',side_effect=run) as r:
            notes=s.extract_audio(self.src,self.wav,'ffmpeg',job,6);self.assertEqual(r.call_count,2)
        self.assertEqual(notes[0]['uncovered_tail_seconds'],5);self.assertTrue(job['audio_recovery'])
    def test_decode_errors_even_on_success_trigger_retry(self):
        def run(*a,**k):self.pcm();return {'audio_errors':1}
        with patch.object(s,'audio_track',return_value='0:a:0'),patch.object(s,'run_cmd',side_effect=run) as r:
            self.assertTrue(s.extract_audio(self.src,self.wav,'ffmpeg',{},1));self.assertEqual(r.call_count,2)
    def test_unrelated_failure_not_retried(self):
        with patch.object(s,'audio_track',return_value='0:a:0'),patch.object(s,'run_cmd',side_effect=s.CommandFailure('ffmpeg',1,'disk full',False)) as r:
            with self.assertRaises(s.CommandFailure):s.extract_audio(self.src,self.wav,'ffmpeg',{},1)
            self.assertEqual(r.call_count,1)
    def test_empty_or_silent_recovery_rejected(self):
        def run(*a,**k):self.pcm(False);return {'audio_errors':1}
        with patch.object(s,'audio_track',return_value='0:a:0'),patch.object(s,'run_cmd',side_effect=run):
            with self.assertRaisesRegex(RuntimeError,'只有静音'):s.extract_audio(self.src,self.wav,'ffmpeg',{},1)
    def test_pause_does_not_retry(self):
        with patch.object(s,'audio_track',return_value='0:a:0'),patch.object(s,'run_cmd',side_effect=s.Stopped()) as r:
            with self.assertRaises(s.Stopped):s.extract_audio(self.src,self.wav,'ffmpeg',{},1)
            self.assertEqual(r.call_count,1)
    @unittest.skipUnless(FF and PROBE,'FFmpeg unavailable')
    def test_real_aac_corruption_recovery(self):
        subprocess.run([FF,'-y','-v','error','-f','lavfi','-i','sine=frequency=440:sample_rate=44100','-t','4','-c:a','aac',str(self.src)],check=True)
        packets=json.loads(subprocess.check_output([PROBE,'-v','error','-select_streams','a','-show_packets','-of','json',str(self.src)]))['packets']
        data=bytearray(self.src.read_bytes())
        for packet in packets[35:65]:
            a=int(packet['pos']);n=int(packet['size']);data[a:a+n]=b'\xff'*n
        self.src.write_bytes(data);before=self.src.read_bytes();job={}
        notes=s.extract_audio(self.src,self.wav,FF,job,4)
        self.assertTrue(job['audio_recovery']);self.assertTrue(notes);self.assertEqual(self.src.read_bytes(),before)
        self.assertGreater(s.validate_extracted_audio(self.wav,True),3.8)
    @unittest.skipUnless(FF and PROBE,'FFmpeg unavailable')
    def test_real_timestamp_gap_is_silence_not_shift(self):
        src=self.p/'gap.mkv'
        subprocess.run([FF,'-v','error','-f','lavfi','-i','sine=frequency=440:sample_rate=16000','-t','4','-af',"aselect='not(between(t,1,2))'",'-c:a','pcm_s16le',str(src)],check=True)
        real=s.run_cmd
        def run(args,*a,**kw):
            if '-err_detect' not in args:return {'audio_errors':1}
            return real(args,*a,**kw)
        with patch.object(s,'run_cmd',side_effect=run):s.extract_audio(src,self.wav,FF,{},4)
        with wave.open(str(self.wav),'rb') as f:
            self.assertGreater(f.getnframes(),3.8*16000);f.setpos(24000);self.assertEqual(f.readframes(4000),bytes(8000));f.setpos(40000);self.assertNotEqual(f.readframes(4000),bytes(8000))

    def test_drop_options_new_and_old(self):
        for help_text,expected in [(b'  -drop_changed[:stream_specifier] boolean', ['-drop_changed:a','1']), (b'     drop_changed   .D.VA....P Drop frames', ['-flags:a','+drop_changed']), (b'no such option',[])]:
            with patch.object(s.subprocess,'check_output',return_value=help_text):self.assertEqual(s.audio_drop_options('ffmpeg'),expected)

    def test_filter_failure_is_audio_error(self):
        self.assertTrue(s.AUDIO_DECODE_ERROR.search('Error reinitializing filters!'))

    def test_segmented_middle_failure_preserves_later_position(self):
        def run(args,*a,**kw):
            if '-ss' not in args:raise s.CommandFailure('ffmpeg',234,'Error reinitializing filters!',True)
            start=float(args[args.index('-ss')+1]);target=Path(args[-1]);self.assertIn('+drop_changed',args)
            if start==1:raise s.CommandFailure('ffmpeg',234,'invalid data',True)
            with wave.open(str(target),'wb') as f:
                f.setnchannels(1);f.setsampwidth(2);f.setframerate(16000);f.writeframes((b'\x01\x00' if start==0 else b'\x02\x00')*16000)
            return {'audio_errors':0}
        with patch.object(s,'audio_track',return_value='0:a:0'),patch.object(s,'audio_drop_options',return_value=['-flags:a','+drop_changed']),patch.object(s,'run_cmd',side_effect=run),patch.object(s,'state_dir',return_value=self.p),patch.object(s,'AUDIO_RECOVERY_CHUNK',1):
            notes=s.extract_audio(self.src,self.wav,'ffmpeg',{},3)
        self.assertEqual((notes[1]['start'],notes[1]['end']),(1,2))
        with wave.open(str(self.wav),'rb') as f:
            self.assertEqual(f.readframes(16000),b'\x01\x00'*16000);self.assertEqual(f.readframes(16000),bytes(32000));self.assertEqual(f.readframes(16000),b'\x02\x00'*16000)
        self.assertTrue(list((self.p/'Audio Recovery Logs').glob('*.log')))

    def test_segmented_does_not_mask_disk_failure(self):
        with patch.object(s,'run_cmd',side_effect=s.CommandFailure('ffmpeg',1,'disk full',False)),patch.object(s,'AUDIO_RECOVERY_CHUNK',1):
            with self.assertRaises(s.CommandFailure):s.recover_audio_chunks(self.src,self.wav,'ffmpeg',{},3,['ffmpeg'],[],[])

    @unittest.skipUnless(FF and PROBE,'FFmpeg unavailable')
    def test_real_segmented_seek_keeps_gap_position(self):
        src=self.p/'seek_gap.mkv'
        subprocess.run([FF,'-v','error','-f','lavfi','-i','sine=frequency=440:sample_rate=16000','-t','6','-af',"aselect='not(between(t,2,4))'",'-c:a','pcm_s16le',str(src)],check=True)
        with patch.object(s,'AUDIO_RECOVERY_CHUNK',2),patch.object(s,'state_dir',return_value=self.p):
            actual,notes=s.recover_audio_chunks(src,self.wav,FF,{},6,[FF,'-nostdin','-v','error','-progress','pipe:1','-nostats'],['-map','0:a:0','-vn','-ac','1','-ar','16000','-c:a','pcm_s16le'],s.audio_drop_options(FF))
        self.assertGreater(actual,5.8)
        with wave.open(str(self.wav),'rb') as f:
            for second,expect in [(1,True),(3,False),(5,True)]:
                f.setpos(second*16000);self.assertEqual(bool(f.readframes(4000).strip(b'\0')),expect)
