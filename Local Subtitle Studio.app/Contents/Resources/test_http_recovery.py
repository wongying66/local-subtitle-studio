import io,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
import studio as s

class HTTPRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.addCleanup(s.STOP.clear);s.STOP.clear()
        self.src=Path(self.tmp.name)/'film.ja.srt';self.dst=Path(self.tmp.name)/'film.zh.srt';self.model='translategemma:4b'
        self.rows=[(str(i),f'00:00:00,000 --> 00:00:01,000',f'日本語{i}') for i in range(1,325)]
        self.src.write_text(s.render(self.rows,[r[2] for r in self.rows]),encoding='utf8')
        self.cache=self.dst.with_name('.'+self.dst.name+'.translategemma_4b.v22.progress.json')
        self.old=[f'旧译{i}' for i in range(1,313)]
        self.cache.write_text(json.dumps({'sha256':s.read_srt(self.src)[1],'model':self.model,'translations':self.old}),encoding='utf8')
        self.err=lambda:s.OllamaHTTPError(500,'test runner error')
    def run_translate(self):
        s.translate(self.src,self.dst,self.model,6,{},review_enabled=False,speed_first=True)
    def test_error_response_body(self):
        e=HTTPError('http://127.0.0.1:11434/api/chat',500,'Internal Server Error',{},io.BytesIO(b'{"error":"specific runner error"}'))
        with patch.object(s.OPENER,'open',side_effect=e):
            with self.assertRaisesRegex(s.OllamaHTTPError,'500: specific runner error') as cm:s.api('/api/chat',{})
        self.assertEqual(cm.exception.code,500)
    def test_repeated_group_failure_resume_and_continue(self):
        calls=[]
        def fake(model,texts,strict):
            self.assertEqual(model,self.model);self.assertFalse(strict);calls.append(texts)
            if texts[0]=='日本語313' and len(texts)==6:raise self.err()
            if texts==['日本語314']:raise self.err()
            return ['新译'+t[3:] for t in texts]
        with patch.object(s,'translate_batch',side_effect=fake),patch.object(s,'log') as logger:self.run_translate()
        out=s.read_srt(self.dst)[0];self.assertEqual([r[2] for r in out[:312]],self.old)
        self.assertEqual(out[313][2],s.PENDING_ZH);self.assertEqual(len(out),324)
        self.assertEqual(calls.count(['日本語314']),2);self.assertEqual(len(calls[-1]),6)
        self.assertTrue(any('test runner error' in str(c) for c in logger.call_args_list));self.assertFalse(self.cache.exists())
    def test_single_transient_failure_recovers(self):
        vals=[self.err(),self.err(),['新译313']]+[['新译'+str(i)] for i in range(314,319)]+[['新译'+str(i) for i in range(319,325)]]
        with patch.object(s,'translate_batch',side_effect=vals) as batch:self.run_translate()
        self.assertEqual(batch.call_count,9);self.assertNotIn(s.PENDING_ZH,[r[2] for r in s.read_srt(self.dst)[0]])
    def test_persistent_service_error_pauses(self):
        with patch.object(s,'translate_batch',side_effect=self.err()) as batch:
            with self.assertRaises(s.Stopped):self.run_translate()
        self.assertEqual(batch.call_count,7);self.assertTrue(s.STOP.is_set());self.assertFalse(self.dst.exists())
        c=json.loads(self.cache.read_text());self.assertEqual(c['translations'][:312],self.old);self.assertEqual(c['translations'][312:],[s.PENDING_ZH]*2)
        self.assertEqual(len(c['rescue_events']),2)
    def test_nonrecoverable_http_preserves_progress(self):
        with patch.object(s,'translate_batch',side_effect=s.OllamaHTTPError(404,'model missing')) as batch:
            with self.assertRaises(s.OllamaHTTPError):self.run_translate()
        self.assertEqual(batch.call_count,1);self.assertEqual(json.loads(self.cache.read_text())['translations'],self.old)
