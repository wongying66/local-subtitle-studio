import json, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch
import studio as s
from test_studio import CFG,SRT

class QueueETATests(unittest.TestCase):
    def job(self,total,done=0,kind='audio',stage='排队'):
        return dict(stage=stage,eta_kind=kind,eta_total=total,eta_done=done)
    def test_duration_weighting_excludes_terminal_jobs(self):
        a=self.job(600,120,stage='Whisper 日语识别');b=self.job(1200);c=self.job(9999,stage='失败');d=self.job(9999,stage='部分完成');e=self.job(9999,stage='已存在，跳过')
        s.eta_sample(a,'audio',120,12)
        r=s.queue_eta([a,b,c,d,e],'ja',True)
        self.assertEqual(r['remaining'],1680);self.assertAlmostEqual(r['seconds'],168);self.assertEqual(r['rate'],10)
    def test_unknown_duration_never_claims_whole_queue_finish(self):
        a=self.job(600,120);b=self.job(None);s.eta_sample(a,'audio',120,12)
        r=s.queue_eta([a,b],'ja',True);self.assertEqual(r['status'],'partial');self.assertEqual(r['unknown'],1)
    def test_cold_pause_finish_and_inactive(self):
        a=self.job(600);self.assertEqual(s.queue_eta([a],'ja',True)['status'],'measuring')
        self.assertEqual(s.queue_eta([a],'ja',True,True)['status'],'paused');self.assertEqual(s.queue_eta([a],'ja',False)['status'],'inactive')
        a['stage']='完成';self.assertEqual(s.queue_eta([a],'ja',False,True)['status'],'finished')
    def test_translation_uses_remaining_lines_and_ignores_audio_samples(self):
        a=self.job(100,40,'lines');b=self.job(200,0,'lines');s.eta_sample(a,'lines',20,40);s.eta_sample(a,'audio',120,1)
        r=s.queue_eta([a,b],'translate',True);self.assertEqual(r['seconds'],520);self.assertEqual(r['remaining'],260)
    def test_recent_samples_adapt_to_slowdown(self):
        a=self.job(3600,120)
        for _ in range(20):s.eta_sample(a,'audio',120,12)
        fast=s.queue_eta([a],'ja',True)['seconds']
        for _ in range(16):s.eta_sample(a,'audio',120,24)
        self.assertAlmostEqual(s.queue_eta([a],'ja',True)['seconds'],2*fast)
    def test_scan_existing_subtitle_unknown_duration_and_actual_override(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);files=[p/(n+'.mp4') for n in ('a','b','c')];entries=[];jobs=[]
            for f in files:
                f.touch();ja=f.with_suffix('.ja.srt');entries.append(dict(ja=str(ja),zh=str(f.with_suffix('.zh.srt'))));jobs.append(dict(file=str(f),stage='排队'))
            Path(entries[0]['ja']).write_text(SRT);s.eta_progress(jobs[2],'audio',999,120)
            with patch.object(s,'media_duration',return_value=None):s.scan_eta_jobs(jobs,entries,dict(CFG,task_mode='ja'),threading.Event())
            self.assertEqual(jobs[0]['eta_total'],0);self.assertIsNone(jobs[1]['eta_total']);self.assertEqual(jobs[2]['eta_total'],999);self.assertEqual(jobs[2]['eta_done'],120)
    def test_scan_translation_checkpoint_and_existing_output(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);cfg=dict(CFG,task_mode='translate');entries=[];jobs=[]
            for n in ('a','b'):
                ja=p/(n+'.ja.srt');ja.write_text(SRT);zh=p/(n+'.zh.srt');entries.append(dict(ja=str(ja),zh=str(zh)));jobs.append(dict(file=str(ja),stage='排队'))
            ja=Path(entries[0]['ja']);zh=Path(entries[0]['zh']);_,digest=s.read_srt(ja);model=cfg['model'];cache=zh.with_name('.'+zh.name+'.'+model.replace(':','_').replace('/','_')+'.v22.progress.json');cache.write_text(json.dumps(dict(sha256=digest,model=model,translations=['中文'])))
            Path(entries[1]['zh']).write_text(SRT)
            s.scan_eta_jobs(jobs,entries,cfg,threading.Event());self.assertEqual([j['eta_total'] for j in jobs],[3,3]);self.assertEqual([j['eta_done'] for j in jobs],[1,3])
    def test_cancelled_metadata_scan_does_not_mutate_jobs(self):
        j=dict(stage='排队');event=threading.Event();event.set();s.scan_eta_jobs([j],[],dict(CFG,task_mode='ja'),event);self.assertNotIn('eta_total',j)
    def test_resume_progress_without_cached_rate(self):
        a=self.job(600);s.eta_progress(a,'audio',600,360);r=s.queue_eta([a],'ja',True);self.assertEqual(r['remaining'],240);self.assertEqual(r['status'],'measuring')
        s.eta_sample(a,'audio',120,12);s.eta_progress(a,'audio',600,480);self.assertEqual(s.queue_eta([a],'ja',True)['seconds'],12)
