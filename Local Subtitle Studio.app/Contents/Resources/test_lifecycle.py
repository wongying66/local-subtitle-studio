import json,os,subprocess,sys,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
import launcher as l
import studio as s

@unittest.skipUnless(os.name=='posix','POSIX process groups')
class LifecycleTests(unittest.TestCase):
    def test_close_idle_server(self):
        with tempfile.TemporaryDirectory() as t:
            sess=Path(t)/'session.json'
            p=subprocess.Popen([sys.executable,str(Path(s.__file__))],env=dict(os.environ,HOME=t,LSS_MAC_APP='1',LSS_NATIVE_WINDOW='1',LSS_SESSION_FILE=str(sess)),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
            try:
                for _ in range(100):
                    if sess.exists():break
                    time.sleep(.05)
                d=json.loads(sess.read_text());self.assertFalse(l.request(d,'/status')['busy'])
                l.shutdown_server(p,d)
                self.assertEqual(p.poll(),0);self.assertFalse(sess.exists())
            finally:
                if p.poll() is None:l.shutdown_server(p,None)
    def test_force_close_owned_process_group(self):
        p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],start_new_session=True)
        try:
            l.shutdown_server(p,None,grace=0)
            self.assertIsNotNone(p.poll())
        finally:
            if p.poll() is None:p.kill();p.wait()
    def test_native_bridge_html_and_exit_notice(self):
        self.assertIn("post('/choose'",s.HTML)
        self.assertNotIn('messageHandlers.studio.postMessage',s.HTML)
        js=Path(s.__file__).with_name('window.js').read_text()
        self.assertNotIn('protocols:',js)
        self.assertIn("types:['void',['id']]",js)
        self.assertIn('app.terminate(null)',js)
        self.assertIn('关闭应用窗口将停止任务',s.HTML)
        self.assertNotIn('关闭网页不会停止任务',s.HTML)
        self.assertIn('中文',s.HTML)
if __name__=='__main__':unittest.main()
