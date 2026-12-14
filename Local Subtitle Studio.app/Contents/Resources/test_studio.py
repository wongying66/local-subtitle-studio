import json, tempfile, unittest, sys, threading, time
from pathlib import Path
from unittest.mock import patch
import studio as s

SRT='1\n00:00:01,000 --> 00:00:03,000\nこんにちは。\n\n2\n00:00:04,000 --> 00:00:06,000\nありがとう。\n\n3\n00:00:07,000 --> 00:00:09,000\nまたね。\n'
CFG={'model':'translategemma:12b','engine':'auto','whisper_path':'','whisper_model':'','output':'','batch':2,'reuse_plain':False}
class Tests(unittest.TestCase):
    def setUp(self): self.t=tempfile.TemporaryDirectory();self.p=Path(self.t.name);s.STOP.clear()
    def tearDown(self): s.STOP.clear();self.t.cleanup()
    def test_batch_and_timecode(self):
        src=self.p/'movie.ja.srt';src.write_text(SRT,encoding="utf-8");dest=self.p/'movie.zh.srt';job={}
        def ask(model,text): return '[[1]] 你好。\n[[2]] 谢谢。' if text.startswith('[[') else '再见。'
        with patch.object(s,'ask',side_effect=ask): s.translate(src,dest,CFG['model'],2,job)
        a,_=s.read_srt(src);b,_=s.read_srt(dest)
        self.assertEqual([r[:2] for r in a],[r[:2] for r in b]);self.assertEqual([r[2] for r in b],['你好。','谢谢。','再见。']);self.assertEqual(job['done'],3)
    def test_resume_fallback(self):
        src=self.p/'movie.ja.srt';src.write_text(SRT,encoding="utf-8");dest=self.p/'movie.zh.srt'
        def bad(model,text):
            if text.startswith('[['):return '错误格式'
            if text=='ありがとう。':raise s.Stopped()
            return '你好。'
        with patch.object(s,'ask',side_effect=bad):
            with self.assertRaises(s.Stopped):s.translate(src,dest,CFG['model'],2,{})
        self.assertFalse(dest.exists());cache=list(self.p.glob('.*.progress.json'))[0];self.assertEqual(len(json.loads(cache.read_text(encoding="utf-8"))['translations']),1)
        with patch.object(s,'ask',return_value='[[1]] 谢谢。\n[[2]] 再见。') as ask:s.translate(src,dest,CFG['model'],2,{})
        self.assertEqual(ask.call_count,2);self.assertFalse(cache.exists());self.assertIn('你好。',dest.read_text(encoding="utf-8"))
    def test_pipeline_and_skip(self):
        video=self.p/'film.mp4';video.write_bytes(b'dummy');other=self.p/'another.srt';other.write_text(SRT,encoding="utf-8")
        def transcribe(src,dest,cfg,job):s.atomic(dest,SRT)
        with patch.object(s,'api',return_value={'models':[{'name':CFG['model']}]}),patch.object(s,'transcribe',side_effect=transcribe) as tr,patch.object(s,'translate_batch',side_effect=lambda m,ts:['测试译文']*len(ts)):
            s.worker([str(self.p)],CFG);self.assertEqual(tr.call_count,1);self.assertTrue((self.p/'film.zh.srt').exists());self.assertTrue((self.p/'another.zh.srt').exists());self.assertEqual([j['stage'] for j in s.STATE['jobs']],['完成','完成']);s.worker([str(self.p)],CFG);self.assertEqual(tr.call_count,1);self.assertEqual(len(s.STATE['jobs']),2);self.assertTrue(all(j['stage']=='已存在，跳过' for j in s.STATE['jobs']))
    def test_choose_japanese_srt(self):
        v=self.p/'film.mp4';v.touch();(self.p/'film.ja.srt').write_text(SRT,encoding="utf-8");(self.p/'film.zh.srt').write_text(SRT,encoding="utf-8");self.assertEqual(s.collect([str(self.p)]),[v])
    def test_existing_output_not_overwritten(self):
        a=self.p/'film.srt';a.write_text(SRT,encoding="utf-8");b=self.p/'film.zh.srt';b.write_text(SRT,encoding="utf-8")
        with patch.object(s,'api',return_value={'models':[{'name':CFG['model']}]}),patch.object(s,'translate') as tr:s.worker([str(a)],CFG);tr.assert_not_called();self.assertEqual(b.read_text(encoding="utf-8"),SRT)
    def test_bad_characters_retried(self):
        src=self.p/'movie.ja.srt';src.write_text(SRT,encoding='utf-8');dest=self.p/'movie.zh.srt'
        def answer(model,text):
            if text.startswith('[['):return '[[1]] 你好 친구。'
            mapping={'こんにちは。':'你好。','ありがとう。':'谢谢。','またね。':'再见。'}
            return mapping[text]
        with patch.object(s,'ask',side_effect=answer):s.translate(src,dest,CFG['model'],2,{})
        self.assertEqual([r[2] for r in s.read_srt(dest)[0]],['你好。','谢谢。','再见。'])
    def test_both_subtitles_and_plain_reuse(self):
        video=self.p/'film.mp4';video.touch();plain=self.p/'film.srt';plain.write_text(SRT,encoding='utf-8')
        cfg=dict(CFG,reuse_plain=True)
        with patch.object(s,'api',return_value={'models':[{'name':CFG['model']}]}),patch.object(s,'transcribe') as tr,patch.object(s,'translate_batch',side_effect=lambda m,ts:['测试译文']*len(ts)):
            s.worker([str(video)],cfg);tr.assert_not_called()
        self.assertTrue((self.p/'film.ja.srt').exists());self.assertTrue((self.p/'film.zh.srt').exists())
        self.assertEqual(s.read_srt(plain)[0],s.read_srt(self.p/'film.ja.srt')[0])
    def test_auto_config(self):
        with patch.object(s,'api',return_value={'models':[{'name':'translategemma:4b'}]}),patch.object(s,'binary',return_value=None):
            cfg=s.model_config({'quality':'auto'});self.assertEqual(cfg['model'],'translategemma:4b');self.assertEqual(cfg['whisper_model'],'small');self.assertTrue(cfg['reuse_plain'])
    def test_invalid_translation_marked_and_finished(self):
        src=self.p/'movie.ja.srt';src.write_text(SRT,encoding='utf-8');dest=self.p/'movie.zh.srt'
        with patch.object(s,'ask',return_value='친구'):
            job={};s.translate(src,dest,CFG['model'],1,job)
        self.assertEqual([r[2] for r in s.read_srt(dest)[0]],[s.PENDING_ZH]*3)
        self.assertEqual(len(job['audit']['rescue_events']),3)
        s.finalize_outputs(src,dest,job,CFG['model']);self.assertTrue(any('未能译出' in f['reason'] for f in json.loads(Path(job['report_output']).read_text())['flags']))
    def test_resume_old_cache_and_continue_bad_cue(self):
        src=self.write_fixture();dest=self.p/'fixture.zh.srt';rows,digest=s.read_srt(src)
        cache=self.p/'.fixture.zh.srt.translategemma_12b.v22.progress.json'
        s.atomic(cache,json.dumps({'sha256':digest,'model':CFG['model'],'translations':['已有译文']}))
        def mock(m,t):
            if t=='またね。':return '再见。'
            return '친구'
        job={}
        with patch.object(s,'ask',side_effect=mock):s.translate(src,dest,CFG['model'],1,job)
        self.assertEqual([r[2] for r in s.read_srt(dest)[0]],['已有译文',s.PENDING_ZH,'再见。'])
        self.assertEqual([r[:2] for r in s.read_srt(dest)[0]],[r[:2] for r in rows]);self.assertFalse(cache.exists())
    def test_backup_model_translation(self):
        src=self.write_fixture();dest=self.p/'fixture.zh.srt';job={}
        with patch.object(s,'ask',return_value='친구'),patch.object(s,'rescue_translation',return_value='备用译文') as rescue,patch.object(s,'api',return_value={}):
            s.translate(src,dest,CFG['model'],1,job,'qwen2.5:7b')
        self.assertEqual(rescue.call_count,3);self.assertEqual([r[2] for r in s.read_srt(dest)[0]],['备用译文']*3)
        self.assertTrue(all('备用' in e['status'] for e in job['audit']['rescue_events']))
    def test_live_whisper_progress(self):
        job={'stage':'Whisper 日语识别'}; seen=[];errors=[]
        code="import sys,time; print(' 30%| test | 30/100 [00:01<00:02, 30frames/s]',flush=True); time.sleep(1.2);print('100%| test | 100/100 [00:03<00:00, 30frames/s]',flush=True)"
        def go():
            try:s.run_cmd([sys.executable,'-u','-c',code],job,'whisper',10)
            except Exception as e:errors.append(e)
        t=threading.Thread(target=go);t.start();until=time.monotonic()+1
        while time.monotonic()<until:
            if job.get('percent')==30:seen.append(t.is_alive());break
            time.sleep(.025)
        t.join(4);self.assertFalse(t.is_alive());self.assertFalse(errors);self.assertEqual(seen,[True]);self.assertEqual(job['percent'],100);self.assertIsNone(job['pid'])
    def test_download_and_recognition_progress_cr(self):
        job={'stage':'Whisper 日语识别'}
        code="import sys;sys.stderr.write('25%| x | 25M/100M [00:01<00:03, 5MiB/s]\\r100%| x | 100/100 [00:01<00:00, 100frames/s]\\r');sys.stderr.flush()"
        with patch.object(s,'log') as lg:s.run_cmd([sys.executable,'-u','-c',code],job,'whisper',20)
        self.assertEqual(job['stage'],'Whisper 日语识别');self.assertTrue(any('下载/校验模型' in c.args[0] for c in lg.call_args_list));self.assertTrue(any('语音识别' in c.args[0] for c in lg.call_args_list))
    def test_ffmpeg_progress(self):
        job={};code="print('out_time=00:00:05.000000');print('progress=continue');print('out_time=00:00:10.000000');print('progress=end')"
        with patch.object(s,'log') as lg:s.run_cmd([sys.executable,'-u','-c',code],job,'ffmpeg',10)
        self.assertTrue(any('5.0 / 10.0 秒' in c.args[0] for c in lg.call_args_list));self.assertEqual(job['percent'],100)
    def test_child_error_is_visible(self):
        job={};code="import sys; print('test failure detail',flush=True);sys.exit(2)"
        with self.assertRaisesRegex(RuntimeError,'test failure detail'):s.run_cmd([sys.executable,'-u','-c',code],job)
        self.assertIsNone(job['pid'])
    def test_pause_terminates_child(self):
        job={};timer=threading.Timer(.3,s.STOP.set);timer.start()
        try:
            with self.assertRaises(s.Stopped):s.run_cmd([sys.executable,'-u','-c','import time;time.sleep(10)'],job)
        finally:timer.cancel()
        self.assertIsNone(job['pid'])
    def test_overlap_selects_central_lines(self):
        rows=[(str(i),'00:00:00,000 --> 00:00:01,000',str(i)) for i in range(1,11)]
        with patch.object(s,'translate_batch',side_effect=lambda m,ts:['译'+t for t in ts]) as tr:
            self.assertEqual(s.translate_context('test',rows,4,3),['译5','译6','译7'])
            self.assertEqual(tr.call_args.args[1],['3','4','5','6','7','8','9'])
    def test_word_timestamps_split_no_lost_text(self):
        data={'segments':[{'start':0,'end':12,'text':'こんにちは。ありがとう。','avg_logprob':-1.3,'words':[{'start':0,'end':2,'word':'こんにちは。'},{'start':9,'end':12,'word':'ありがとう。'}]}]}
        rows,flags=s.segments_to_rows(data)
        self.assertEqual([x[2] for x in rows],['こんにちは。','ありがとう。']);self.assertEqual(rows[1][1],'00:00:09,000 --> 00:00:12,000');self.assertEqual(len(flags),2)
    def test_missing_word_timestamps_keep_segment(self):
        rows,flags=s.segments_to_rows({'segments':[{'start':0,'end':28,'text':'テスト'}]})
        self.assertEqual(len(rows),1);self.assertIn('超过7秒',flags[0]['reason'])
    def test_review_validates_id_and_text(self):
        rows,_=s.read_srt(self.write_fixture())
        with patch.object(s,'api',return_value={'message':{'content':json.dumps({'corrections':[{'id':2,'text':'非常感谢。'}]})}}):
            self.assertEqual(s.review_batch('qwen',rows,['你好。','谢了。','再见。']),['你好。','非常感谢。','再见。'])
        with patch.object(s,'api',return_value={'message':{'content':'{"corrections":[{"id":99,"text":"错"}]}'}}):
            with self.assertRaises(ValueError):s.review_batch('qwen',rows,['你好。','谢了。','再见。'])
    def write_fixture(self):
        p=self.p/'fixture.ja.srt';p.write_text(SRT,encoding='utf-8');return p
    def test_finalize_bilingual_and_report(self):
        ja=self.write_fixture();zh=self.p/'fixture.zh.srt';rows,_=s.read_srt(ja);s.atomic(zh,s.render(rows,['你好。','谢谢。','再见。']));job={}
        s.finalize_outputs(ja,zh,job,'mock');self.assertTrue(Path(job['dual_output']).is_file());self.assertEqual(len(s.read_srt(Path(job['dual_output']))[0]),3);self.assertTrue(json.loads(Path(job['report_output']).read_text())['format_pass'])
        self.assertNotEqual(s.new_translation_path(zh),zh)
    def test_chinese_first_and_old_dual_preserved(self):
        ja=self.write_fixture();zh=self.p/'fixture.zh.srt';rows,_=s.read_srt(ja)
        s.atomic(zh,s.render(rows,['你好。','谢谢。','再见。']))
        old=self.p/'fixture.zh.bilingual.srt';old_text=s.render(rows,[r[2]+'\n'+t for r,t in zip(rows,['你好。','谢谢。','再见。'])]);s.atomic(old,old_text)
        job={};s.finalize_outputs(ja,zh,job,'mock');new=Path(job['dual_output'])
        self.assertNotEqual(new,old);self.assertEqual(old.read_text(encoding='utf-8'),old_text)
        dual,_=s.read_srt(new);self.assertEqual(dual[0][2],'你好。\nこんにちは。');self.assertEqual([r[:2] for r in dual],[r[:2] for r in rows])
        s.finalize_outputs(ja,zh,job,'mock');self.assertEqual(Path(job['dual_output']),new)
    def test_preview_uses_same_order(self):
        rows,_=s.read_srt(self.write_fixture());cn=[(r[0],r[1],'你好。') for r in rows]
        self.assertEqual(s.bilingual_rows(rows,cn)[0],'你好。\nこんにちは。')
        self.assertIn('r.bilingual.replace',s.HTML);self.assertIn("add(box,'strong',r.zh);add(box,'p',r.ja);",s.HTML)
    def test_retranslate_preserves_original(self):
        ja=self.write_fixture();zh=self.p/'fixture.zh.srt';s.atomic(zh,SRT);cfg=dict(CFG,retranslate=True)
        with patch.object(s,'api',return_value={'models':[{'name':CFG['model']}]}),patch.object(s,'translate_batch',side_effect=lambda m,ts:['测试译文']*len(ts)):
            s.worker([str(ja)],cfg)
        self.assertEqual(zh.read_text(encoding='utf-8'),SRT);self.assertTrue((self.p/'fixture.zh.v22-1.srt').exists())
    def test_real_subtitle_pairs_format_and_reports(self):
        # The actual input pairs are supplied by the local validation runner, not bundled.
        import os
        folder=os.environ.get('STUDIO_TEST_DATA')
        if not folder:self.skipTest('未提供个人字幕测试材料')
        folder=Path(folder)
        for i,cn in [('1','1.zh(1).srt'),('2','2.zh.srt')]:
            ja=self.p/(i+'.ja.srt');zh=self.p/(i+'.zh.srt');ja.write_bytes((folder/(i+'.ja.srt')).read_bytes());zh.write_bytes((folder/cn).read_bytes());job={}
            s.finalize_outputs(ja,zh,job,'previous test');a,_=s.read_srt(ja);b,_=s.read_srt(Path(job['dual_output']));self.assertEqual(len(a),len(b));self.assertEqual([r[:2] for r in a],[r[:2] for r in b])
if __name__=='__main__':unittest.main(verbosity=2)
