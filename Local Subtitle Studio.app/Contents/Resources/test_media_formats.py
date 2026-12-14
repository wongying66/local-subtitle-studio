import shutil, subprocess, tempfile, unittest, wave
from pathlib import Path
from unittest.mock import patch
import studio as s
from test_studio import SRT, CFG

NEW = ('wmv','asf','rm','rmvb','flv','mpg','mpeg','m2ts','mts','vob','3gp','3g2')

class MediaFormats(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.p = Path(self.tmp.name)
        self.state = patch.object(s,'state_dir',return_value=self.p/'.state');self.state.start();s.STOP.clear()
    def tearDown(self):
        s.STOP.clear();self.state.stop();self.tmp.cleanup()
    def test_direct_selection_all_formats_case_insensitive(self):
        for ext in NEW:
            with self.subTest(ext=ext):
                p=self.p/('film_'+ext+'.'+ext.upper());p.touch()
                self.assertEqual(s.collect([str(p)]),[p])
    def test_recursive_scan_and_sidecar_deduplication(self):
        sub=self.p/'nested';sub.mkdir()
        paths=[]
        for ext in NEW:
            p=sub/('film_'+ext+'.'+ext);p.touch();paths.append(p)
            p.with_suffix('.ja.srt').write_text(SRT,encoding='utf8')
        (sub/'ignore.txt').touch();(sub/'.hidden.wmv').touch()
        self.assertEqual(s.collect([str(self.p)]),sorted(paths))
        self.assertEqual(s.collect_for_mode([str(self.p)],dict(CFG,task_mode='ja')),sorted(paths))
        self.assertEqual(s.collect_for_mode([str(self.p)],dict(CFG,task_mode='translate')),sorted(paths))
    def test_wmv_queue_and_subtitle_names(self):
        p=self.p/'sample 日本語.WMV';p.touch()
        q=s.make_queue([str(p)],dict(CFG,task_mode='ja'))
        self.assertEqual(q['tasks'][0]['ja'],str(p.with_suffix('.ja.srt')))
        self.assertEqual(q['tasks'][0]['zh'],str(p.with_suffix('.zh.srt')))
        self.assertEqual(s.read_pending('ja'),q)
    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg unavailable')
    def test_real_wmv_audio_extraction_and_mock_asr(self):
        p=self.p/'sample 日本語.WMV'; dest=p.with_suffix('.ja.srt')
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=c=black:s=64x64:r=10','-f','lavfi','-i','sine=frequency=440:sample_rate=44100','-t','2','-c:v','wmv2','-c:a','wmav2',str(p)],check=True,timeout=30)
        original=p.read_bytes()
        def fake_asr(src,dst,wav,temp,wm,exe,job):
            with wave.open(str(wav),'rb') as a:
                self.assertEqual(a.getnchannels(),1); self.assertEqual(a.getframerate(),16000);self.assertEqual(a.getsampwidth(),2)
                self.assertGreater(a.getnframes(),16000)
            return {'segments':[{'start':0.2,'end':1.2,'text':'こんにちは。'}]},None
        with patch.object(s,'resolve_engine',return_value=('mlx','mlx_whisper')),patch.object(s,'engine_model',return_value=s.TURBO_REPO),patch.object(s,'mlx_cached_model',return_value='/cached'),patch.object(s,'api',return_value={}),patch.object(s,'turbo_transcribe',side_effect=fake_asr):
            s.transcribe(p,dest,dict(CFG,task_mode='ja'),{})
        self.assertEqual(s.read_srt(dest)[0][0][2],'こんにちは。')
        self.assertEqual(p.read_bytes(),original)
