#!/usr/bin/env python3
"""Run with the interpreter that owns the installed mlx_whisper CLI."""
import json, sys
from pathlib import Path
import mlx_whisper

if __name__ == '__main__':
    audio, model, output, precision = sys.argv[1:]
    fp16 = precision == 'fp16'
    print(f'MLX 安全识别：{precision}，前文继承关闭，词级时间戳关闭，多温度回退开启', flush=True)
    result = mlx_whisper.transcribe(audio, path_or_hf_repo=model, language='ja', task='transcribe',
        temperature=(0.0, 0.2, 0.4, 0.6, 0.8, 1.0), best_of=3,
        condition_on_previous_text=False, word_timestamps=False, fp16=fp16,
        compression_ratio_threshold=2.0, logprob_threshold=-0.8, no_speech_threshold=0.6,
        verbose=False)
    p = Path(output)
    # Segment fields needed by studio; avoid backend-specific token arrays.
    fields = ('start','end','text','avg_logprob','no_speech_prob','compression_ratio','temperature')
    segments = [{k:(str(s[k]) if k=='text' else float(s[k])) for k in fields if k in s} for s in result['segments']]
    p.write_text(json.dumps({'segments':segments}, ensure_ascii=False, allow_nan=False), encoding='utf-8')
