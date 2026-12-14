#!/usr/bin/env python3
"""Persistent MLX worker. Same parameters as the successful scalar-temperature CLI test."""
import json, sys, math
from pathlib import Path
import mlx_whisper

MODEL=sys.argv[1]
print('MLX Turbo 工作进程就绪；模型首次识别时加载，同路径后续调用复用',flush=True)
for line in sys.stdin:
    try:
        req=json.loads(line);cfg=req.get('tuning',{})
        result=mlx_whisper.transcribe(req['audio'],path_or_hf_repo=MODEL,language=None if req.get('language')=='auto' else req.get('language','ja'),task='transcribe',
            temperature=(0.,.2,.4,.6,.8,1.) if req.get('retry') else cfg.get('temperature',0.),best_of=5,
            condition_on_previous_text=cfg.get('previous',False),word_timestamps=False,fp16=True,
            compression_ratio_threshold=2.4,logprob_threshold=-1.,no_speech_threshold=cfg.get('no_speech',.6),verbose=True)
        segments=[]
        for seg in result['segments']:
            fields={'text':str(seg['text'])}
            for k in ('start','end','avg_logprob','no_speech_prob','compression_ratio','temperature'):
                if k in seg:
                    v=float(seg[k]);fields[k]=v if math.isfinite(v) else None
            segments.append(fields)
        Path(req['output']).write_text(json.dumps({'segments':segments},ensure_ascii=False,allow_nan=False),encoding='utf-8')
        print('LSS_RESULT '+json.dumps({'ok':True}),flush=True)
    except Exception as exc:
        print('LSS_RESULT '+json.dumps({'ok':False,'error':str(exc)},ensure_ascii=False),flush=True)
