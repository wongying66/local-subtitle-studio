import unittest, tempfile, json, os, subprocess, sys, time, urllib.request
from pathlib import Path
from unittest.mock import patch
import studio as s

class MacTests(unittest.TestCase):
    def test_mac_4b_only_and_review_opt_in(self):
        with patch.object(s,'MAC_APP',True),patch.object(s,'binary',return_value=None),patch.object(s,'api',return_value={'models':[{'name':'translategemma:12b'}]}):
            with self.assertRaisesRegex(ValueError,'下载 4B'):s.model_config({'quality':'auto'})
        with patch.object(s,'MAC_APP',True),patch.object(s,'binary',return_value=None),patch.object(s,'api',return_value={'models':[{'name':m} for m in ('translategemma:12b','translategemma:4b','qwen2.5:3b')]}):
            c=s.model_config({'quality':'auto'});self.assertEqual(c['model'],'translategemma:4b');self.assertFalse(c['review_enabled']);self.assertEqual(c['review_model'],'qwen2.5:3b');self.assertFalse(c['apply_review'])
            c=s.model_config({'quality':'high','review_suggestions':True});self.assertTrue(c['review_enabled']);self.assertEqual(c['model'],'translategemma:4b');self.assertFalse(c['apply_review'])
    def test_pull_progress(self):
        class Stream:
            def __enter__(self):return iter([b'{"status":"pulling","total":100,"completed":50}',b'{"status":"success"}'])
            def __exit__(self,*a):pass
        s.STOP.clear()
        with patch.object(s.OPENER,'open',return_value=Stream()):s.pull_4b()
        self.assertEqual(s.STATE['jobs'][0]['stage'],'完成');self.assertFalse(s.STATE['busy'])
    def test_review_suggestions_preserve_translation(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);a=p/'a.ja.srt';b=p/'a.zh.srt';a.write_text('1\n00:00:01,000 --> 00:00:02,000\n私は元気です。\n',encoding='utf-8');job={};s.STOP.clear()
            with patch.object(s,'ask',return_value='我很好。'),patch.object(s,'review_batch',return_value=['我不好。']),patch.object(s,'api',return_value={}):s.translate(a,b,'translategemma:4b',6,job,'qwen2.5:3b',True,True,False)
            self.assertEqual(s.read_srt(b)[0][0][2],'我很好。');self.assertTrue(job['audit']['suggestions_only']);self.assertEqual(job['audit']['changed'][0]['after'],'我不好。')
    def test_server_session_and_quit(self):
        with tempfile.TemporaryDirectory() as t:
            sess=Path(t)/'session.json';env=dict(os.environ,LSS_MAC_APP='1',LSS_SESSION_FILE=str(sess),HOME=t)
            p=subprocess.Popen([sys.executable,str(Path(s.__file__))],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                for _ in range(100):
                    if sess.exists():break
                    if p.poll() is not None: self.fail('server exited early')
                    time.sleep(.05)
                d=json.loads(sess.read_text());op=urllib.request.build_opener(urllib.request.ProxyHandler({}));url=d['url'];h={'X-Studio-Token':d['token'],'Content-Type':'application/json'}
                with op.open(url,timeout=3) as r:self.assertIn('下载 4B 翻译模型',r.read().decode())
                with op.open(urllib.request.Request(url+'/status',headers=h),timeout=3) as r:self.assertFalse(json.load(r)['busy'])
                with op.open(urllib.request.Request(url+'/quit',data=b'{}',headers=h),timeout=3) as r:self.assertTrue(json.load(r)['ok'])
                self.assertEqual(p.wait(timeout=5),0);self.assertFalse(sess.exists())
            finally:
                if p.poll() is None:p.terminate();p.wait(timeout=5)
if __name__=='__main__':unittest.main()
