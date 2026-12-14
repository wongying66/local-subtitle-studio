#!/usr/bin/env python3
"""Local Subtitle Studio: offline Japanese video -> Chinese sidecar subtitles."""
import errno, hashlib, json, os, queue, re, secrets, shutil, subprocess, sys, tempfile, threading, time, urllib.request, webbrowser, math, sysconfig, mimetypes, shlex, wave
from collections import Counter
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, unquote
from urllib.error import HTTPError
from task_history import History
import tuning
TUNING_LOCAL=threading.local()
def active_tuning():return getattr(TUNING_LOCAL,"config",{})
def tuning_path():return state_dir()/"advanced-settings.json"
def saved_tuning():return tuning.load(tuning_path())

ROOT=Path.home()/ ('Videos' if sys.platform=='win32' else 'Movies')/'Local Subtitle Studio'
EXT={'.mp4','.mkv','.mov','.avi','.webm','.m4v','.ts','.wmv','.asf','.rm','.rmvb','.flv','.mpg','.mpeg','.m2ts','.mts','.vob','.3gp','.3g2','.mp3','.wav','.m4a','.flac','.aac','.ogg','.opus','.aiff','.aif','.wma','.mka','.srt'}
TIME=re.compile(r'^\s*\d{2,}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2,}:\d{2}:\d{2}[,.]\d{3}.*$')
MARK=re.compile(r'^\s*\[\[\s*(\d+)\s*\]\]\s*',re.M)
PROMPT=('You are a professional Japanese (ja) to Chinese (zh-Hans) translator. Your goal is to accurately convey the meaning and nuances of the original Japanese text while adhering to Chinese grammar, vocabulary, and cultural sensitivities.\nProduce only the Chinese translation, without any additional explanations or commentary. Please translate the following Japanese text into Chinese:\n\n\n')
REVISION='2.4.1 Mac · 简洁蓝色界面'
ASR_MODES=('ja','zh','yue','en','auto')
ASR_LABELS={'ja':'日语','zh':'中文（普通话）','yue':'粤语','en':'英语','auto':'自动检测'}
ASR_SUFFIX={'zh':'.zh.asr.srt','yue':'.yue.asr.srt','en':'.en.srt','auto':'.auto.asr.srt'}
def asr_mode(mode):return mode in ASR_MODES
def source_label(mode):return ASR_LABELS.get(mode,'日语')
TURBO_REPO='mlx-community/whisper-large-v3-turbo'
MAC_APP=os.environ.get('LSS_MAC_APP')=='1'
TOKEN=secrets.token_urlsafe(24)
LOCK=threading.RLock(); STOP=threading.Event()
STATE={'busy':False,'jobs':[],'log':[],'message':'准备就绪'}
OPENER=urllib.request.build_opener(urllib.request.ProxyHandler({}))
class Stopped(Exception): pass
class SpacePause(Stopped): pass
class ProcessStalled(RuntimeError): pass

DISK_RESERVE=1024**3
TURBO_TIMEOUT=900

def guard_space(path,extra=0):
    path=Path(path)
    while not path.exists():path=path.parent
    free=shutil.disk_usage(path).free
    reserve=active_tuning().get('disk',DISK_RESERVE/1024**3)*1024**3
    if free<reserve+extra:
        raise SpacePause(f'磁盘空间不足：{path} 剩余 {free/1024**3:.2f} GiB；需保留 {reserve/1024**3:g} GiB'+(f'，另需约 {extra/1024**3:.2f} GiB 临时空间' if extra else '')+'。已暂停，请清理后继续。')

def guard_job_space(job):
    if not MAC_APP:return
    for key in ('scratch_path','ja_output','output'):
        if job.get(key):guard_space(Path(job[key]).parent if key!='scratch_path' else job[key])


class CommandFailure(RuntimeError):
    def __init__(self,name,code,detail,decode_error=False):
        self.code=code;self.decode_error=decode_error
        super().__init__(f'{name} 失败（退出码 {code}）：{detail}')

AUDIO_DECODE_ERROR=re.compile(r'error (?:submitting packet|while decoding|decoding|sending packet)|invalid data found|corrupt(?:ed)? (?:packet|frame)|packet corrupt|input buffer exhausted|invalid band type|prediction is not allowed|number of (?:bands|scalefactor bands)|reserved bit set|decode_pce|error during demuxing|error reinitializing filters|error reinit(?:ializ|ing)|changing audio frame properties',re.I)


class OllamaHTTPError(RuntimeError):
    def __init__(self, code, detail):
        self.code=code
        super().__init__(f'Ollama HTTP {code}: {detail}')

def recoverable_http(e):
    return isinstance(e,OllamaHTTPError) and 500<=e.code<600

def atomic(p,s):
    p.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.'+p.name+'.',dir=p.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            f.write(s);f.flush();os.fsync(f.fileno())
        os.replace(name,p)
    finally:
        if os.path.exists(name): os.unlink(name)

def read_srt(p):
    raw=p.read_bytes()
    for enc in ('utf-8-sig','utf-16','cp932'):
        if enc=='utf-16' and not raw.startswith((b'\xff\xfe',b'\xfe\xff')): continue
        try: s=raw.decode(enc);break
        except UnicodeError: continue
    else: raise ValueError('无法识别字幕编码')
    rows=[]
    for b in re.split(r'\n[ \t]*\n+',s.replace('\r\n','\n').replace('\r','\n').strip()):
        ls=b.split('\n')
        if len(ls)<3 or not ls[0].strip().isdigit() or not TIME.match(ls[1]) or not '\n'.join(ls[2:]).strip(): raise ValueError('SRT 格式错误：'+b[:80])
        rows.append((ls[0],ls[1],'\n'.join(ls[2:])))
    if not rows: raise ValueError('字幕为空')
    return rows,hashlib.sha256(raw).hexdigest()

def render(rows,translations):
    assert len(rows)==len(translations)
    return '\n\n'.join(f'{r[0]}\n{r[1]}\n{t}' for r,t in zip(rows,translations))+'\n'

def api(path,payload=None,timeout=15):
    data=None if payload is None else json.dumps(payload,ensure_ascii=False).encode()
    req=urllib.request.Request('http://127.0.0.1:11434'+path,data=data,headers={'Content-Type':'application/json'})
    try:
        with OPENER.open(req,timeout=timeout) as f: return json.load(f)
    except HTTPError as e:
        try:
            raw=e.read(16384).decode('utf-8',errors='replace')
            try:
                parsed=json.loads(raw)
                detail=parsed.get('error',raw) if isinstance(parsed,dict) else raw
            except ValueError:detail=raw
        except OSError:detail='响应正文不可读'
        finally:e.close()
        detail=' '.join(str(detail or e.reason).split())[:1500]
        raise OllamaHTTPError(e.code,detail) from e

def log(s):
    with LOCK:
        STATE['log'].append(time.strftime('%H:%M:%S')+'  '+str(s));STATE['log']=STATE['log'][-350:]

def update(job,**kw):
    with LOCK:
        if 'stage' in kw and kw['stage']!=job.get('stage'):
            kw.setdefault('stage_started',time.time())
            kw.setdefault('detail','')
            kw.setdefault('percent',None)
            kw.setdefault('eta',None)
            kw.setdefault('last_output',None)
            kw.setdefault('pid',None)
        job.update(kw)

ETA_TERMINAL={'完成','部分完成','已存在，跳过','失败'}

def eta_sample(job,kind,units,seconds):
    if units<=0 or seconds<=0 or not math.isfinite(seconds):return
    with LOCK:
        samples=job.get('eta_samples',[])+[(time.monotonic(),kind,units,seconds)]
        job['eta_samples']=samples[-active_tuning().get('eta_window',16):]

def eta_progress(job,kind,total,done):
    with LOCK:job.update(eta_kind=kind,eta_total=total,eta_done=done,eta_actual=True)

def queue_eta(jobs,mode,busy,stopping=False,historical=None,window=16):
    if mode not in (*ASR_MODES,'translate') or not jobs:return None
    kind='audio' if asr_mode(mode) else 'lines'
    pending=[j for j in jobs if j.get('stage') not in ETA_TERMINAL]
    if not pending:return {'status':'finished'}
    if stopping or any(j.get('stage')=='已暂停' for j in pending):return {'status':'paused'}
    if not busy:return {'status':'inactive'}
    samples=sorted((x for j in jobs for x in j.get('eta_samples',[]) if x[1]==kind),key=lambda x:x[0])[-window:]
    remaining=0;unknown=0;measured=0
    for j in pending:
        total=j.get('eta_total')
        if j.get('eta_kind')!=kind or total is None:
            unknown+=1;continue
        remaining+=max(0,total-j.get('eta_done',0));measured+=1
    result={'status':'measuring','kind':kind,'remaining':remaining,'unknown':unknown,'known':measured,'samples':len(samples)}
    if remaining<=0:return result
    if not samples and not historical:return result
    units,seconds=(sum(x[2] for x in samples),sum(x[3] for x in samples)) if samples else historical
    result['historical']=not bool(samples)
    if units<=0 or seconds<=0:return result
    result.update(status='partial' if unknown else 'estimated',seconds=remaining*seconds/units,rate=units/seconds,calibrating=len(samples)<3)
    return result

def check_stop():
    if STOP.is_set(): raise Stopped('已暂停；重新开始可续跑')

def ask(model,text,hints=None):
    check_stop()
    # English-only segments use the English source-language template.
    prompt=PROMPT if re.search(r'[\u3040-\u30ff\u3400-\u9fff]',text) else PROMPT.replace('Japanese (ja)','English (en)').replace('following Japanese text','following English text')
    if hints:
        prompt+='Context hints only, not text to translate. Use consistent names where appropriate; do not invent facts or output the hints. Preserve the numbered subtitle markers.\n'+hints+'\n\n'
    d=api('/api/chat',{'model':model,'messages':[{'role':'user','content':prompt+text}],'stream':False,'keep_alive':str(active_tuning().get('keep_alive',2))+'m','options':{'temperature':0,'num_ctx':active_tuning().get('num_ctx',4096),'num_predict':1536}},timeout=900)
    if d.get('done_reason')=='length': raise ValueError('模型输出被截断')
    out=d['message']['content'].strip()
    if not out: raise ValueError('模型返回空文本')
    return out

def clean(s):
    return '\n'.join(l.strip() for l in s.splitlines() if l.strip())

def validate_text(source, result):
    if not result or '-->' in result or re.search(r'\[\[\s*\d+\s*\]\]',result):
        raise ValueError('译文为空或混入字幕格式')
    if re.search(r'[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af\u0900-\u097f\u3041-\u309f\u30a1-\u30fa\u30fd-\u30ff\ufffd]',result):
        raise ValueError('译文混入非目标文字（可能也包括日语专名）')
    if re.search(r'[A-Za-z\u3040-\u30ff\u3400-\u9fff]',source) and not re.search(r'[\u3400-\u9fff]',result):
        # Names and acronyms may legitimately remain Latin; flag rather than invent.
        if result.strip()!=source.strip() or not re.fullmatch(r'[A-Z0-9 .!?&+-]{1,30}',source.strip()):
            raise ValueError('译文未检测到中文')
    if len(result)>max(100, len(source)*5):raise ValueError('译文异常冗长')
    return result

def translate_batch(model,texts,hints=None,strict=True):
    def validate(source,result):
        if strict:return validate_text(source,result)
        if not result or '-->' in result or re.search(r'\[\[\s*\d+\s*\]\]',result):raise ValueError('译文为空或混入字幕格式')
        return result
    call=lambda text:ask(model,text,hints) if hints else ask(model,text)
    if len(texts)==1: return [validate(texts[0],clean(call(texts[0])))]
    out=call('\n'.join(f'[[{i}]] {t}' for i,t in enumerate(texts,1)))
    ms=list(MARK.finditer(out))
    if [int(m.group(1)) for m in ms]!=list(range(1,len(texts)+1)) or out[:ms[0].start()].strip(): raise ValueError('分组序号不一致')
    vals=[clean(out[m.end():ms[i+1].start() if i+1<len(ms) else len(out)]) for i,m in enumerate(ms)]
    if not all(vals): raise ValueError('分组译文缺失')
    return [validate(t,v) for t,v in zip(texts,vals)]

def translate_context(model,rows,start,count,context=2,hints=None):
    # Translate a numbered overlapping window using the model's native translation prompt.
    # Only retain the central target lines. Context must not change numbering/timing.
    lo=max(0,start-context);hi=min(len(rows),start+count+context)
    try:
        texts=[r[2] for r in rows[lo:hi]]
        vals=translate_batch(model,texts,hints) if hints else translate_batch(model,texts)
        return vals[start-lo:start-lo+count]
    except ValueError:
        if lo==start and hi==start+count and not hints: raise
        log('上下文分组格式异常，退回当前组')
        return translate_batch(model,[r[2] for r in rows[start:start+count]])

def recurring_terms(rows):
    """Conservative candidates only. Never replace source words or force a guessed translation."""
    terms=Counter(t for r in rows for t in set(re.findall(r'[ァ-ヺー]{3,16}|(?<![A-Za-z])[A-Za-z][A-Za-z0-9_-]{2,23}(?![A-Za-z])',r[2])))
    return [t for t,n in terms.most_common(60) if n>=2]

def film_glossary(model,rows,terms):
    if not model or not terms:return {}
    # Bounded, distributed sample and actual source terms; no full-video token explosion.
    sample=[];budget=2300;step=max(1,math.ceil(len(rows)/45))
    for r in rows[::step]:
        t=r[2][:100]
        if budget<len(t):break
        sample.append(t);budget-=len(t)
    prompt='你是日语电影字幕术语助手。根据样本，为确实有把握的候选人名和专有术语给出简体中文或常用拉丁字母译名。候选词必须原样出现在列表；不确定就省略，不编造。仅输出 JSON {"terms":[{"ja":"原词","zh":"译名"}]}。\n'+json.dumps({'candidates':terms[:35],'sample':sample},ensure_ascii=False)
    d=api('/api/chat',{'model':model,'messages':[{'role':'user','content':prompt}],'format':'json','stream':False,'keep_alive':0,'options':{'temperature':0,'num_ctx':4096,'num_predict':512}},timeout=120)
    if d.get('done_reason')=='length':raise ValueError('术语建议截断')
    result={}
    for item in json.loads(d['message']['content']).get('terms',[]):
        if not isinstance(item,dict):continue
        a,b=item.get('ja'),item.get('zh')
        if isinstance(a,str) and a in terms and isinstance(b,str) and re.fullmatch(r'[\u3400-\u9fffA-Za-z0-9· ._-]{1,28}',b.strip()):result[a]=b.strip()
    return dict(list(result.items())[:25])

def translation_hints(rows,done,start,count,terms,glossary):
    text=' '.join(r[2] for r in rows[max(0,start-2):start+count+2]);relevant=[t for t in terms if t in text]
    if not relevant:return ''
    hints=[f'{t} = {glossary[t]}' for t in relevant if t in glossary][:8]
    # Reuse preceding aligned translations containing recurring terms, but only as soft context.
    examples=[];seen=set()
    for i in range(min(start,len(done))-1,-1,-1):
        a,b=rows[i][2],done[i]
        matches=[t for t in relevant if t in a and t not in seen]
        if not matches or b==PENDING_ZH or len(a)>100 or len(b)>100:continue
        examples.append(a+' => '+b);seen.update(matches)
        if len(examples)>=3 or len(seen)==len(relevant):break
    return '\n'.join(hints+examples)[:800]

def release_model(model):
    if not model:return
    try:api('/api/generate',{'model':model,'prompt':'','keep_alive':0},timeout=5)
    except Exception:pass

def suspicious(source,translation):
    flags=[]
    if len(source)>=12 and len(translation)<max(3,len(source)*.20):flags.append('译文偏短，可能漏译')
    if len(translation)>max(25,len(source)*2.5):flags.append('译文偏长，可能补充内容')
    if re.search(r'私|僕|俺|あなた|君|お前|わたし|あたし',source):flags.append('含显式人称，建议核对')
    return flags

def review_batch(model,rows,translations):
    # General instruction model, not TranslateGemma. Output changes only, never invent ASR corrections.
    prompt=('你是日中电影字幕审校员。逐项比较日语原文和中文初译，只修改明确的漏译、主客体错误、误译或无根据增补。'
            '保留原文不确定性，不猜测听错的词，不因风格偏好改写，不移动句子，不输出解释。'
            '输入的相邻句子供上下文参考。输出 JSON 对象 {"corrections":[{"id":1,"text":"修正的中文"}]}，没有明确错误则返回空数组。\n')
    prompt+=json.dumps([{'id':i+1,'ja':r[2],'zh':t} for i,(r,t) in enumerate(zip(rows,translations))],ensure_ascii=False)
    d=api('/api/chat',{'model':model,'messages':[{'role':'user','content':prompt}],'format':'json','stream':False,'keep_alive':'1m','options':{'temperature':0,'num_ctx':4096,'num_predict':768}},timeout=600)
    if d.get('done_reason')=='length':raise ValueError('审校输出截断')
    obj=json.loads(d['message']['content']); corrections=obj.get('corrections')
    if not isinstance(corrections,list):raise ValueError('审校格式异常')
    result=list(translations);ids=set()
    for c in corrections:
        i=c.get('id');t=c.get('text')
        if type(i) is not int or not 1<=i<=len(rows) or i in ids or not isinstance(t,str):raise ValueError('审校编号异常')
        ids.add(i);result[i-1]=validate_text(rows[i-1][2],clean(t))
    return result

PENDING_ZH='【待核对：本句暂未译出】'

def rescue_translation(model,rows,index):
    lo=max(0,index-2);hi=min(len(rows),index+3)
    prompt=('将目标日语字幕翻译为简体中文。相邻字幕只用于理解上下文。不要猜测原文没有的信息，不确定的人名可以用汉字或拉丁字母转写。仅返回 JSON 对象 {"text":"中文译文"}，不要解释。\n')
    prompt+=json.dumps({'target':rows[index][2],'before':[r[2] for r in rows[lo:index]],'after':[r[2] for r in rows[index+1:hi]]},ensure_ascii=False)
    check_stop()
    d=api('/api/chat',{'model':model,'messages':[{'role':'user','content':prompt}],'format':'json','stream':False,'keep_alive':'0','options':{'temperature':0,'num_ctx':4096,'num_predict':512}},timeout=600)
    if d.get('done_reason')=='length':raise ValueError('备用翻译输出截断')
    return validate_text(rows[index][2],clean(json.loads(d['message']['content'])['text']))

def translation_cache(dest,model,cfg=None):
    cfg=dict(tuning.DEFAULTS,**(active_tuning() if cfg is None else cfg));keys=("batch","num_ctx")
    suffix="" if all(cfg[k]==tuning.DEFAULTS[k] for k in keys) else ".cfg-"+tuning.fingerprint(cfg,keys)
    return dest.with_name("."+dest.name+"."+model.replace(":","_").replace("/","_")+suffix+".v22.progress.json")

def translate(src,dest,model,batch,job,review_model=None,review_all=False,review_enabled=True,apply_review=True,use_terms=False,glossary_model=None,speed_first=False):
    rows,digest=read_srt(src)
    cache=translation_cache(dest,model)
    done=[]; rescue_events=[]; glossary=None
    if cache.exists():
        c=json.loads(cache.read_text(encoding='utf-8'))
        if c.get('sha256')==digest and c.get('model')==model:
            done=c['translations']; rescue_events=c.get('rescue_events',[]); glossary=c.get('glossary')
    if not isinstance(done,list) or len(done)>len(rows) or not all(isinstance(t,str) and t.strip() for t in done): raise ValueError('进度缓存异常：'+str(cache))
    terms=recurring_terms(rows) if use_terms else []
    if glossary is None:
        glossary={}
        if glossary_model and terms and len(done)<len(rows):
            update(job,stage='准备术语参考',detail='从全片字幕提取候选术语')
            log('准备全片术语参考（仅作提示，不自动替换）')
            try:
                check_stop();release_model(model);glossary=film_glossary(glossary_model,rows,terms)
            except Stopped:raise
            except Exception as e:log('术语建议不可用，继续普通翻译：'+str(e))
            finally:release_model(glossary_model)
            check_stop();log(f'术语建议 {len(glossary)} 项')
    if not isinstance(glossary,dict):glossary={}
    initial_count=len(done); translation_start=time.monotonic(); sample_start=translation_start
    eta_progress(job,'lines',len(rows),len(done))
    log(f'{src.name}：使用 {model} 翻译，共 {len(rows)} 条，已恢复 {initial_count} 条')
    def save(vals):
        nonlocal sample_start
        if not all(vals): raise ValueError('空译文')
        first=len(done);done.extend(vals);atomic(cache,json.dumps({'sha256':digest,'model':model,'translations':done,'rescue_events':rescue_events,'glossary':glossary},ensure_ascii=False))
        now=time.monotonic();eta_sample(job,'lines',len(vals),now-sample_start);sample_start=now
        eta_progress(job,'lines',len(rows),len(done))
        count=len(done)-initial_count; elapsed=now-translation_start
        eta=elapsed*(len(rows)-len(done))/count if count else None
        update(job,stage='翻译',done=len(done),total=len(rows),eta=eta,detail=f'已完成 {len(done)}/{len(rows)} 条',last_output=time.time())
        for i,t in enumerate(vals,first):
            log(f'翻译 #{i+1:05d}/{len(rows)} [{rows[i][1]}] 日：{rows[i][2]}\n                                      中：{t}')
        log(f'翻译进度：{len(done)}/{len(rows)} 条')
    update(job,stage='翻译',done=len(done),total=len(rows),detail='准备翻译',last_output=time.time())
    consecutive_http_failures=0
    def one(t):
        nonlocal consecutive_http_failures
        last=None
        for attempt in range(2):
            check_stop()
            try:
                val=translate_batch(model,[t],strict=False) if speed_first else translate_batch(model,[t])
                consecutive_http_failures=0
                return val
            except ValueError as e:
                last=e;consecutive_http_failures=0
                if speed_first:break # format errors still get one attempt only
            except OllamaHTTPError as e:
                if not speed_first or not recoverable_http(e):raise
                last=e;log(f'第 {len(done)+1} 条：{e}')
                if attempt==0:
                    log('同一模型重试一次（仅服务错误）')
        if isinstance(last,OllamaHTTPError):
            consecutive_http_failures+=1
            if consecutive_http_failures>=3:
                log('连续3条单句发生服务错误，暂停队列以防大量未译；已保存进度，可继续任务。最后错误：'+str(last))
                STOP.set()
                raise Stopped(str(last))
        index=len(done); event={'id':rows[index][0],'reason':str(last),'status':'待核对'}
        if review_model:
            log(f'第 {index+1} 条：尝试备用模型 {review_model}')
            try:
                try:api('/api/generate',{'model':model,'prompt':'','keep_alive':0},timeout=15)
                except Exception:pass
                val=rescue_translation(review_model,rows,index)
            except Stopped:raise
            except Exception as e:
                event['fallback_error']=str(e);log(f'第 {index+1} 条备用翻译未成功：{e}')
            else:
                event['status']='备用模型翻译，建议人工核对';rescue_events.append(event)
                log(f'第 {index+1} 条：备用翻译通过格式检查，继续');return [val]
        rescue_events.append(event)
        log(f'第 {index+1} 条：未能通过检查，保存待核对占位并继续；原日语保留在双语字幕')
        return [PENDING_ZH]
    while len(done)<len(rows):
        check_stop(); guard_job_space(job); texts=[r[2] for r in rows[len(done):len(done)+batch]]
        detail=f'正在翻译第 {len(done)+1}–{len(done)+len(texts)} 条（{model}）'; update(job,detail=detail,last_output=time.time());log(detail)
        hints=translation_hints(rows,done,len(done),len(texts),terms,glossary) if terms else None
        try: vals=translate_batch(model,texts,strict=False) if speed_first else (translate_context(model,rows,len(done),len(texts),hints=hints) if hints else translate_context(model,rows,len(done),len(texts)))
        except (ValueError,OllamaHTTPError) as e:
            if isinstance(e,OllamaHTTPError) and (not speed_first or not recoverable_http(e)):raise
            log(f'{src.name}：{e}，自动尝试逐条重译')
            for t in texts:
                detail=f'正在逐条重译第 {len(done)+1} 条';update(job,detail=detail,last_output=time.time());log(detail);save(one(t))
        else:
            consecutive_http_failures=0
            save(vals)
    check_stop()
    audit={'review_model':review_model,'reviewed_batches':0,'changed':[],'review_errors':[],'rescue_events':rescue_events}
    if review_model and review_enabled:
        log('使用 '+review_model+(' 进行语义审校；修改仍需人工确认' if apply_review else ' 提供审校建议，不自动修改字幕'))
        update(job,stage='语义审校',done=0,total=len(rows),percent=0,detail='检查人称、遗漏及增补')
        try:api('/api/generate',{'model':model,'prompt':'','keep_alive':0},timeout=15)
        except Exception:pass
        for start in range(0,len(rows),6):
            check_stop();end=min(len(rows),start+6)
            if review_all or any(t==PENDING_ZH or suspicious(r[2],t) for r,t in zip(rows[start:end],done[start:end])):
                try:
                    old=done[start:end];new=review_batch(review_model,rows[start:end],old)
                    audit['reviewed_batches']+=1
                    audit['changed'] += [{'id':rows[start+i][0],'before':a,'after':b} for i,(a,b) in enumerate(zip(old,new)) if a!=b]
                    if apply_review:done[start:end]=new
                except Exception as e:
                    audit['review_errors'].append(f'{start+1}–{end}: {e}');log('审校失败，保留初译：'+str(e))
            update(job,done=end,total=len(rows),percent=100*end/len(rows),last_output=time.time(),detail=f'审校进度 {end}/{len(rows)}')
            log(f'审校遍历：{end}/{len(rows)} 条（实际审校 {audit["reviewed_batches"]} 批）')
        try:api('/api/generate',{'model':review_model,'prompt':'','keep_alive':0},timeout=15)
        except Exception:pass
    else:log('未启用独立语义审校；仅执行格式及风险提示检查（不触发额外模型）')
    audit['suggestions_only']=not apply_review
    if use_terms:audit['glossary_suggestions']=glossary;audit['recurring_term_candidates']=terms
    job['audit']=audit
    check_stop()
    if dest.exists(): raise FileExistsError('输出已存在，未覆盖：'+str(dest))
    update(job,stage='校验并保存',detail='检查字幕编号与时间轴');log('正在校验字幕编号与时间轴');atomic(dest,render(rows,[wrap_chinese(t) for t in done])); check,_=read_srt(dest)
    if [r[:2] for r in check]!=[r[:2] for r in rows]: raise ValueError('输出时间轴校验失败')
    cache.unlink(missing_ok=True)

def framework_bins():
    # Finder does not inherit the interactive shell PATH.
    base=Path('/Library/Frameworks/Python.framework/Versions')
    return sorted((p/'bin' for p in base.glob('*') if re.fullmatch(r'\d+\.\d+',p.name)),key=lambda p:tuple(map(int,p.parent.name.split('.'))),reverse=True)

def binary(name):
    paths=[Path.home()/'subtitle-env'/'bin'/name,Path.home()/'.venvs'/'subtitle'/'bin'/name,Path('/opt/homebrew/bin')/name,Path('/usr/local/bin')/name,Path.home()/'.local/bin'/name,Path(sysconfig.get_path('scripts'))/name,Path(sys.executable).parent/name]+list(Path.home().glob('Library/Python/*/bin/'+name))+[p/name for p in framework_bins()]
    if sys.platform=='win32':
        paths=[Path.home()/'subtitle-env'/'Scripts'/(name+'.exe'),Path('C:/ffmpeg/bin')/(name+'.exe'),Path(os.environ.get('LOCALAPPDATA',''))/'Programs'/'Ollama'/(name+'.exe')]+paths
    return shutil.which(name) or next((str(p) for p in paths if p.is_file() and os.access(p,os.X_OK)),None)

def setup_path():
    if sys.platform=='win32':
        dirs=[str(Path.home()/'subtitle-env'/'Scripts'),'C:\\ffmpeg\\bin',str(Path(os.environ.get('LOCALAPPDATA',''))/'Programs'/'Ollama')]
    else:dirs=[str(Path.home()/'subtitle-env'/'bin'),str(Path.home()/'.venvs'/'subtitle'/'bin'),'/opt/homebrew/bin','/usr/local/bin',str(Path.home()/'.local/bin'),sysconfig.get_path('scripts')]+[str(x) for x in Path.home().glob('Library/Python/*/bin')]+[str(x) for x in framework_bins()]
    os.environ['PATH']=os.pathsep.join(dirs+[os.environ.get('PATH','')])

def model_config(d):
    # One main action; optional quality override. No download of large LLMs without user choice.
    task_mode=d.get('task_mode','both')
    if task_mode not in (*ASR_MODES,'translate','both'):raise ValueError('任务模式无效')
    try:models=set() if asr_mode(task_mode) else {m.get('name',m.get('model')) for m in api('/api/tags').get('models',[])}
    except Exception:
        if MAC_APP and task_mode=='translate':models=set()
        else:raise
    mode=d.get('quality','fast' if MAC_APP else 'auto')
    choices=['translategemma:4b'] if MAC_APP else (['translategemma:12b','translategemma:4b'] if mode=='high' else ['translategemma:4b','translategemma:12b'])
    model=next((m for m in choices if m in models),None)
    if asr_mode(task_mode) or (MAC_APP and task_mode=='translate'):model='translategemma:4b' # actual translation model availability checked in preflight if needed
    if not model:raise ValueError('请先点击网页上的「下载 4B 翻译模型」' if MAC_APP else '未检测到翻译模型，请先运行 ollama pull translategemma:4b')
    wm={'fast':'base','auto':'small','high':'medium'}[mode]
    custom=str(d.get('whisper_path','')).strip(); use_mlx=('mlx_whisper' in Path(custom).name) if custom else bool(binary('mlx_whisper'))
    if use_mlx:wm=TURBO_REPO if MAC_APP else 'mlx-community/whisper-'+wm+'-mlx'
    review_choices=('qwen2.5:3b','qwen3:4b') if MAC_APP else ('qwen2.5:3b','qwen3:4b','qwen3:8b','qwen2.5:7b')
    review_model=next((m for m in review_choices if m in models),None) if mode!='fast' else None
    return dict(task_mode=task_mode,model=model,engine='auto',whisper_model=wm,whisper_path=custom,batch=6,output=d.get('output',''),reuse_plain=True,review_model=review_model,review_all=mode=='high',review_enabled=not MAC_APP or (mode!='fast' and bool(d.get('review_suggestions'))),apply_review=not MAC_APP,retranslate=bool(d.get('retranslate')),quality=mode,use_terms=MAC_APP and mode!='fast',glossary_model='qwen2.5:3b' if MAC_APP and mode!='fast' and 'qwen2.5:3b' in models else None)



def speed_queue_config(config):
    return dict(config,quality='fast',model='translategemma:4b',engine='auto',whisper_model=TURBO_REPO,
                review_model=None,review_enabled=False,review_all=False,apply_review=False,use_terms=False,glossary_model=None)

def resolve_engine(config):
    mode=config['engine'];custom=config.get('whisper_path','').strip()
    if custom:
        p=Path(custom).expanduser()
        if not p.is_file() or not os.access(p,os.X_OK): raise ValueError('Whisper 路径不可执行')
        if mode=='auto': mode='mlx' if 'mlx_whisper' in p.name else 'whisper'
        return mode,str(p)
    if mode in ('auto','mlx') and binary('mlx_whisper'): return 'mlx',binary('mlx_whisper')
    if MAC_APP and mode=='auto':raise RuntimeError('速度优先需要 mlx_whisper；未找到 MLX，不自动切换 CPU。已有 SRT 可直接翻译。')
    if mode in ('auto','whisper') and binary('whisper'): return 'whisper',binary('whisper')
    raise RuntimeError('没有找到 Whisper 命令行程序。请在设置中填入可执行文件路径；MacWhisper 图形版需另接命令行后端。已有 SRT 可以直接翻译。')

def media_duration(src):
    probe=binary('ffprobe')
    if not probe:return None
    try:
        v=float(subprocess.check_output([probe,'-v','error','-show_entries','format=duration','-of','default=noprint_wrappers=1:nokey=1',str(src)],timeout=20).strip())
        return v if 0<v<1e9 else None
    except Exception:return None

def clock_seconds(value):
    try:
        a,b,c=value.replace(',','.').split(':');return int(a)*3600+int(b)*60+float(c)
    except (ValueError,TypeError):return None

def show_progress(job, pct, detail, started, eta=None):
    pct=max(0,min(100,float(pct)))
    if eta is None and 0<pct<100:
        eta=(time.monotonic()-started)*(100-pct)/pct
    update(job,percent=pct,detail=detail,eta=eta if pct<100 else 0)

def run_cmd(args,job,kind='other',duration=None,span=None):
    check_stop(); name=Path(args[0]).name;log('运行：'+name)
    env=dict(os.environ,PYTHONUNBUFFERED='1',PYTHONIOENCODING='utf-8',PYTHONUTF8='1')
    # Universal newlines split both ordinary output and tqdm carriage-return updates.
    p=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',bufsize=1,env=env)
    q=queue.Queue(); tail=[];audio_errors=0;start=time.monotonic(); last_log=-10.; last_pct=-10.; progress_kind=None
    update(job,pid=p.pid,detail='进程已启动，正在等待输出',last_output=time.time())
    def reader():
        try:
            for line in p.stdout:q.put(line.strip())
        finally:q.put(None)
    thread=threading.Thread(target=reader,daemon=True);thread.start()
    eof=False;deadline=time.monotonic()+max(900,2*(duration or 0));disk_next=time.monotonic()+15
    try:
        while not eof or p.poll() is None:
            now=time.monotonic()
            if now>=deadline:raise ProcessStalled(f'{name} 超过任务时限；已停止子进程，保留已有断点')
            if now>=disk_next:guard_job_space(job);disk_next=now+15
            if STOP.is_set():
                if p.poll() is None:
                    p.terminate()
                    try:p.wait(timeout=5)
                    except subprocess.TimeoutExpired:p.kill();p.wait()
                raise Stopped('已暂停')
            try:line=q.get(timeout=.3)
            except queue.Empty:continue
            if line is None:eof=True;continue
            if not line:continue
            tail.append(line);tail=tail[-35:];update(job,last_output=time.time())
            now=time.monotonic();pct=None;detail=None;phase=None
            if kind=='ffmpeg':
                if AUDIO_DECODE_ERROR.search(line):audio_errors+=1
                if line.startswith('out_time='):
                    sec=clock_seconds(line.split('=',1)[1])
                    if sec is not None and duration:
                        pct=100*sec/duration;detail=f'已提取 {min(sec,duration):.1f} / {duration:.1f} 秒音频';phase='audio'
                    elif sec is not None:update(job,detail=f'已提取 {sec:.1f} 秒音频')
                elif line.startswith('progress='):
                    if line.endswith('end'):show_progress(job,100,'音频提取完成',start)
                elif '=' not in line:log(line)
            elif kind=='whisper':
                m=re.search(r'(\d{1,3})%\s*\|',line)
                # Download bars contain byte units; decoding bars contain frames or frame counts.
                if m:
                    pct=float(m.group(1));is_download=bool(re.search(r'(?:[KMGT]i?B|B/s)|Fetching.*files',line,re.I));phase='download' if is_download else 'recognize'
                    detail=('下载/校验模型：' if is_download else '语音识别：')+line
                    update(job,stage='下载语音模型' if is_download else 'Whisper 日语识别')
                else:
                    seg=re.search(r'\[([\d:.]+)\s*-->\s*([\d:.]+)\]',line)
                    if seg and duration:
                        v=seg.group(2);sec=clock_seconds(v if v.count(':')==2 else '00:'+v)
                        if sec is not None:
                            pct=100*sec/duration;detail=f'已识别至 {min(sec,duration):.1f} / {duration:.1f} 秒';phase='recognize';update(job,stage='Whisper 日语识别')
                    log(line)
                    if not seg:update(job,detail=line[-400:])
            else:log(line);update(job,detail=line[-400:])
            if pct is not None:
                if phase!=progress_kind:
                    progress_kind=phase;start=now;last_pct=-10.;last_log=-10.
                # tqdm carries its own ETA, while early rate extrapolation is misleading.
                if span and phase!='download':
                    offset,length,total=span
                    detail=f'片段 {offset:.0f}–{offset+length:.0f} 秒：'+detail
                    pct=100*(offset+length*pct/100)/total
                show_progress(job,pct,detail,start,eta=None if kind=='ffmpeg' and pct>=5 else -1)
                if pct>=100 or pct-last_pct>=5 or now-last_log>=10:
                    log(detail);last_pct=pct;last_log=now
        p.wait()
        if p.returncode:raise CommandFailure(name,p.returncode,'\n'.join(tail)[-3000:],decode_error=bool(audio_errors))
        update(job,percent=(100*(span[0]+span[1])/span[2] if span else 100),eta=0 if not span else -1,detail=name+' 已正常退出',pid=None)
        log(name+' 执行完成')
        return {'audio_errors':audio_errors}
    finally:
        if p.poll() is None:
            p.terminate()
            try:p.wait(timeout=5)
            except subprocess.TimeoutExpired:p.kill();p.wait()
        thread.join(timeout=2)
        if p.stdout:p.stdout.close()
        update(job,pid=None)

def audio_track(src,language='ja'):
    if language=='auto':return '0:a:0'
    tags={'ja':('ja','jpn','japanese'),'zh':('zh','zho','chi','cmn','chinese','mandarin'),'yue':('yue','cantonese'),'en':('en','eng','english')}

    ffprobe=binary('ffprobe')
    if ffprobe:
        try:
            out=subprocess.check_output([ffprobe,'-v','error','-select_streams','a','-show_entries','stream=index:stream_tags=language','-of','json',str(src)],timeout=30)
            for s in json.loads(out).get('streams',[]):
                if s.get('tags',{}).get('language','').lower() in tags.get(language,()): return '0:'+str(s['index'])
        except Exception: pass
    return '0:a:0'

def validate_extracted_audio(wav,require_signal=False):
    # WAV header and actual PCM payload must be present; no synthetic empty output.
    try:
        with wave.open(str(wav),'rb') as f:
            n=f.getnframes();rate=f.getframerate()
            if (rate,f.getnchannels(),f.getsampwidth())!=(16000,1,2) or n<=0:
                raise ValueError('没有可用的 16kHz 单声道 PCM 音频')
            f.setpos(n-1)
            if len(f.readframes(1))!=2:raise ValueError('WAV 数据不完整')
            if require_signal:
                f.rewind();found=False
                while True:
                    check_stop();block=f.readframes(16000*10)
                    if not block:break
                    if block.strip(b'\x00'):found=True;break
                if not found:raise ValueError('容错提取后只有静音，无法确认存在可用声音')
            return n/rate
    except (OSError,EOFError,wave.Error) as e:
        raise ValueError('未生成有效音频：'+str(e)) from e


def audio_drop_options(ff):
    # FFmpeg 8+ has an input option; older builds use the decoder flag.
    # Detect only on recovery, never on the normal fast path.
    try:
        help_text=subprocess.check_output([ff,'-hide_banner','-h','full'],stderr=subprocess.STDOUT,timeout=10).decode('utf-8','replace')
        if re.search(r'^\s*-drop_changed(?:\[|:|\s|$)',help_text,re.M):return ['-drop_changed:a','1']
        if re.search(r'^\s+drop_changed\s',help_text,re.M):return ['-flags:a','+drop_changed']
    except (OSError,subprocess.SubprocessError):pass
    return []


AUDIO_RECOVERY_CHUNK=120


def audio_failure_log(src,exc):
    # A persistent, bounded per-file log, not a giant error in the main UI.
    try:
        folder=state_dir()/'Audio Recovery Logs';folder.mkdir(parents=True,exist_ok=True)
        key=hashlib.sha256(str(src).encode()).hexdigest()[:12]
        path=folder/(key+'.log')
        old=path.read_text(encoding='utf-8',errors='replace')[-40000:] if path.exists() else ''
        atomic(path,old+f'\n{time.strftime("%Y-%m-%d %H:%M:%S")} {src.name}\n{exc}\n')
        return str(path)
    except OSError:return None


def recover_audio_chunks(src,wav,ff,job,duration,prefix,output,options):
    # Decode independently at fixed media-time offsets. Pad each missing range,
    # never concatenate later sound immediately after an earlier damaged range.
    if not duration or not math.isfinite(duration) or duration<=0:
        raise ValueError('未知视频时长，无法安全分段定位')
    total=round(duration*16000)
    # WAV RIFF maximum; fail explicitly instead of producing a broken file.
    if total*2>=0xffffffff-44:raise ValueError('视频过长，超过 WAV 容量限制')
    part=wav.with_name('recovery-part.wav');notes=[];signal=False;last_valid=0
    def silence(out,n):
        while n>0:
            check_stop();k=min(n,160000);out.writeframesraw(b'\0'*(2*k));n-=k
    try:
        with wave.open(str(wav),'wb') as out:
            out.setnchannels(1);out.setsampwidth(2);out.setframerate(16000)
            for pos in range(0,total,AUDIO_RECOVERY_CHUNK*16000):
                check_stop();n=min(total-pos,AUDIO_RECOVERY_CHUNK*16000);a=pos/16000;length=n/16000
                part.unlink(missing_ok=True)
                update(job,stage='分段抢救音频',percent=100*pos/total,detail=f'正在提取 {timestamp(a)} – {timestamp(a+length)}')
                args=prefix+['-max_error_rate','1.0','-fflags','+discardcorrupt','-err_detect','ignore_err']+options+['-ss',str(a),'-i',str(src)]+output+['-af','aresample=16000:async=1:first_pts=0','-t',str(length),str(part)]
                count=0;failed=False
                try:
                    run_cmd(args,job,'ffmpeg',length)
                    validate_extracted_audio(part)
                except CommandFailure as e:
                    if not e.decode_error:raise
                    audio_failure_log(src,e);failed=True
                except ValueError as e:
                    audio_failure_log(src,e);failed=True
                if not failed:
                    with wave.open(str(part),'rb') as inp:
                        remain=min(n,inp.getnframes())
                        while remain:
                            check_stop();block=inp.readframes(min(remain,160000));k=len(block)//2
                            if not k:break
                            out.writeframesraw(block);count+=k;remain-=k
                            if block.strip(b'\0'):signal=True
                    if count:last_valid=pos+count
                if count<n:
                    silence(out,n-count)
                    notes.append({'start':(pos+count)/16000,'end':(pos+n)/16000,'status':'分段音频不可用；静音占位以保留时间轴'})
                update(job,percent=100*(pos+n)/total,detail=f'已处理 {timestamp((pos+n)/16000)} / {timestamp(duration)}')
        if not signal:raise ValueError('分段抢救后只有静音，无法确认存在可用声音')
        # No need to send a wholly unrecoverable tail to the recognizer.
        if last_valid<total:
            with wav.open('r+b') as f:
                f.truncate(44+last_valid*2);f.seek(4);f.write((36+last_valid*2).to_bytes(4,'little'));f.seek(40);f.write((last_valid*2).to_bytes(4,'little'))
        return validate_extracted_audio(wav,True),notes
    finally:part.unlink(missing_ok=True)


def extract_audio(src,wav,ff,job,duration):
    track=audio_track(src,job.get('asr_language','ja'))
    prefix=[ff,'-nostdin','-v','error','-progress','pipe:1','-nostats']
    output=['-map',track,'-vn','-ac','1','-ar','16000','-c:a','pcm_s16le']
    update(job,audio_recovery=False,audio_warning=None)
    try:
        result=run_cmd(prefix+['-i',str(src)]+output+[str(wav)],job,'ffmpeg',duration)
        issue=bool((result or {}).get('audio_errors'))
    except CommandFailure as e:
        if not e.decode_error:raise
        audio_failure_log(src,e);issue=True
    if not issue:
        actual=validate_extracted_audio(wav)
        if duration and actual<duration-2:
            log(f'提示：音轨只到 {timestamp(actual)}，视频时长 {timestamp(duration)}；后段无音轨，不生成字幕')
            update(job,audio_warning='音轨短于视频；后段无可用音频，字幕可能不完整。')
        return []
    check_stop();log('音频解码异常：容错提取，丢弃参数异常帧并按时间戳补偿缺口')
    wav.unlink(missing_ok=True)
    update(job,stage='容错提取音频',percent=0,audio_recovery=True)
    options=audio_drop_options(ff)
    args=prefix+['-max_error_rate','1.0','-fflags','+discardcorrupt','-err_detect','ignore_err','-copyts','-start_at_zero']+options+['-i',str(src)]+output+['-af','aresample=16000:async=1:first_pts=0']
    if duration:args+=['-t',str(duration)]
    notes=[]
    try:
        run_cmd(args+[str(wav)],job,'ffmpeg',duration)
        actual=validate_extracted_audio(wav,require_signal=True)
    except CommandFailure as e:
        if not e.decode_error:raise
        audio_failure_log(src,e);wav.unlink(missing_ok=True)
        log('全片容错仍失败，改为独立分段提取；原视频不修改')
        try:actual,notes=recover_audio_chunks(src,wav,ff,job,duration,prefix,output,options)
        except (CommandFailure,ValueError) as err:
            path=audio_failure_log(src,err)
            raise RuntimeError('音频分段抢救失败；已跳过该文件。'+(' 日志：'+path if path else '')) from err
    except ValueError as e:
        path=audio_failure_log(src,e)
        raise RuntimeError('音频容错提取失败：'+str(e)+('；日志：'+path if path else '')) from e
    note={'start':0,'end':actual,'status':'音轨解码异常；已容错提取，按可用时间戳补偿缺口；缺失语音无法恢复，局部字幕可能不准确'}
    if duration and actual<duration-2:
        note['uncovered_tail_seconds']=round(duration-actual,3)
        log(f'提示：仅提取到 {timestamp(actual)} / {timestamp(duration)}；尾段缺失不生成字幕')
    update(job,audio_warning='音频损坏，已容错提取；字幕可能缺失或局部不同步。详情见 ASR 报告。')
    log(f'容错提取成功：{timestamp(actual)} 可用音频时间轴；继续语音识别（原视频未修改）')
    return [note]+notes


def timestamp(sec):
    ms=max(0,round(float(sec)*1000));h,ms=divmod(ms,3600000);m,ms=divmod(ms,60000);ss,ms=divmod(ms,1000)
    return f'{h:02d}:{m:02d}:{ss:02d},{ms:03d}'

def segments_to_rows(data):
    rows=[];flags=[];last_end=0.
    for seg in data.get('segments',[]):
        text=str(seg.get('text','')).strip()
        if not text:continue
        try: start=float(seg['start']);end=float(seg['end'])
        except (KeyError,ValueError,TypeError):raise ValueError('识别结果缺少有效时间戳，请重试')
        if not math.isfinite(start) or not math.isfinite(end) or end<=start:raise ValueError('识别结果出现无效时间戳，请重试')
        words=[]
        for w in seg.get('words',[]):
            try: a,b=float(w['start']),float(w['end']);t=str(w['word'])
            except (KeyError,TypeError,ValueError):continue
            if t.strip() and math.isfinite(a) and math.isfinite(b) and b>=a:words.append((a,b,t))
        # If timestamps/text are missing or disagree, retain original segment; never invent timing.
        chunks=[]
        if words and re.sub(r'\s+','',''.join(w[2] for w in words))==re.sub(r'\s+','',text):
            current=[]
            for w in words:
                if current and (w[1]-current[0][0]>7 or len(''.join(x[2] for x in current)+w[2])>40 or w[0]-current[-1][1]>.9 or (current[-1][2].strip().endswith(('。','！','？','!','?')) and current[-1][1]-current[0][0]>=1.2)):
                    chunks.append((current[0][0],current[-1][1],''.join(x[2] for x in current).strip()));current=[]
                current.append(w)
            if current:chunks.append((current[0][0],current[-1][1],''.join(x[2] for x in current).strip()))
        else:chunks=[(start,end,text)]
        for a,b,t in chunks:
            a=max(0,a,last_end)
            if b<=a:
                if rows:
                    prev=rows[-1];rows[-1]=(prev[0],prev[1],prev[2]+' '+t);flags.append({'id':prev[0],'reason':'时间戳冲突，合并相邻文本'})
                    continue
                b=a+.001
            if round(b*1000)<=round(a*1000):b=(round(a*1000)+1)/1000
            ident=str(len(rows)+1);rows.append((ident,timestamp(a)+' --> '+timestamp(b),t));last_end=b
            if isinstance(seg.get('avg_logprob'),(int,float)) and seg['avg_logprob']<-1:flags.append({'id':ident,'reason':'识别平均对数概率偏低'})
            if isinstance(seg.get('no_speech_prob'),(int,float)) and seg['no_speech_prob']>.6:flags.append({'id':ident,'reason':'可能包含无语音区域'})
            if b-a>7:flags.append({'id':ident,'reason':'超过7秒；没有可靠词级切分时保留原时长'})
    if not rows:raise ValueError('未识别到可用语音字幕')
    return rows,flags

# The CLI defaults to scalar temperature=0. The Python API accepts a true fallback sequence.
ASR_POLICY='mlx-safe-227-v1'
ASR_CHUNK=120

def mlx_interpreter(exe):
    p=Path(exe)
    try:
        with p.open('rb') as f: first=f.readline(4096).decode('utf-8').strip()
        parts=shlex.split(first[2:]) if first.startswith('#!') else []
    except (OSError,UnicodeError,ValueError):parts=[]
    candidates=[]
    if parts:
        if Path(parts[0]).name=='env':
            rest=[x for x in parts[1:] if x!='-S'];found=shutil.which(rest[0]) if rest else None
            if found and 'python' in Path(found).name:candidates.append(found)
        elif 'python' in Path(parts[0]).name:candidates.append(parts[0])
    candidates.extend(str(p.parent/x) for x in ('python3','python'))
    candidates.append(sys.executable)
    for candidate in dict.fromkeys(candidates):
        if not Path(candidate).is_file():continue
        try:
            if subprocess.run([candidate,'-c','import mlx_whisper'],capture_output=True,timeout=25).returncode==0:return candidate
        except (OSError,subprocess.TimeoutExpired):pass
    raise RuntimeError('找到了 mlx_whisper，但没有找到可导入它的 Python；请确认 MLX 安装环境。')

def mlx_cached_model(repo):
    if Path(repo).is_dir():return str(Path(repo).resolve())
    hub=Path(os.environ.get('HF_HUB_CACHE',str(Path(os.environ.get('HF_HOME',str(Path.home()/'.cache/huggingface')))/'hub')))
    root=hub/('models--'+repo.replace('/','--'))
    def valid(p):return (p/'config.json').is_file() and any((p/w).is_file() for w in ('weights.npz','weights.safetensors','model.safetensors'))
    try:
        rev=(root/'refs/main').read_text().strip();p=root/'snapshots'/rev
        if valid(p):return str(p)
    except OSError:pass
    candidates=[p for p in (root/'snapshots').glob('*') if valid(p)]
    return str(max(candidates,key=lambda p:p.stat().st_mtime)) if candidates else repo

def asr_text_key(t):
    return re.sub(r'[\W_]+','',t,flags=re.UNICODE)

def asr_repetition(texts):
    # A legitimate isolated interjection is never rejected on its own.
    keys=[asr_text_key(str(t)) for t in texts];keys=[k for k in keys if k]
    previous=None;run=0
    for k in keys:
        run=run+1 if k==previous else 1;previous=k
        if len(k)<=8 and run>=6:return '连续六次相同短句或单字'
        if re.search(r'(.{1,16}?)\1{5,}',k):return '句内连续重复词组'
    if len(keys)>=10:
        k,n=Counter(keys).most_common(1)[0]
        if len(k)<=3 and n/len(keys)>=.75:return '同一短字占比过高'
    return None

def validate_asr_chunk(data,length):
    segs=data.get('segments')
    if not isinstance(segs,list):raise ValueError('识别结果缺少 segments')
    result=[];invalid=0;nonempty=0
    for s in segs:
        if not isinstance(s,dict):raise ValueError('识别段格式错误')
        text=str(s.get('text','')).strip()
        if not text:continue
        nonempty+=1
        try:a,b=float(s['start']),float(s['end'])
        except (KeyError,ValueError,TypeError):invalid+=1;continue
        if not math.isfinite(a) or not math.isfinite(b) or a<-.05 or b<=a or b>length+.6:invalid+=1;continue
        a=max(0,a);b=min(length,b)
        if b<=a:invalid+=1;continue
        result.append(dict(s,start=a,end=b,text=text))
    if invalid:raise ValueError(f'{invalid}/{nonempty} 条语音时间戳无效，需重试')
    issue=asr_repetition([s['text'] for s in result])
    if issue:raise ValueError(issue)
    return sorted(result,key=lambda s:(s['start'],s['end']))

def wav_slice(wav,out,start,end):
    # Exact PCM slicing, no additional decoding or video copies.
    with wave.open(str(wav),'rb') as inp:
        rate=inp.getframerate();a=round(start*rate);b=min(inp.getnframes(),round(end*rate));inp.setpos(a)
        with wave.open(str(out),'wb') as f:
            f.setparams(inp.getparams());f.writeframes(inp.readframes(b-a))

def standard_model_name(wm):
    return wm.rsplit('/',1)[-1].removeprefix('whisper-').removesuffix('-mlx')

def standard_model_cache(wm):
    return Path(os.environ.get('XDG_CACHE_HOME',str(Path.home()/'.cache')))/'whisper'/(wm+'.pt')

def engine_model(config,engine):
    wm=config.get('whisper_model','').strip() or 'small'
    if engine=='whisper':return 'small' if MAC_APP and (config.get('engine')=='auto' or wm==TURBO_REPO) else standard_model_name(wm)
    if MAC_APP and config.get('engine')=='auto':return TURBO_REPO
    return 'mlx-community/whisper-'+wm+'-mlx' if wm in ('base','small','medium') else wm

def asr_checkpoint(src,dest,wm,duration,policy=ASR_POLICY,chunk=None):
    meta={'policy':policy,'source':str(src.resolve()),'identity':file_identity(src),'destination':str(dest.resolve()),'model':wm,'duration':duration,'chunk':ASR_CHUNK if chunk is None else chunk}
    key=hashlib.sha256(json.dumps(meta,sort_keys=True).encode()).hexdigest()
    return state_dir()/'ASR Progress'/key,meta

def safe_mlx_transcribe(src,dest,wav,temp,wm,exe,job,primary='mlx'):
    with wave.open(str(wav),'rb') as f: duration=f.getnframes()/f.getframerate()
    if duration<=0:raise ValueError('音频为空')
    standard=standard_model_name(wm);standard_cache=standard_model_cache(standard)
    if primary=='whisper':
        if not checkpoint_valid(standard_cache,standard):raise RuntimeError('标准 Whisper 模型缓存缺失或校验失败：'+str(standard_cache))
        python=None;model=None;fallback=exe
        log('标准 Whisper CPU 安全识别 V2.2.9：前文继承=False；词级时间戳=False；多温度回退；120秒分段')
        log('使用已校验的本地模型：'+str(standard_cache))
    else:
        python=mlx_interpreter(exe);model=mlx_cached_model(wm);fallback=binary('whisper')
        log('MLX 安全识别 V2.2.9：前文继承=False；词级时间戳=False；多温度回退；120秒分段')
        log('使用已缓存模型：'+model if model!=wm else '使用模型：'+wm)
    folder,meta=asr_checkpoint(src,dest,('standard-cpu:'+standard) if primary=='whisper' else wm,duration,policy=ASR_POLICY+('-audio-recovered-v2' if job.get('audio_recovery') else ''))
    folder.mkdir(parents=True,exist_ok=True)
    pieces=[];count=math.ceil(duration/ASR_CHUNK)
    eta_progress(job,'audio',duration,0)
    for i in range(count):
        check_stop();a=i*ASR_CHUNK;b=min(duration,a+ASR_CHUNK);part=folder/f'{i:05d}.json';accepted=None
        if part.is_file():
            try:
                saved=json.loads(part.read_text());assert saved['meta']==meta and saved['index']==i
                accepted=validate_asr_chunk(saved['data'],b-a);log(f'恢复语音片段 {i+1}/{count}')
            except (OSError,ValueError,KeyError,TypeError,AssertionError):accepted=None
        if accepted is None:
            sample_start=time.monotonic()
            clip=temp/'clip.wav';wav_slice(wav,clip,a,b)
            result=temp/'clip.json';errors=[]
            options=[] if primary=='whisper' else [('MLX FP16',[python,str(Path(__file__).with_name('mlx_safe.py')),str(clip),model,str(result),'fp16']),('MLX FP32',[python,str(Path(__file__).with_name('mlx_safe.py')),str(clip),model,str(result),'fp32'])]
            # Only use already verified local standard Whisper weights. Never silently download a second model.
            if fallback and standard in WHISPER_SHA256 and checkpoint_valid(standard_cache,standard):
                options.append(('标准 Whisper CPU',[fallback,str(clip),'--model',standard,'--model_dir',str(standard_cache.parent),'--language','ja','--task','transcribe','-f','json','-o',str(temp),'--fp16','False','--device','cpu','--verbose','False','--condition_on_previous_text','False','--word_timestamps','False','--temperature_increment_on_fallback','0.2']))
            for label,args in options:
                check_stop();result.unlink(missing_ok=True);log(f'片段 {i+1}/{count}（{a:.0f}–{b:.0f}秒）：{label}')
                try:
                    run_cmd(args,job,'whisper',b-a,span=(a,b-a,duration))
                    accepted=validate_asr_chunk(json.loads(result.read_text(encoding='utf-8')),b-a)
                    break
                except (OSError,ValueError,RuntimeError) as e:
                    accepted=None;errors.append(label+'：'+str(e));log('识别异常，尝试下一方案：'+str(e))
            if accepted is None:
                raise RuntimeError(f'第 {i+1}/{count} 个识别片段（{a:.0f}–{b:.0f}秒）仍异常；已保存此前通过检查的片段，不进入翻译。'+'；'.join(errors))
            check_stop();atomic(part,json.dumps({'meta':meta,'index':i,'data':{'segments':accepted}},ensure_ascii=False,allow_nan=False))
            eta_sample(job,'audio',b-a,time.monotonic()-sample_start)
        eta_progress(job,'audio',duration,b)
        for seg in accepted:pieces.append(dict(seg,start=seg['start']+a,end=seg['end']+a))
        update(job,percent=100*b/duration,detail=f'已保存识别片段 {i+1}/{count}，{b:.0f}/{duration:.0f} 秒',eta=-1)
        log(f'识别片段 {i+1}/{count} 已保存（{b:.0f}/{duration:.0f} 秒）')
    issue=asr_repetition([x['text'] for x in pieces])
    if issue:raise RuntimeError('全片识别检查失败：'+issue+'；未进入翻译')
    if file_identity(src)!=meta['identity']:raise ValueError('原视频在识别时发生变化，未写入字幕')
    return {'segments':pieces},folder


# Turbo path: one cancellable subprocess, same scalar temperature as the tested CLI.
class TurboSession:
    def __init__(self,python,model,job):
        self.python=python;self.model=model;self.job=job;self.p=None;self.reader=None;self.offset=0;self.line_count=0;self.live_count=0;self.clip_length=None
    def __enter__(self):return self
    def __exit__(self,*exc):self.close()
    def close(self):
        p=self.p
        if p is None:return
        if p.poll() is None:
            p.terminate()
            try:p.wait(timeout=5)
            except subprocess.TimeoutExpired:p.kill();p.wait()
        if self.reader:self.reader.join(timeout=2)
        for stream in (p.stdin,p.stdout):
            if stream:stream.close()
        self.p=None;update(self.job,pid=None)
    def start(self):
        env=dict(os.environ,PYTHONUNBUFFERED='1',PYTHONIOENCODING='utf-8',PYTHONUTF8='1')
        self.p=subprocess.Popen([self.python,str(Path(__file__).with_name('mlx_turbo_worker.py')),self.model],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',bufsize=1,env=env)
        self.q=queue.Queue();p=self.p;q=self.q
        def read():
            try:
                for line in p.stdout:q.put(line.strip())
            finally:q.put(None)
        self.reader=threading.Thread(target=read,daemon=True);self.reader.start();update(self.job,pid=p.pid,last_output=time.time())
    def recognize(self,clip,result,retry=False):
        check_stop()
        if self.p is None:self.start()
        p=self.p;result.unlink(missing_ok=True);self.live_count=0
        try:
            p.stdin.write(json.dumps({'audio':str(clip),'output':str(result),'retry':retry,'language':self.job.get('asr_language','ja'),'tuning':{k:active_tuning().get(k,tuning.DEFAULTS[k]) for k in ('temperature','no_speech','previous')}})+'\n');p.stdin.flush()
        except (BrokenPipeError,OSError) as e:raise ProcessStalled('MLX Turbo 进程通信中断') from e
        timeout=active_tuning().get('timeout',TURBO_TIMEOUT/60)*60
        deadline=time.monotonic()+timeout;disk_next=time.monotonic()+15;rss_next=0
        while True:
            check_stop()
            now=time.monotonic()
            if self.job.get('benchmark') and now>=rss_next:
                rss_next=now+2
                try:
                    rss=float(subprocess.check_output(['ps','-o','rss=','-p',str(p.pid)],timeout=1).strip())/1024
                    update(self.job,peak_rss_mib=max(rss,self.job.get('peak_rss_mib',0)))
                except (OSError,ValueError,subprocess.SubprocessError):pass
            if now>=deadline:raise ProcessStalled(f'MLX Turbo 片段超过{timeout/60:g}分钟未完成')
            if now>=disk_next:guard_job_space(self.job);disk_next=now+15
            try:line=self.q.get(timeout=.3)
            except queue.Empty:
                if p.poll() is not None:raise ProcessStalled('MLX Turbo 进程异常退出')
                continue
            if line is None:raise ProcessStalled('MLX Turbo 进程意外结束')
            update(self.job,last_output=time.time())
            if line.startswith('LSS_RESULT '):
                reply=json.loads(line[len('LSS_RESULT '):])
                if not reply.get('ok'):raise RuntimeError(reply.get('error','MLX 识别失败'))
                return json.loads(result.read_text(encoding='utf-8'))
            if line:
                m=re.match(r'^\[([\d:.]+)\s*-->\s*([\d:.]+)\]\s*(.+)$',line)
                if m:
                    def seconds(t):
                        return sum(float(x)*60**i for i,x in enumerate(reversed(t.split(':'))))
                    a,b=seconds(m[1]),seconds(m[2]);limit=self.clip_length
                    if b>a and a>=0 and (limit is None or a<limit):
                        self.live_count+=1
                        if limit is not None:b=min(b,limit)
                        log(f'识别 #{self.line_count+self.live_count:05d} [{timestamp(self.offset+a)} → {timestamp(self.offset+b)}] {m[3]}')
                        update(self.job,detail=f'正在识别第 {self.line_count+self.live_count} 条：{m[3][:100]}')
                else:log(line)

TURBO_POLICY='turbo-cli-v2210-speed-v1'

def turbo_suspect_spans(segs):
    # Only repeated patterns / unusually long stock outro phrases trigger verification.
    # Never delete a phrase simply because it appears once in ordinary dialogue.
    spans=[];i=0
    stock={'ご視聴ありがとうございました','ご視聴ありがとうございます','チャンネル登録お願いします','字幕由'}
    while i<len(segs):
        k=asr_text_key(segs[i]['text']);j=i+1
        while j<len(segs) and asr_text_key(segs[j]['text'])==k:j+=1
        group=segs[i:j];length=sum(x['end']-x['start'] for x in group)
        repeated=(j-i>=3 and length>=12) or (j-i>=6 and len(k)<=8)
        if repeated or (k in stock and length>=15) or re.search(r'(.{1,16}?)\1{5,}',k):
            spans.append((group[0]['start'],group[-1]['end']))
        i=j
    if not spans and asr_repetition([x['text'] for x in segs]) and segs:spans=[(segs[0]['start'],segs[-1]['end'])]
    merged=[]
    for a,b in sorted(spans):
        if merged and a<=merged[-1][1]+.05:merged[-1]=(merged[-1][0],max(merged[-1][1],b))
        else:merged.append((a,b))
    return merged

def turbo_validate(data,length):
    # Validate timestamp structure separately so repetition can be repaired locally.
    segs=data.get('segments')
    if not isinstance(segs,list):raise ValueError('识别结果缺少 segments')
    clean=[]
    for seg in segs:
        if not isinstance(seg,dict):raise ValueError('识别段格式错误')
        text=str(seg.get('text','')).strip()
        if not text:continue
        a,b=float(seg['start']),float(seg['end'])
        if not math.isfinite(a) or not math.isfinite(b) or a<-.05 or b<=a or a>=length or b>length+.6:raise ValueError('异常识别时间戳')
        clean.append(dict(seg,start=max(0,a),end=min(length,b),text=text))
    return sorted(clean,key=lambda x:(x['start'],x['end']))

def turbo_speed_segments(data,length):
    # No model retry or semantic censorship. Retain usable raw cues, report only structural problems.
    segs=data.get('segments')
    if not isinstance(segs,list):raise ValueError('识别结果缺少 segments')
    accepted=[];invalid=[]
    for x in segs:
        if not isinstance(x,dict):invalid.append({'text':str(x),'reason':'段格式异常'});continue
        text=str(x.get('text','')).strip()
        if not text:continue
        try:a,b=float(x['start']),float(x['end'])
        except (ValueError,KeyError,TypeError):a=b=float('nan')
        if not math.isfinite(a) or not math.isfinite(b) or b<=max(0,a) or a>=length:
            invalid.append({'text':text,'reason':'时间戳无效，未写入 SRT'});continue
        if a<0 or b>length:
            invalid.append({'text':text,'reason':'时间戳超出片段，已限制到片段边界'})
        accepted.append(dict(x,start=max(0,a),end=min(length,b),text=text))
    return sorted(accepted,key=lambda x:(x['start'],x['end'])),invalid


def turbo_transcribe(src,dest,wav,temp,wm,exe,job):
    with wave.open(str(wav),'rb') as f:duration=f.getnframes()/f.getframerate()
    if duration<=0:raise ValueError('音频为空')
    python=mlx_interpreter(exe);model=mlx_cached_model(wm)
    cfg=dict(tuning.DEFAULTS,**active_tuning());chunk=cfg['chunk']
    log(f'MLX Turbo GPU：分段 {chunk} 秒；temperature={cfg["temperature"]}；前文继承={cfg["previous"]}；静音阈值={cfg["no_speech"]}；不回退 CPU')
    log('使用已缓存模型：'+model if model!=wm else '使用模型：'+wm)
    language=job.get('asr_language','ja');policy=TURBO_POLICY+('-lang-'+language if language!='ja' else '')+('-audio-recovered-v2' if job.get('audio_recovery') else '');
    keys=('chunk','temperature','no_speech','previous')
    if any(cfg[k]!=tuning.DEFAULTS[k] for k in keys):policy+='-cfg-'+tuning.fingerprint(cfg,keys)
    folder,meta=asr_checkpoint(src,dest,wm,duration,policy=policy,chunk=chunk);folder.mkdir(parents=True,exist_ok=True)
    count=math.ceil(duration/chunk);pieces=[];notes=[]
    eta_progress(job,'audio',duration,0)
    with TurboSession(python,model,job) as session:
        for i in range(count):
            check_stop();a=i*chunk;b=min(duration,a+chunk);length=b-a;part=folder/f'{i:05d}.json';accepted=None;local_notes=[]
            if part.is_file():
                try:
                    saved=json.loads(part.read_text());assert saved['meta']==meta and saved['index']==i
                    accepted,invalid=turbo_speed_segments(saved['data'],length);assert not invalid
                    local_notes=saved.get('notes',[]);log(f'恢复 Turbo 片段 {i+1}/{count}（{len(accepted)} 条）')
                except (OSError,ValueError,KeyError,TypeError,AssertionError):accepted=None
            if accepted is None:
                sample_start=time.monotonic()
                clip=temp/'turbo.wav';result=temp/'turbo.json';wav_slice(wav,clip,a,b)
                log(f'片段 {i+1}/{count}（{timestamp(a)}–{timestamp(b)}）：MLX Turbo GPU');update(job,detail=f'Turbo 识别 {i+1}/{count}',last_output=time.time())
                session.offset=a;session.line_count=len(pieces);session.clip_length=length;session.live_count=0
                for attempt in range(cfg['retries']+1):
                    try:raw=session.recognize(clip,result);break
                    except ProcessStalled as e:
                        if attempt>=cfg['retries']:raise
                        log(str(e)+'；重启同一 GPU 模型，重试当前片段')
                        session.close();check_stop()
                accepted,invalid=turbo_speed_segments(raw,length)
                for lo,hi in turbo_suspect_spans(accepted):
                    local_notes.append({'start':a+lo,'end':a+hi,'status':'疑似重复幻觉；原文保留，未复核'})
                    log(f'提示：{timestamp(a+lo)}–{timestamp(a+hi)} 疑似重复；保留原文，继续识别')
                if invalid:
                    local_notes.append({'start':a,'end':b,'status':'时间戳格式提示','details':invalid})
                    log(f'时间戳格式提示 {len(invalid)} 条；不重跑')
                if not session.live_count:
                    for n,x in enumerate(accepted,len(pieces)+1):
                        log(f'识别 #{n:05d} [{timestamp(a+x["start"])} → {timestamp(a+x["end"])}] {x["text"]}')
                check_stop();atomic(part,json.dumps({'meta':meta,'index':i,'data':{'segments':accepted},'notes':local_notes},ensure_ascii=False,allow_nan=False))
                eta_sample(job,'audio',length,time.monotonic()-sample_start)
            eta_progress(job,'audio',duration,b)
            notes.extend(local_notes);pieces.extend(dict(x,start=x['start']+a,end=x['end']+a) for x in accepted)
            update(job,percent=100*b/duration,done=len(pieces),detail=f'已保存 {i+1}/{count} 片段 · 累计 {len(pieces)} 条字幕 · {timestamp(b)} / {timestamp(duration)}',eta=-1)
            log(f'识别片段 {i+1}/{count} 已保存，累计 {len(pieces)} 条（{timestamp(b)} / {timestamp(duration)}）')
    if file_identity(src)!=meta['identity']:raise ValueError('原视频在识别时发生变化，未写入字幕')
    return {'segments':pieces,'repair_notes':notes,'policy':policy},folder

def simplified_texts(texts):
    # Only transform text, never timing. macOS ships ICU through CoreFoundation.
    if not texts:return []
    separator='\n\u0001\n'
    if any(separator in x for x in texts):raise ValueError('字幕包含异常分隔字符')
    source=separator.join(texts)
    if sys.platform=='darwin':
        import ctypes as c
        cf=c.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
        P=c.c_void_p; I=c.c_long; U=c.c_uint32; B=c.c_ubyte
        for name,args,result in [('CFStringCreateWithCString',[P,c.c_char_p,U],P),('CFStringCreateMutableCopy',[P,I,P],P),('CFStringTransform',[P,P,P,B],B),('CFStringGetLength',[P],I),('CFStringGetMaximumSizeForEncoding',[I,U],I),('CFStringGetCString',[P,P,I,U],B),('CFRelease',[P],None)]:
            fn=getattr(cf,name);fn.argtypes=args;fn.restype=result
        encoding=0x08000100;refs=[]
        try:
            for raw in (source.encode('utf-8'),b'Traditional-Simplified'):
                ref=cf.CFStringCreateWithCString(None,raw,encoding)
                if not ref:raise RuntimeError('无法创建简繁转换字符串')
                refs.append(ref)
            mutable=cf.CFStringCreateMutableCopy(None,0,refs[0])
            if not mutable:raise RuntimeError('无法创建转换缓冲区')
            refs.append(mutable)
            if not cf.CFStringTransform(mutable,None,refs[1],0):raise RuntimeError('系统简繁转换失败')
            n=cf.CFStringGetMaximumSizeForEncoding(cf.CFStringGetLength(mutable),encoding)+1
            buf=c.create_string_buffer(n)
            if not cf.CFStringGetCString(mutable,buf,n,encoding):raise RuntimeError('系统简繁转换输出失败')
            result=buf.value.decode('utf-8')
        finally:
            for ref in reversed(refs):cf.CFRelease(ref)
    else:
        exe=binary('uconv')
        if not exe:raise RuntimeError('缺少本地 ICU 简繁转换工具')
        result=subprocess.run([exe,'-x','Traditional-Simplified'],input=source,encoding='utf-8',capture_output=True,check=True,timeout=60).stdout
    parts=result.split(separator)
    if len(parts)!=len(texts):raise RuntimeError('简繁转换改变字幕边界，未写入')
    return parts

def transcribe(src,dest,config,job):
    engine,exe=resolve_engine(config)
    mode=config.get('task_mode','both');language=mode if asr_mode(mode) else 'ja'
    update(job,asr_language=language)
    if language!='ja' and (engine!='mlx' or engine_model(config,engine)!=TURBO_REPO):raise RuntimeError('多语言识别需要现有 MLX Large V3 Turbo GPU 模型，不自动回退 CPU。')
    ff=binary('ffmpeg')
    if not ff: raise RuntimeError('未找到 ffmpeg，请先安装或将其加入 PATH')
    # Free translation model before speech recognition (best effort).
    if language=='ja':
        try: api('/api/generate',{'model':config['model'],'prompt':'','keep_alive':0},timeout=10)
        except Exception: pass
    wm=engine_model(config,engine)
    if engine=='whisper':
        cache=Path(os.environ.get('XDG_CACHE_HOME',str(Path.home()/'.cache')))/'whisper'/(wm+'.pt')
        log(f'语音模型缓存：{cache}' if cache.is_file() else f'尚未检测到 {wm} 模型缓存，Whisper 首次运行将下载；已有缓存仍需由 Whisper 校验')
    else:log('MLX 本地模型已找到' if mlx_cached_model(wm)!=wm else 'MLX 模型首次使用时可能需要下载 Hugging Face 权重')
    scratch=state_dir()/'Scratch' if MAC_APP else None
    if scratch:scratch.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='lss-work-',dir=scratch) as tmp:
        temp=Path(tmp); wav=temp/'speech.wav'
        update(job,stage='提取音频'); duration=media_duration(src); update(job,media_seconds=duration,scratch_path=str(temp))
        if MAC_APP:guard_space(temp,math.ceil((duration or 0)*32000)+120*32000)
        audio_notes=extract_audio(src,wav,ff,job,duration)
        update(job,stage='Whisper '+source_label(language)+'识别'); log(f'{src.name}：{engine} / {wm}（识别阶段可能较长）')
        checkpoint=None
        if engine=='mlx' and wm==TURBO_REPO:
            data,checkpoint=turbo_transcribe(src,dest,wav,temp,wm,exe,job)
        elif engine=='mlx':
            data,checkpoint=safe_mlx_transcribe(src,dest,wav,temp,wm,exe,job)
        elif MAC_APP:
            data,checkpoint=safe_mlx_transcribe(src,dest,wav,temp,wm,exe,job,primary='whisper')
        else:
            args=[exe,str(wav),'--model',wm,'--language','ja','--task','transcribe','-f','json','-o',str(temp),'--word_timestamps','False','--condition_on_previous_text','False','--temperature_increment_on_fallback','0.2','--fp16','False','--verbose','False']
            if sys.platform=='win32':args+=['--device','cpu']
            run_cmd(args,job,'whisper',duration);data=json.loads((temp/'speech.json').read_text(encoding='utf-8'))
            issue=asr_repetition([x.get('text','') for x in data.get('segments',[])])
            if issue:raise RuntimeError('识别结果严重异常：'+issue+'；未进入翻译')
        rows,flags=segments_to_rows(data);log(f'{source_label(language)}识别完成：{len(rows)} 条字幕，识别提示 {len(flags)} 项')
        texts=[x[2] for x in rows]
        if language in ('zh','yue'):
            texts=simplified_texts(texts)
        update(job,asr_flags=flags)
        check_stop()
        if dest.exists(): raise FileExistsError('识别输出已存在，未覆盖')
        atomic(dest,render(rows,texts));atomic(dest.with_suffix('.asr.json'),json.dumps({'flags':flags,'language':language,'policy':data.get('policy',ASR_POLICY),'audio_warning':job.get('audio_warning'),'repair_notes':audio_notes+data.get('repair_notes',[]),'tuning':dict(tuning.DEFAULTS,**active_tuning())},ensure_ascii=False))
        if checkpoint:shutil.rmtree(checkpoint,ignore_errors=True)

def stem(p):
    s=p.stem
    if p.suffix.lower()=='.srt':
        s=re.sub(r'\.(ja|jp|jpn|japanese)$','',s,flags=re.I)
    return s

def source_srt(p):
    return p.suffix.lower()=='.srt' and not re.search(r'\.(zh|zho|chs|cht|chi|cn|en|eng|yue|auto|asr|preview|bilingual)(\.|$)',p.stem,re.I)

def collect(paths):
    found=set()
    for x in paths:
        p=Path(x).expanduser().resolve()
        if p.is_dir():
            found.update(f.resolve() for f in p.rglob('*') if f.is_file() and f.suffix.lower() in EXT and not any(part.startswith('.') for part in f.relative_to(p).parts))
        elif p.is_file() and p.suffix.lower() in EXT: found.add(p)
        else: raise ValueError('找不到支持的文件：'+str(p))
    videos=sorted(p for p in found if p.suffix.lower()!='.srt')
    keys={(p.parent,p.stem) for p in videos}; ss={}
    for p in sorted(found):
        if source_srt(p) and (p.parent,stem(p)) not in keys:
            k=(p.parent,stem(p)); old=ss.get(k)
            if old is None or p.stem.lower().endswith(('.ja','.jpn','.jp','.japanese')): ss[k]=p
    if len(keys)!=len(videos): raise ValueError('同一目录中存在同名不同格式的视频，请分别处理，避免字幕覆盖')
    return sorted(videos+list(ss.values()))

def output_paths(p,outdir,mode='ja'):
    folder=p.parent if not outdir else Path(outdir).expanduser().resolve()/(p.parent.name+'-'+hashlib.sha256(str(p.parent).encode()).hexdigest()[:8])
    folder.mkdir(parents=True,exist_ok=True)
    return folder/(stem(p)+ASR_SUFFIX.get(mode,'.ja.srt')),folder/(stem(p)+'.zh.srt')

def wrap_chinese(t,limit=22):
    t=' '.join(t.split());out=[]
    while len(t)>limit:
        cut=next((i+1 for i in range(limit-1,max(0,limit-8),-1) if t[i] in '，。！？；、： '),limit)
        out.append(t[:cut].strip());t=t[cut:].strip()
    if t:out.append(t)
    # Preserve words rather than silently dropping text; overlong cues are flagged.
    return '\n'.join(out)

def bilingual_rows(rows,cn):
    # One cue contains both languages, in reading order: Chinese above Japanese.
    return [wrap_chinese(b[2])+'\n'+a[2] for a,b in zip(rows,cn)]

def write_bilingual(zh,rows,cn):
    text=bilingual_rows(rows,cn)
    expected=[(r[0],r[1],t) for r,t in zip(rows,text)]
    i=0
    while True:
        suffix='.bilingual.srt' if i==0 else ('.cn-first.bilingual.srt' if i==1 else f'.cn-first-{i}.bilingual.srt')
        p=zh.with_name(zh.stem+suffix)
        if not p.exists():
            atomic(p,render(rows,text));return p
        try:
            if read_srt(p)[0]==expected:return p
        except (ValueError,OSError):pass
        # Preserve older Japanese-first or manually edited bilingual files.
        i+=1

def finalize_outputs(ja,zh,job,model):
    rows,_=read_srt(ja);cn,_=read_srt(zh)
    if [r[:2] for r in rows]!=[r[:2] for r in cn]:raise ValueError('输出编号或时间轴不一致')
    report=zh.with_name(zh.stem+'.quality.json')
    flags=[]; repair_notes=[]; asr=ja.with_suffix('.asr.json')
    if asr.exists():
        try:
            asr_info=json.loads(asr.read_text(encoding='utf-8'));flags+=asr_info.get('flags',[]);repair_notes=asr_info.get('repair_notes',[])
        except Exception:pass
    for a,b in zip(rows,cn):
        text=b[2];begin,end=a[1].split('-->',1);duration=(clock_seconds(end.strip().split()[0]) or 0)-(clock_seconds(begin.strip()) or 0)
        reasons=suspicious(a[2],text)
        if ''.join(text.split())==PENDING_ZH:reasons.append('未能译出：请人工核对日语原文')
        elif any(e.get('id')==a[0] for e in job.get('audit',{}).get('rescue_events',[])):reasons.append('初译未通过检查，备用翻译或审校结果需人工核对')
        if duration>7:reasons.append('显示超过7秒')
        if 0<duration<1:reasons.append('显示不足1秒，双语可能难以阅读')
        if len(''.join(text.split()))>44:reasons.append('中文字幕可能超过两行')
        if duration>0 and len(''.join(text.split()))/duration>12:reasons.append('阅读速度偏快')
        try:validate_text(a[2],text)
        except ValueError as e:reasons.append(str(e))
        flags.extend({'id':a[0],'reason':r} for r in reasons)
    dual=write_bilingual(zh,rows,cn)
    if not report.exists():atomic(report,json.dumps({'model':model,'count':len(rows),'format_pass':True,'flags':flags,'asr_repair_notes':repair_notes,'audit':job.get('audit',{}),'note':'提示不等于确定错误；没有音频人工核听或人工译文验证'},ensure_ascii=False,indent=2))
    update(job,dual_output=str(dual),report_output=str(report),quality_flags=len(flags),audit_changes=len(job.get('audit',{}).get('changed',[])))
    log(f'成品：日中双语字幕及质量提示（{len(flags)} 项）；未译出 {sum("".join(b[2].split())==PENDING_ZH for b in cn)} 条')

def new_translation_path(zh):
    i=1
    while True:
        p=zh.with_name(zh.stem+f'.v22-{i}.srt')
        if not p.exists():return p
        i+=1

def state_dir():
    return Path.home()/'Library/Application Support/Local Subtitle Studio Mac' if MAC_APP else ROOT/'State'

def history_store():return History(state_dir())

def history_digest(p):
    try:return history_store().fingerprint(p,check_stop)
    except (Stopped,ValueError):raise
    except Exception as e:log('历史指纹暂不可用：'+str(e));return None

def history_lookup(digest,mode):
    if not digest:return None
    try:return history_store().get(digest,mode)
    except Exception as e:log('历史查询失败：'+str(e));return None

def historical_source(p,ja,mode):
    if not MAC_APP or p.suffix.lower()=='.srt':return None
    # Preflight only hashes if a historical result has matching file size.
    try:
        h=history_store()
        if not h.possible(p,mode):return None
        return h.get(h.fingerprint(p),mode)
    except Exception as e:log('历史预检暂不可用：'+str(e));return None

def history_restore(record,dest,job=None):
    history_store().restore(dest,record['subtitle'])
    if record['report'] and not dest.with_suffix('.asr.json').exists():
        history_store().restore(dest.with_suffix('.asr.json'),record['report'])
    if job is not None and record['status']=='部分完成':update(job,audio_warning=record['warning'] or '历史字幕部分完成')
    log('历史字幕已恢复，无需重新识别或翻译：'+str(dest))

def history_record(j,p,mode,digest,output,action):
    if not MAC_APP:return
    try:
        duration=j.get('media_seconds')
        if duration is None and asr_mode(mode) and j.get('stage') in ETA_TERMINAL and output and Path(output).is_file():
            duration=media_duration(p)
        if duration is None and digest:
            previous=history_lookup(digest,mode)
            if previous:duration=previous['duration']
        lines=j.get('total') or j.get('done') or 0
        report=None
        if output and asr_mode(mode):
            rp=Path(output).with_suffix('.asr.json')
            if rp.is_file():report=rp.read_bytes()
        samples=j.get('eta_samples',[]);units=sum(x[2] for x in samples);seconds=sum(x[3] for x in samples)
        history_store().record(digest,mode,p,output,j['stage'],action,duration,lines,j.get('audio_warning'),max(0,time.time()-j.get('started',time.time())),units,seconds,j.get('error'),report)
    except Exception as e:log('历史记录写入失败（字幕仍保留）：'+str(e))

def queue_file(mode='both'):return state_dir()/(f'pending-{mode}-queue.json' if asr_mode(mode) else 'pending-queue.json')

def file_identity(p):
    st=p.stat();return {'size':st.st_size,'mtime_ns':st.st_mtime_ns}

def read_pending(mode='both'):
    f=queue_file(mode)
    if not f.exists():return None
    q=json.loads(f.read_text(encoding='utf-8'))
    if not isinstance(q,dict) or q.get('version')!=1 or not isinstance(q.get('tasks'),list) or not isinstance(q.get('config'),dict):raise ValueError('任务记录损坏；原字幕和翻译缓存未删除')
    return q

def save_pending(q):
    f=queue_file(q['config'].get('task_mode','both'))
    if all(t.get('status')=='complete' for t in q['tasks']):f.unlink(missing_ok=True)
    else:atomic(f,json.dumps(q,ensure_ascii=False,indent=2))

def collect_for_mode(paths,config):
    files=collect(paths);mode=config.get('task_mode','both')
    if asr_mode(mode):return [p for p in files if p.suffix.lower()!='.srt']
    if mode=='translate':
        result=[]
        for p in files:
            ja,_=output_paths(p,config.get('output',''))
            if has_source_srt(p,ja,config) or (MAC_APP and historical_source(p,ja,'ja')):result.append(p)
        if not result:raise ValueError('没有找到已有日语 SRT；请先执行日语识别。')
        return result
    return files

def make_queue(paths,config):
    files=collect_for_mode(paths,config)
    if not files:raise ValueError('没有找到可处理的文件')
    tasks=[]
    for p in files:
        ja,zh=output_paths(p,config['output'],config.get('task_mode','both'))
        if not asr_mode(config.get('task_mode')) and config.get('retranslate') and zh.exists():zh=new_translation_path(zh)
        tasks.append({'file':str(p),'identity':file_identity(p),'ja':str(ja),'zh':str(zh),'status':'pending'})
    q={'version':1,'config':config,'tasks':tasks,'created':time.time(),'speed_revision':1}
    save_pending(q);return q

def pending_summary(mode='both'):
    try:q=read_pending(mode)
    except (ValueError,OSError) as e:return {'error':str(e),'count':0}
    if not q:return None
    tasks=[]
    for t in q['tasks']:
        if t.get('status')=='complete':continue
        item={'name':Path(t['file']).name,'path':t['file'],'done':0,'total':None,'status':t.get('status')}
        try:
            ja,zh=Path(t['ja']),Path(t['zh']);rows,digest=read_srt(ja);item['total']=len(rows)
            if asr_mode(q['config'].get('task_mode')):
                item['done']=len(rows);tasks.append(item);continue
            model=q['config']['model'];cache=translation_cache(zh,model,q['config'].get('tuning',{}))
            if zh.exists() and [r[:2] for r in read_srt(zh)[0]]==[r[:2] for r in rows]:item['done']=len(rows)
            elif cache.exists():
                c=json.loads(cache.read_text(encoding='utf-8'))
                if c.get('sha256')==digest and c.get('model')==model:item['done']=len(c['translations'])
        except (ValueError,OSError,KeyError,TypeError):pass
        tasks.append(item)
    return {'count':len(tasks),'tasks':tasks,'mode':q['config'].get('task_mode','both')}

def cleanup_scratch():
    # Only our own scratch root; never touch imported videos, subtitles, or caches.
    root=state_dir()/'Scratch'
    if not root.is_dir() or root.is_symlink():return
    for p in root.iterdir():
        if p.name.startswith('lss-work-') and p.is_dir() and not p.is_symlink():shutil.rmtree(p,ignore_errors=True)

def has_source_srt(p,ja,config):
    if config.get('task_mode') in ASR_SUFFIX:return ja.is_file()
    if p.suffix.lower()=='.srt':return True
    candidates=[ja]+[p.with_name(p.stem+x) for x in ('.ja.srt','.jpn.srt','.jp.srt','.japanese.srt')]
    if any(x.is_file() for x in candidates):return True
    if config.get('reuse_plain'):
        try:
            rr,_=read_srt(p.with_suffix('.srt'))
            return sum(bool(re.search(r'[\u3041-\u30fa]',r[2])) for r in rr)>=min(3,len(rr))
        except (ValueError,OSError):pass
    return False

# Official OpenAI Whisper multilingual checkpoint hashes (whisper/__init__.py).
WHISPER_SHA256={'base':'ed3a0b6b1c0edf879ad9b11b1af5a0e6ab5db9205f891f668f8b0e6c6326e34e','small':'9ecf779972d90ba49c06d968637d720dd632c55bbf19d441fb42bf17a411e794','medium':'345ae4da62f9b3d59415adc60127b97c714f32e89e936602e85993674d08dcb1'}
VERIFIED_CHECKPOINTS={}
def checkpoint_valid(p,model):
    if not p.is_file():return False
    expected=WHISPER_SHA256.get(model)
    if not expected:return True # backend will verify unsupported/custom models
    ident=file_identity(p);key=(str(p),expected,ident['size'],ident['mtime_ns'])
    if key in VERIFIED_CHECKPOINTS:return VERIFIED_CHECKPOINTS[key]
    h=hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda:f.read(4*1024*1024),b''):h.update(chunk)
    valid=h.hexdigest()==expected and file_identity(p)==ident
    VERIFIED_CHECKPOINTS[key]=valid
    return valid

def preflight(files,config,planned=None):
    if not files:raise ValueError('没有找到可处理的文件')
    mode=config.get('task_mode','both')
    if not asr_mode(mode) and not MAC_APP:
        models={m.get('name',m.get('model')) for m in api('/api/tags').get('models',[])}
        if config['model'] not in models:raise ValueError('翻译模型未安装，请先点击下载 4B 翻译模型')
    recognition=False;translation=False
    for i,p in enumerate(files):
        ja,zh=(Path(planned[i]['ja']),Path(planned[i]['zh'])) if planned else output_paths(p,config['output'],mode)
        try:
            with tempfile.NamedTemporaryFile(prefix='.lss-write-test-',dir=ja.parent):pass
        except OSError as e:raise PermissionError('不能写入字幕目录，请在可选设置选择可写目录：'+str(zh.parent)) from e
        missing=not has_source_srt(p,ja,config)
        if missing and MAC_APP and historical_source(p,ja,mode if asr_mode(mode) else 'ja'):missing=False
        if mode=='translate' and missing:raise ValueError('缺少日语字幕，请先生成：'+p.name)
        recognition|=missing
        if MAC_APP and not asr_mode(mode):
            source=existing_source(p,ja,config)
            old=historical_source(p,ja,'ja') if source is None and not missing else None
            known=False
            if not config.get('retranslate'):
                if zh.exists():known=True
                elif source or old:
                    try:
                        d=hashlib.sha256(source.read_bytes() if source else old['subtitle']).hexdigest()
                        known=bool(history_lookup(d,'translate'))
                    except Exception:pass
            translation|=not known
    if translation:
        models={m.get('name',m.get('model')) for m in api('/api/tags').get('models',[])}
        if config['model'] not in models:raise RuntimeError('翻译模型未安装，请先点击下载 4B 翻译模型')
    if not recognition:return []
    engine,_=resolve_engine(config)
    if mode in ASR_SUFFIX and (engine!='mlx' or engine_model(config,engine)!=TURBO_REPO):raise RuntimeError('多语言识别需要 MLX Large V3 Turbo GPU 模型。')
    if mode in ('zh','yue'):simplified_texts(['繁體中文'])
    if not binary('ffmpeg'):raise RuntimeError('视频识别需要 FFmpeg；已有日语 SRT 可直接翻译')
    wm=engine_model(config,engine)
    if engine=='whisper':
        cache=Path(os.environ.get('XDG_CACHE_HOME',str(Path.home()/'.cache')))/'whisper'/(wm+'.pt')
        if MAC_APP and not checkpoint_valid(cache,wm):raise RuntimeError('标准 Whisper 缓存缺失或校验失败，请先安装对应模型：'+str(cache))
        if not cache.is_file():return [f'首次使用 {wm} 语音模型，可能需要下载；下载后可以离线重复使用。']
        if not checkpoint_valid(cache,wm):return [f'{wm} 语音模型缓存未通过完整性校验，继续时 Whisper 将尝试重新下载。']
    elif engine=='mlx':
        if mlx_cached_model(wm)==wm and not Path(wm).is_dir():return ['尚未确认 MLX 语音模型缓存完整，首次使用可能需要下载。']
    return []

def inherited_audio_warning(src):
    try:
        d=json.loads(Path(src).with_suffix('.asr.json').read_text(encoding='utf-8'))
        if d.get('audio_warning'):return d['audio_warning']
        if any('音轨解码异常' in n.get('status','') or '分段音频不可用' in n.get('status','') for n in d.get('repair_notes',[]) if isinstance(n,dict)):
            return '原语音字幕来自损坏音频的容错提取，可能不完整。'
    except (OSError,ValueError,TypeError,AttributeError):pass
    return None

def result_stage(j,normal='完成'):
    return '部分完成' if j.get('audio_warning') else normal

def existing_source(p,ja,config):
    if config.get('task_mode') in ASR_SUFFIX:return ja if ja.is_file() else None
    if p.suffix.lower()=='.srt':return p
    candidates=[p.with_name(p.stem+suffix) for suffix in ('.ja.srt','.jpn.srt','.jp.srt','.japanese.srt')]
    plain=p.with_suffix('.srt')
    if config.get('reuse_plain') and plain.is_file():
        try:
            rr,_=read_srt(plain)
            if sum(bool(re.search(r'[\u3041-\u30fa]',r[2])) for r in rr)>=min(3,len(rr)):candidates.append(plain)
        except Exception:pass
    return next((x for x in [ja]+candidates if x.is_file()),None)

def scan_eta_jobs(jobs,entries,config,cancel):
    # Metadata only; runs in a separate thread, never delays recognition or changes files.
    mode=config.get('task_mode','both')
    if mode not in (*ASR_MODES,'translate'):return
    kind='audio' if asr_mode(mode) else 'lines'
    for i,j in enumerate(jobs):
        if cancel.is_set():return
        total=None;done=0
        try:
            p=Path(j['file']);t=entries[i] if entries else None
            # Actual Mac runs always have a planned queue with exact output paths.
            if t is None:continue
            ja,zh=Path(t['ja']),Path(t['zh']);src=existing_source(p,ja,config)
            if asr_mode(mode):
                cached=history_store().cached(p) if MAC_APP and not src else None
                total=0 if src or history_lookup(cached,mode) else media_duration(p)
            elif src:
                rows,digest=read_srt(src);total=len(rows)
                if MAC_APP and not config.get('retranslate') and not zh.exists() and history_lookup(digest,'translate'):done=total
                if zh.exists():
                    old,_=read_srt(zh)
                    if [r[:2] for r in old]==[r[:2] for r in rows]:done=total
                else:
                    model=config['model'];cache=translation_cache(zh,model,config.get('tuning',{}))
                    if cache.exists():
                        c=json.loads(cache.read_text(encoding='utf-8'));vals=c.get('translations')
                        if c.get('sha256')==digest and c.get('model')==model and isinstance(vals,list) and len(vals)<=total and all(isinstance(v,str) and v.strip() for v in vals):done=len(vals)
        except (OSError,ValueError,TypeError,KeyError,AttributeError):pass
        with LOCK:
            if not cancel.is_set() and not j.get('eta_actual') and j.get('stage') not in ETA_TERMINAL:
                j.update(eta_kind=kind,eta_total=total,eta_done=done)

def worker(paths,config,pending=None,scan_eta=False):
    eta_cancel=threading.Event()
    TUNING_LOCAL.config=config.get('tuning',{})
    try:
        entries=[t for t in pending['tasks'] if t.get('status')!='complete'] if pending else []
        files=[Path(t['file']) for t in entries] if pending else collect_for_mode(paths,config)
        if not files: raise ValueError('没有找到可处理的音视频或 SRT')
        jobs=[{'file':str(p),'name':p.name,'stage':'排队','done':0,'total':0} for p in files]
        mode=config.get('task_mode','both')
        historical=None
        if MAC_APP and not any(config.get('tuning',{}).get(k,tuning.DEFAULTS[k])!=tuning.DEFAULTS[k] for k in ('chunk','batch','num_ctx','temperature','previous','no_speech')):
            try:historical=history_store().rate(mode)
            except Exception as e:log('历史速度不可用：'+str(e))
        with LOCK: STATE.update(jobs=jobs,batch_started=time.time(),batch_finished=None,eta_mode=mode,history_rate=historical,active_tuning=config.get('tuning',tuning.DEFAULTS),benchmark_id=None)
        if scan_eta and entries and mode in (*ASR_MODES,'translate'):
            threading.Thread(target=scan_eta_jobs,args=(jobs,entries,config,eta_cancel),daemon=True).start()
        if asr_mode(mode):log(f'仅{source_label(mode)}识别：不启动翻译模型；批量生成 {ASR_SUFFIX.get(mode,".ja.srt")}')
        else:
            available=None if MAC_APP else {x.get('name',x.get('model')) for x in api('/api/tags').get('models',[])}
            log('翻译模型：'+config['model']+'；备用模型：'+str(config.get('review_model') or '无')+'；独立审校：'+('开启' if config.get('review_enabled',True) and config.get('review_model') else '关闭'))
            if available is not None and config['model'] not in available: raise RuntimeError('模型尚未下载：ollama pull '+config['model'])
        for index,(p,j) in enumerate(zip(files,jobs)):
            if STOP.is_set():break
            t=entries[index] if pending else None
            digest=None;history_mode=mode;history_output=None;action='新生成'
            try:
                if t is not None:
                    if file_identity(p)!=t['identity']:raise ValueError('原文件已变化，不能安全恢复；请重新导入')
                    ja,zh=Path(t['ja']),Path(t['zh']);t['status']='running';save_pending(pending)
                else:
                    ja,zh=output_paths(p,config['output'],config.get('task_mode','both'))
                    if not asr_mode(mode) and config.get('retranslate') and zh.exists():zh=new_translation_path(zh)
                update(j,output=None if asr_mode(mode) else str(zh),started=time.time(),stage='准备处理',ja_output=str(ja),asr_language=mode if asr_mode(mode) else 'ja')
                guard_job_space(j)
                src=existing_source(p,ja,config)
                history_mode=mode if asr_mode(mode) else 'translate'
                history_output=ja if asr_mode(mode) else zh
                media_digest=None
                if MAC_APP and p.suffix.lower()!='.srt':
                    update(j,detail='检查本地任务指纹…')
                    media_digest=history_digest(p)
                    if asr_mode(mode):digest=media_digest
                    if media_digest:
                        if src:history_store().check_binding(src,mode if asr_mode(mode) else 'ja',media_digest)
                        history_store().check_binding(ja,mode if asr_mode(mode) else 'ja',media_digest)
                        old=history_lookup(media_digest,mode if asr_mode(mode) else 'ja')
                        if src is None and old:
                            history_restore(old,ja,j);src=ja;action='历史恢复'
                        elif src and old and old['status']=='部分完成' and src.read_bytes()==old['subtitle']:
                            update(j,audio_warning=old['warning'] or '历史字幕部分完成')
                reused_src=src is not None
                if src is None:
                    if mode=='translate':raise ValueError('仅翻译模式：缺少日语字幕 '+p.name)
                    transcribe(p,ja,config,j);src=ja
                elif p.suffix.lower()!='.srt':
                    rr,_=read_srt(src);issue=asr_repetition([r[2] for r in rr])
                    if issue:
                        if MAC_APP:log('提示：已有识别字幕疑似重复（'+issue+'），速度优先，保留原文。')
                        else:raise ValueError('已有日语字幕疑似严重重复：'+issue+'。请先将该字幕备份移走，再继续任务；不会覆盖原文件。')
                    log(f'{p.name}：复用识别字幕 {src.name}')
                warning=inherited_audio_warning(src)
                if warning:update(j,audio_warning=warning)
                if src!=ja:
                    rr,_=read_srt(src)
                    if ja.exists():
                        old,_=read_srt(ja)
                        if old!=rr:raise FileExistsError('已有识别输出与本次输入不同，未覆盖：'+str(ja))
                    else:atomic(ja,render(rr,[r[2] for r in rr]))
                if asr_mode(mode):
                    rr,_=read_srt(ja)
                    if reused_src and action!='历史恢复':action='已有字幕'
                    update(j,stage=result_stage(j,'已存在，跳过' if reused_src else '完成'),done=len(rr),total=len(rr),percent=100,detail=('已恢复历史字幕；未重复识别' if action=='历史恢复' else '已有字幕，未重复识别' if reused_src else '识别字幕已保存；未启动翻译'))
                    log('识别字幕完成：'+str(ja))
                    if t is not None:t['status']='complete';save_pending(pending)
                    continue
                action='新生成'
                if MAC_APP:
                    digest=history_digest(ja)
                    if digest:
                        history_store().check_binding(zh,'translate',digest)
                        old_record=history_lookup(digest,'translate') if not config.get('retranslate') else None
                        if not zh.exists() and old_record:
                            history_restore(old_record,zh,j);action='历史恢复'
                if zh.exists():
                    if action!='历史恢复':action='已有字幕'
                    old,_=read_srt(zh);rr,_=read_srt(ja)
                    if [r[:2] for r in old]!=[r[:2] for r in rr]:raise ValueError('已有中文字幕时间轴不同，请移走旧文件后重试')
                    if any(''.join(r[2].split())==PENDING_ZH for r in old):update(j,audio_warning=j.get('audio_warning') or '含未译出字幕，部分完成')
                    finalize_outputs(ja,zh,j,'已有译文（未重新翻译）');update(j,stage=result_stage(j,'已存在，跳过'),done=len(old),total=len(old))
                    if t is not None:t['status']='complete';save_pending(pending)
                    continue
                if MAC_APP and available is None:
                    available={x.get('name',x.get('model')) for x in api('/api/tags').get('models',[])}
                if MAC_APP and config['model'] not in available:raise RuntimeError('模型尚未下载：ollama pull '+config['model'])
                update(j,translation_started=True)
                translate(ja,zh,config['model'],config['batch'],j,config.get('review_model'),config.get('review_all',False),config.get('review_enabled',True),config.get('apply_review',True),use_terms=config.get('use_terms',False),glossary_model=config.get('glossary_model'),speed_first=MAC_APP and config.get('quality')=='fast');finalize_outputs(ja,zh,j,config['model']);update(j,stage=result_stage(j),detail='字幕已保存',percent=100);log('完成：'+str(zh))
                if any(''.join(r[2].split())==PENDING_ZH for r in read_srt(zh)[0]):update(j,stage='部分完成',audio_warning=j.get('audio_warning') or '含未译出字幕，部分完成')
                if t is not None:t['status']='complete';save_pending(pending)
            except Stopped as e:
                if isinstance(e,SpacePause):STOP.set();log(str(e));update(j,error=str(e))
                update(j,stage='已暂停')
                if t is not None:t['status']='paused';save_pending(pending)
                break
            except Exception as e:
                if isinstance(e,OSError) and e.errno==errno.ENOSPC:
                    STOP.set();update(j,stage='已暂停',error='磁盘已满；保留最近保存的断点，请清理后继续。');log(str(e))
                    if t is not None:t['status']='paused';save_pending(pending)
                    break
                update(j,stage='失败',error=str(e));log(f'{p.name}：{e}')
                if t is not None:t['status']='failed';save_pending(pending)
            finally:
                history_record(j,p,history_mode,digest,history_output,action)
                if MAC_APP and j.get('translation_started'):
                    release_model(config['model']);log('已请求释放翻译模型内存')
                    if config.get('review_enabled') or j.get('audit',{}).get('rescue_events'):release_model(config.get('review_model'))
        with LOCK:
            for j in jobs:
                if j['stage']=='排队':j['stage']='未开始'
            STATE['message']='已暂停，可重新开始' if STOP.is_set() else '队列结束，请查看每个文件的状态'
    except Exception as e: log(str(e));STATE['message']='启动失败：'+str(e)
    finally:
        eta_cancel.set()
        TUNING_LOCAL.config={}
        with LOCK: STATE.update(busy=False,batch_finished=time.time())

def benchmark_root():return state_dir()/'Benchmark Lab'

def benchmark_history():
    out=[];root=benchmark_root()
    if root.is_dir():
        for p in sorted(root.glob('*/report.json'),key=lambda x:x.parent.name,reverse=True)[:30]:
            try:out.append(json.loads(p.read_text(encoding='utf-8')))
            except (ValueError,OSError):continue
    return out

def benchmark_spec(d):
    p=Path(str(d.get('source',''))).expanduser().resolve()
    if not p.is_file() or p.suffix.lower() not in EXT:raise ValueError('请选择单个音视频或 SRT 文件')
    mode=d.get('mode');factor=d.get('factor')
    if mode not in (*ASR_MODES,'translate'):raise ValueError('实验语言无效')
    if (mode=='translate')!=(p.suffix.lower()=='.srt'):raise ValueError('识别实验请选择音视频；翻译实验请选择日语 SRT')
    if (factor in tuning.TRANSLATION_FACTORS)!=(mode=='translate'):raise ValueError('实验因素不适用于该模式')
    configs=tuning.trials(saved_tuning(),factor,d.get('values'))
    minutes=d.get('minutes',5);offset=d.get('offset',0);lines=d.get('lines',60)
    if type(minutes)!=int or minutes not in (1,5,10,20) or type(offset)!=int or not 0<=offset<=86400 or type(lines)!=int or lines not in (20,60,100):raise ValueError('实验样本范围无效')
    reference=d.get('reference','')
    if not isinstance(reference,str) or len(reference)>12000:raise ValueError('参考文本过长')
    exe='';model='translategemma:4b'
    if mode!='translate':
        exe=binary('mlx_whisper');ff=binary('ffmpeg')
        if not exe or not ff:raise RuntimeError('识别实验需要已安装 MLX Whisper 和 FFmpeg')
        model=mlx_cached_model(TURBO_REPO)
        if model==TURBO_REPO:raise RuntimeError('未找到本地 Turbo 模型缓存，请先完成一次普通识别；实验不会自动下载模型')
    else:
        if model not in {m.get('name',m.get('model')) for m in api('/api/tags').get('models',[])}:raise RuntimeError('请先安装 TranslateGemma 4B')
    return dict(source=str(p),mode=mode,factor=factor,configs=configs,minutes=minutes,offset=offset,lines=lines,reference=reference,exe=exe,model=model)

def benchmark_worker(spec):
    """Independent sample and output directory; never calls worker/history/checkpoint."""
    root=benchmark_root()/f'{time.time_ns()}-{secrets.token_hex(3)}'
    report=dict(id=root.name,created=time.time(),source=spec['source'],mode=spec['mode'],factor=spec['factor'],offset=spec['offset'],model=spec['model'],trials=[],folder=str(root),status='运行中')
    def save():atomic(root/'report.json',json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False))
    jobs=[{'name':f"实验 {i+1} · {spec['factor']}={cfg[spec['factor']]}",'stage':'排队','done':0,'total':0} for i,cfg in enumerate(spec['configs'])]
    source=Path(spec['source']);mode=spec['mode'];translation=mode=='translate'
    with LOCK:STATE.update(jobs=jobs,benchmark_id=root.name,message='运行对照实验（不计入正式历史）')
    try:
        root.mkdir(parents=True,exist_ok=False);save(); TUNING_LOCAL.config=spec['configs'][0];guard_space(root, spec['minutes']*60*32000*2)
        with tempfile.TemporaryDirectory(prefix='sample-',dir=root) as d:
            tmp=Path(d);wav=tmp/'sample.wav';sample=tmp/'sample.srt';prep=time.monotonic()
            if translation:
                rows,_=read_srt(source);rows=rows[:spec['lines']];atomic(sample,render(rows,[r[2] for r in rows]));report['sample_lines']=len(rows);report['offset']=0
            else:
                update(jobs[0],stage='准备实验音频',scratch_path=str(tmp));ff=binary('ffmpeg')
                run_cmd([ff,'-nostdin','-hide_banner','-loglevel','warning','-ss',str(spec['offset']),'-i',str(source),'-t',str(spec['minutes']*60),'-map',audio_track(source,mode),'-vn','-ac','1','-ar','16000','-c:a','pcm_s16le','-y',str(wav)],jobs[0],'ffmpeg',spec['minutes']*60)
                duration=validate_extracted_audio(wav,require_signal=True);report['sample_seconds']=duration
            report['prepare_seconds']=time.monotonic()-prep;report['sample_sha256']=hashlib.sha256((sample if translation else wav).read_bytes()).hexdigest();save()
            # Every ASR candidate starts a fresh worker (cold model process). Same sample is reused.
            for i,(cfg,j) in enumerate(zip(spec['configs'],jobs)):
                check_stop();TUNING_LOCAL.config=cfg
                with LOCK:STATE['active_tuning']=cfg
                value=cfg[spec['factor']];out=root/f'trial-{i+1}.srt'
                trial=dict(config=cfg,config_id=tuning.fingerprint(cfg),value=value,status='运行中',output=str(out));report['trials'].append(trial);save()
                update(j,stage='实验识别' if not translation else '翻译',scratch_path=str(tmp),asr_language=mode,benchmark=True)
                # Reset the Ollama model before each trial to compare cold requests consistently.
                if translation:release_model(spec['model'])
                started=time.monotonic()
                try:
                    if translation:
                        translate(sample,out,spec['model'],cfg['batch'],j,review_enabled=False,apply_review=False,speed_first=True)
                        rr,_=read_srt(out);trial['lines']=len(rr);trial['flags']=sum(''.join(r[2].split())==PENDING_ZH for r in rr)
                        trial['status']='部分完成' if trial['flags'] else '完成';trial['units']=len(rr)
                    else:
                        pieces=[];warnings=0;chunk=cfg['chunk'];count=math.ceil(duration/chunk)
                        with TurboSession(mlx_interpreter(spec['exe']),spec['model'],j) as session:
                            for n in range(count):
                                check_stop();a=n*chunk;b=min(duration,a+chunk);clip=tmp/'clip.wav';result=tmp/'result.json';wav_slice(wav,clip,a,b)
                                session.offset=a;session.clip_length=b-a;session.line_count=len(pieces)
                                raw=session.recognize(clip,result);accepted,invalid=turbo_speed_segments(raw,b-a);warnings+=len(invalid)+len(turbo_suspect_spans(accepted));pieces.extend(dict(x,start=x['start']+a,end=x['end']+a) for x in accepted)
                                update(j,percent=100*b/duration,done=len(pieces),detail=f'实验 {i+1} · 片段 {n+1}/{count}')
                        rr,flags=segments_to_rows({'segments':pieces});texts=[r[2] for r in rr]
                        if mode in ('zh','yue'):texts=simplified_texts(texts)
                        atomic(out,render(rr,texts));trial.update(lines=len(rr),flags=warnings+len(flags),units=duration,status='完成')
                    trial['seconds']=max(.000001,time.monotonic()-started);trial['rate']=trial['units']/trial['seconds']
                    if not translation and spec['reference'].strip():trial['cer']=tuning.cer(spec['reference'],' '.join(texts))
                    if j.get('peak_rss_mib') is not None:trial['peak_rss_mib']=j['peak_rss_mib']
                    update(j,stage=trial['status'],percent=100,detail=f"耗时 {trial['seconds']:.1f} 秒 · {'条/秒' if translation else '实时倍率'} {trial['rate']:.2f}")
                except Stopped as e:
                    trial.update(status='已暂停',error=str(e));update(j,stage='已暂停',error=str(e));raise
                except Exception as e:
                    trial.update(status='失败',error=str(e),seconds=time.monotonic()-started);update(j,stage='失败',error=str(e));log(str(e))
                finally:
                    if translation:release_model(spec['model'])
                    save()
            report['status']='结束（含失败或部分完成）' if any(t['status']!='完成' for t in report['trials']) else '结束'
    except Stopped as e:report.update(status='已暂停',error=str(e))
    except Exception as e:report.update(status='失败',error=str(e));log(str(e))
    finally:
        TUNING_LOCAL.config={}
        try:save()
        except OSError as e:log('无法保存实验报告：'+str(e))
        finally:
            with LOCK:
                for j in jobs:
                    if j['stage'] not in ETA_TERMINAL and j['stage']!='已暂停':j['stage']='未开始'
                STATE.update(busy=False,batch_finished=time.time(),message='实验'+report['status']+'；查看实验历史')

def choose(folder):
    if sys.platform=='win32':
        p=subprocess.run([sys.executable,str(Path(__file__).with_name('choose_windows.py')), 'folder' if folder else 'files'],capture_output=True,encoding='utf-8',errors='replace')
        if p.returncode: raise RuntimeError('文件选择失败，可手动粘贴路径：'+p.stderr.strip())
        return json.loads(p.stdout)
    if sys.platform!='darwin': raise RuntimeError('请手动填写路径')
    script='POSIX path of (choose folder with prompt "选择文件夹")' if folder else 'set picked to choose file with prompt "选择音视频或日语字幕" with multiple selections allowed\nset paths to {}\nrepeat with f in picked\nset end of paths to POSIX path of (contents of f)\nend repeat\nset AppleScript\'s text item delimiters to linefeed\nreturn paths as text'
    p=subprocess.run(['osascript','-e',script],capture_output=True,text=True)
    if p.returncode:
        if '-128' in p.stderr:return []
        raise RuntimeError(p.stderr.strip())
    return p.stdout.strip().splitlines()

HTML=r'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Local Subtitle Studio</title><style>
:root{color-scheme:light;--blue:#0071e3;--blue-deep:#005bbd;--blue-soft:#eaf4ff;--text:#1d1d1f;--muted:#6e6e73;--line:#e5e5ea;--bg:#f5f5f7;--surface:#fff}
*{box-sizing:border-box}[hidden]{display:none!important}body{font:14px/1.5 -apple-system,BlinkMacSystemFont,"Helvetica Neue",system-ui,sans-serif;color:var(--text);background:var(--bg);margin:0}main{max-width:900px;margin:auto;padding:0 24px 28px}h1{font-size:26px;letter-spacing:-.7px;line-height:1.2;margin:0;font-weight:650}h2{font-size:17px;font-weight:600;letter-spacing:-.2px;margin:0 0 12px}p{line-height:1.55;color:var(--muted);margin:6px 0 12px}.top{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:17px 0;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5;background:var(--bg)}.brand{display:flex;align-items:center;gap:10px;font-size:14px;font-weight:650;white-space:nowrap}.brand-icon{background:var(--blue);color:white;display:grid;place-items:center;width:30px;height:30px;border-radius:8px;font-size:12px;font-weight:700;letter-spacing:-.5px}.nav{display:flex;align-items:center;gap:4px;flex-wrap:wrap;justify-content:flex-end}.nav button{background:transparent;border-color:transparent;padding:6px 10px;font-size:13px;color:var(--muted)}.nav button[aria-current=page]{background:var(--blue-soft);color:var(--blue-deep);font-weight:600}.page-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:24px 0 14px}.page-head p{margin:4px 0 0;font-size:13px}.pill{background:var(--blue-soft);color:var(--blue-deep);border-radius:20px;padding:6px 10px;font-size:11px;white-space:normal;max-width:45%;text-align:right}.card{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:20px;margin:12px 0}.drop{border:1px dashed #9bc6f3;border-radius:11px;padding:18px;text-align:center;background:#f7fbff}.drop{display:flex;align-items:center;justify-content:space-between;text-align:left;gap:12px;padding:14px 16px}.drop strong{font-size:15px}.drop p{font-size:12px;margin:2px 0 0}.drop .row{flex-shrink:0}.drop.over{border-color:var(--blue);background:var(--blue-soft)}button{font:inherit;font-weight:500;border:1px solid var(--line);background:var(--surface);color:var(--blue-deep);border-radius:8px;padding:8px 13px;cursor:pointer;white-space:normal}button:hover:not(:disabled){background:var(--blue-soft)}button.primary{background:var(--blue);color:white;border-color:var(--blue);font-weight:600}button.primary:hover:not(:disabled){background:var(--blue-deep)}button:disabled{opacity:.42;cursor:not-allowed}button:focus-visible,summary:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{outline:2px solid var(--blue);outline-offset:2px}.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}label{display:block;font-size:12px;font-weight:500;color:var(--muted);margin-bottom:5px}input,select,textarea{font:inherit;border:1px solid #d2d2d7;border-radius:8px;padding:8px 10px;width:100%;background:white;color:var(--text);accent-color:var(--blue)}input[type=checkbox]{width:auto}textarea{min-height:70px;resize:vertical}#paths{min-height:56px;max-height:240px;font-size:12px;line-height:1.5}small{color:var(--muted);font-size:12px}pre{font:12px/1.55 ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere;background:var(--bg);padding:12px;border-radius:8px;max-height:440px;overflow:auto}.job{padding:12px 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere}.job:last-child{border:0}.job p{font-size:13px;margin:4px 0 8px}.bar{height:6px;border-radius:6px;background:#e6e6eb;overflow:hidden;margin:8px 0}.bar div{height:100%;background:var(--blue);transition:width .2s ease}.error{color:#1d1d1f;font-weight:600;border-left:2px solid var(--blue);padding-left:6px}#notice,#detectNotice{white-space:pre-wrap;overflow-wrap:anywhere}#notice:empty,#detectNotice:empty,#historyNotice:empty,#currentJob:empty,#uploadStatus:empty{display:none}details{border-top:1px solid var(--line);margin-top:14px;padding-top:12px}summary{cursor:pointer;color:var(--blue-deep);font-weight:500;font-size:13px}#queueETA{background:var(--blue-soft)!important;color:var(--blue-deep);padding:14px!important;border-radius:10px!important}#etaTitle{font-size:17px;font-weight:600}#etaDetails{font-size:12px;color:var(--muted)}#currentJob{padding:10px 0 2px}#currentJob .job{padding:0;border:0}#currentJob strong{display:block;overflow-wrap:anywhere}#summary{color:var(--text);font-weight:500}#queueCount{display:block}#modeHelp{font-size:12px;margin:5px 0 10px}.footnote{font-size:11px;color:var(--muted);margin:16px 2px}#benchResults button,.job button{font-size:12px;margin:3px 5px 3px 0}#historySummary{font-weight:500;color:var(--text)}.section-gap{margin-top:20px}@media(max-width:650px){main{padding:0 14px 20px}.grid{grid-template-columns:1fr}.top{align-items:flex-start;gap:6px;flex-wrap:wrap}.brand{font-size:13px}.nav{justify-content:flex-start}.nav button{padding:6px 8px}.page-head{align-items:flex-start}.card{padding:15px}.drop{flex-direction:column;align-items:flex-start}.drop .row{flex-shrink:1}h1{font-size:23px}.pill{max-width:48%}}@media(prefers-reduced-motion:reduce){.bar div{transition:none}}
</style><main><header class="top"><div class="brand"><span class="brand-icon" aria-hidden="true">CC</span> 字幕工作台</div><nav class="nav" aria-label="工作区"><button id="navMain" aria-current="page" onclick="showView('main')">工作台</button><button id="navHistory" onclick="showView('history')">历史</button><button id="navBench" onclick="showView('bench')">实验室</button><button id="navSettings" onclick="showView('settings')" title="F5">设置</button></nav></header><div id="mainView"><div class="page-head"><div><h1>批量字幕</h1><p>选择文件，开始处理。</p></div><span class="pill" id="environment">检查本机环境…</span></div><section class="card"><h2>导入</h2><div class="drop" id="drop"><div><strong>选择音视频或日语字幕</strong><p id="selectionCount">尚未选择 · 直接读取原文件</p></div><div class="row" style="justify-content:center"><button onclick="choose(false)">选择文件</button><button onclick="choose(true)">选择文件夹</button></div></div><details id="pathsDetails" style="margin-top:10px;padding-top:8px"><summary>查看已选文件 / 粘贴路径</summary><textarea rows="2" id="paths" aria-label="已选文件路径" placeholder="每行一个文件或文件夹路径" style="margin-top:8px"></textarea></details><div id="uploadStatus"></div><div id="confirmBox" hidden style="margin-top:10px"><p id="confirmText"></p><button id="confirmBtn" class="primary">继续（允许下载模型）</button> <button onclick="clearConfirm()">取消</button></div><label for="taskMode" style="margin-top:14px">任务类型</label><select id="taskMode" onchange="modeChanged()"><option value="ja" selected>日语 → 日语字幕</option><option value="zh">中文普通话 → 简体中文字幕</option><option value="yue">粤语 → 简体粤语字幕</option><option value="en">英语 → 英文字幕</option><option value="auto">自动检测 → 原语言字幕</option><option value="translate">日语字幕 → 中文 + 双语</option></select><p id="modeHelp">批量识别视频；保存 .ja.srt 后停止，不启动翻译模型。</p><div class="row" style="margin-top:12px"><button class="primary" id="start" onclick="start()" style="padding:14px 26px">开始日语识别</button><button id="stop" onclick="post('/stop',{}).catch(notice)" disabled>暂停</button><button onclick="openOutput()">打开成品目录</button><button onclick="clearPaths()">清空选择</button></div><div><button id="pull" onclick="pullModel()" hidden style="margin-top:10px">下载 4B 翻译模型（首次使用）</button></div><p id="notice" role="status"></p></section>

<section class="card" id="recoveryCard" hidden><h2>未完成任务</h2><p id="recoveryInfo"></p><div class="row"><button class="primary" id="resume" onclick="resumeQueue()">继续任务</button><button id="discard" onclick="discardQueue()">放弃任务记录（保留已保存字幕）</button></div><p id="discardConfirm" hidden>仅清除任务记录，不删除原视频、字幕或翻译缓存。<button onclick="discardQueue(true)">确认放弃</button></p></section><section class="card"><h2>任务进度</h2><p id="summary">尚未开始</p><div class="bar"><div id="queueProgress" style="width:0%"></div></div><small id="queueCount"></small><div id="queueETA" hidden style="margin:12px 0;padding:12px;background:#f3f5f7;border-radius:8px"><strong id="etaTitle"></strong><p id="etaDetails" style="margin:5px 0 0"></p></div><div id="currentJob"></div><details id="queueDetails"><summary>全部文件与处理结果</summary><div id="jobs"></div></details><details id="logDetails"><summary>实时字幕与运行日志</summary><pre id="log"></pre></details></section><section class="card" id="previewCard" hidden><div class="row" style="justify-content:space-between"><h2>双语字幕对照预览</h2><button onclick="closePreview()">关闭预览</button></div><p id="previewTitle"></p><video id="video" controls preload="metadata" style="width:100%;max-height:440px;background:#18212b" hidden></video><p id="previewWarning"></p><div id="previewRows" style="max-height:480px;overflow:auto"></div></section><p class="footnote">本机处理 · 自动保存进度 · 自动复用历史字幕</p></div><div id="historyView" hidden><div class="page-head"><div><h1>历史</h1><p>已处理任务、复用次数及本地字幕备份。</p></div><button onclick="showView('main')">返回工作台</button></div><section class="card"><h2>本地任务记忆</h2><p id="historyNotice" role="status"></p><p id="historySummary">正在读取历史…</p><p id="historyModes"></p><div class="grid"><input id="historyQuery" placeholder="搜索历史文件名或路径" onkeydown="if(event.key==='Enter')loadHistory(0)"><select id="historyMode" onchange="loadHistory(0)"><option value="">全部语言及翻译</option><option value="ja">日语</option><option value="zh">普通话</option><option value="yue">粤语</option><option value="en">英语</option><option value="auto">自动检测</option><option value="translate">日语→中文</option></select></div><div class="row" style="margin-top:10px"><button onclick="loadHistory(0)">搜索 / 刷新历史</button><button onclick="openHistoryFolder()">打开数据库目录</button><button id="historyPrev" onclick="loadHistory(Math.max(0,historyOffset-50))">上一页</button><button id="historyNext" onclick="loadHistory(historyOffset+50)">下一页</button></div><small id="historyPage"></small><div id="historyRows" style="max-height:500px;overflow:auto"></div><small>记录从本版开始累积；再次导入含旧字幕的文件可补录历史。历史库保存字幕备份，不复制视频。部分完成单独统计，失败不作为完成。相同内容的不同语言独立记录。</small></section></div><div id="benchView" hidden><div class="page-head"><div><h1>实验室</h1><p>独立测试参数，不覆盖正式字幕。</p></div><button onclick="showView('main')">返回工作台</button></div><section class="card"><h2>单因素对照实验</h2><p>每组使用同一份样本、同一模型，单独运行，不写入正式任务历史。先保存其他参数，再选择一个实验因素。</p><label>样本文件（完整路径）</label><div class="row"><input id="benchSource" placeholder="请选择单个音视频 / 日语 SRT" style="flex:1"><button onclick="chooseBench()">选择文件</button></div><div class="grid" style="margin-top:12px"><div><label>实验模式</label><select id="benchMode" onchange="benchModeChanged()"><option value="ja">日语识别</option><option value="zh">普通话识别</option><option value="yue">粤语识别</option><option value="en">英语识别</option><option value="auto">自动检测</option><option value="translate">日语 SRT → 中文翻译</option></select></div><div><label>实验因素</label><select id="benchFactor" onchange="benchValues()"></select></div><div id="benchMinutesBox"><label>样本时长</label><select id="benchMinutes"><option value="1">1 分钟（快速检查）</option><option value="5" selected>5 分钟</option><option value="10">10 分钟</option><option value="20">20 分钟</option></select></div><div id="benchOffsetBox"><label>起始位置（秒）</label><input id="benchOffset" type="number" min="0" max="86400" value="0"></div><div id="benchLinesBox" hidden><label>取前多少条字幕</label><select id="benchLines"><option value="20">20 条</option><option value="60" selected>60 条</option><option value="100">100 条</option></select></div></div><label style="margin-top:12px">候选值（选 2–4 个）</label><div class="row" id="benchValues"></div><div id="benchRefBox"><label style="margin-top:12px">人工校对参考文本（可选，须对应同一完整样本）</label><textarea id="benchRef" placeholder="留空仅测速度和结构提示；填写后计算字符错误率（忽略标点、空白、大小写）。"></textarea></div><div class="row" style="margin-top:10px"><button class="primary" id="benchStart" onclick="startBench()">开始实验</button><button id="benchStop" disabled onclick="post('/stop',{}).catch(notice)">停止实验</button></div><p id="benchMessage"></p></section><section class="card"><details id="benchHistoryDetails"><summary>实验结果与历史</summary><div class="row"><button onclick="loadBench()">刷新实验结果</button><button onclick="openBenchFolder()">打开实验目录</button></div><div id="benchResults"></div><small>速度含各组冷启动、识别/翻译及输出，不含共享音频提取；RSS 是 MLX 子进程抽样常驻内存，不代表 GPU / 整机峰值。结构提示不能当成准确率。翻译速度快不代表译文好。</small></details></section></div><div id="settingsView" hidden><div class="page-head"><div><h1>设置</h1><p>F5 打开或返回 · 新配置仅对新队列生效。</p></div><button onclick="showView('main')">返回工作台</button></div><section class="card"><h2>常规</h2><div class="grid" style="margin-top:14px"><div><label for="quality">识别质量</label><select id="quality"><option value="fast" selected>速度优先（推荐）</option><option value="auto">均衡翻译（较慢）</option><option value="high">更高质量翻译（较慢）</option></select><small>Mac 自动识别统一使用 MLX Large V3 Turbo（GPU），疑似幻觉只记提示、不复核或回退。速度优先使用 4B 直接翻译，不启用术语生成、备用模型或审校。</small></div><div><label for="output">输出目录</label><div class="row" style="flex-wrap:nowrap"><input id="output" placeholder="默认与原视频同目录"><button onclick="choose(true,true)">选择</button></div></div></div><p><label for="whisperPath">Whisper 自定义路径（通常留空）</label><input id="whisperPath" placeholder="自动检测；仅在未找到现有 Whisper 时填写 CLI 完整路径"></p><p><label><input type="checkbox" id="retranslate"> 已有中文字幕时重新翻译（保留原文件）</label></p><p><label><input type="checkbox" id="reviewSuggestions"> 额外 AI 审校建议（较慢，只写入质量报告，不改译文）</label></p><div class="row"><button onclick="detect()">检查本机环境</button><button id="quit" onclick="quitApp()">退出工作台</button></div><p id="detectNotice" role="status"></p></section><section class="card" id="labPanel"><h2>高级参数</h2><p>保存后用于下一次新队列；正在运行或恢复的队列继续使用原参数。实验读取已保存的配置。</p><div class="grid" id="tuningFields"></div><div class="row" style="margin-top:12px"><button onclick="saveTuning()" class="primary">保存为新任务配置</button><button onclick="resetTuning()">恢复默认（需保存）</button><button onclick="loadTuning()">重新读取已保存配置</button></div><p id="tuningMessage"></p></section><section class="card"><details><summary>使用说明</summary><p><small>保留原视频与已有字幕，不覆盖旧成品。首次使用新语音模型可能下载文件。Mac 版通过原生文件选择器直接读取，不复制视频。关闭应用窗口将停止任务。已保存的识别字幕与翻译进度保留；再次打开可继续未完成任务。按配置的分段长度保存识别进度，恢复时只需重做未完成片段。</small></p></details></section></div></main><script>
const token='__TOKEN__';const $=id=>document.getElementById(id);let busy=false,uploading=false,checking=false,lastOutput='',recovery=null,confirmAction=null;
async function post(path,obj){let r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-Studio-Token':token},body:JSON.stringify(obj)});let d=await r.json();if(!r.ok)throw Error(d.error||'操作失败');return d}
function updateSelection(){let n=$('paths').value.split('\n').filter(x=>x.trim()).length;$('selectionCount').textContent=n?'已选择 '+n+' 项（文件 / 文件夹）':'尚未选择 · 直接读取原文件'}
$('paths').addEventListener('input',updateSelection);
function appendPaths(a){let old=$('paths').value.trim().split('\n').filter(Boolean);$('paths').value=[...new Set([...old,...a])].join('\n');updateSelection()}
function clearPaths(){if(!busy&&!uploading){$('paths').value='';updateSelection();clearConfirm()}}
function clearConfirm(){$('confirmBox').hidden=true;confirmAction=null}
function showConfirm(d,fn){$('confirmText').textContent=d.confirm.join('；');$('confirmBox').hidden=false;confirmAction=fn;$('confirmBtn').onclick=()=>{let f=confirmAction;clearConfirm();if(f)f()}}
const asrLabels={ja:'日语',zh:'中文普通话',yue:'粤语',en:'英语',auto:'自动检测'};const asrSuffix={ja:'.ja.srt',zh:'.zh.asr.srt',yue:'.yue.asr.srt',en:'.en.srt',auto:'.auto.asr.srt'};
function modeChanged(){clearConfirm();recovery=null;let m=$('taskMode').value,recognize=m!=='translate';$('start').textContent=recognize?'开始'+asrLabels[m]+'识别':'开始中文翻译';$('modeHelp').textContent=recognize?'批量识别音视频；保存 '+asrSuffix[m]+'，不启动翻译模型。'+(m==='auto'?'自动按片段检测，保留原语言。':m==='yue'?'保留粤语用词，不改写成普通话。':''):'只翻译已有日语 SRT；选择文件夹时跳过未识别的视频。不会启动 Whisper。';$('start').disabled=true;poll();environment()}
function notice(e){let id=activeView==='settings'?'detectNotice':activeView==='history'?'historyNotice':activeView==='bench'?'benchMessage':'notice';$(id).textContent=String(e.message||e)}
async function choose(folder,out=false){if(busy||uploading||checking)return;try{let d=await post('/choose',{folder});if(out){if(d.paths[0])$('output').value=d.paths[0]}else appendPaths(d.paths)}catch(e){notice(e)}}
async function detect(){try{let d=await post('/detect',{});$('detectNotice').textContent=`FFmpeg: ${d.ffmpeg||'未找到'}\nWhisper: ${d.whisper||d.mlx||'未找到'}\nOllama 模型: ${d.models.join(', ')||d.error||'未找到'}`}catch(e){$('detectNotice').textContent=e.message}}
async function start(allow=false){if(busy||uploading||checking||recovery)return;checking=true;$('start').disabled=true;clearConfirm();notice('正在检查文件和本机模型…');try{let result=await post('/start',{paths:$('paths').value.split('\n').map(s=>s.trim()).filter(Boolean),task_mode:$('taskMode').value,quality:$('quality').value,output:$('output').value.trim(),retranslate:$('retranslate').checked,whisper_path:$('whisperPath').value.trim(),review_suggestions:$('reviewSuggestions').checked,allow_download:allow});if(result.confirm){notice('');showConfirm(result,()=>start(true));return}$('notice').textContent='';busy=true;poll()}catch(e){notice(e)}finally{checking=false;$('start').disabled=busy||!!recovery}}
async function resumeQueue(allow=false){if(busy||checking||!recovery)return;checking=true;$('resume').disabled=true;clearConfirm();notice('正在核对未完成任务…');try{let r=await post('/resume',{task_mode:$('taskMode').value,allow_download:allow});if(r.confirm){notice('');showConfirm(r,()=>resumeQueue(true));return}notice('');busy=true;poll()}catch(e){notice(e)}finally{checking=false;$('resume').disabled=busy||!!recovery?.error}}
async function discardQueue(confirmed=false){if(busy||checking)return;if(!confirmed){$('discardConfirm').hidden=false;return}try{await post('/discard_pending',{task_mode:$('taskMode').value});$('discardConfirm').hidden=true;recovery=null;clearConfirm();poll()}catch(e){notice(e)}}
async function pullModel(){if(busy||uploading||checking)return;try{await post('/pull4b',{});busy=true;poll()}catch(e){notice(e)}}
async function quitApp(){if(busy||uploading){notice('请先完成或暂停任务');return}try{await post('/quit',{});document.body.textContent='工作台已退出。再次双击 App 即可打开。';}catch(e){notice(e)}}
async function openOutput(){try{await post('/open',{path:lastOutput||$('output').value.trim()||''})}catch(e){notice(e)}}
document.addEventListener('dragover',e=>e.preventDefault());document.addEventListener('drop',e=>{e.preventDefault();notice('请选择文件或文件夹，Mac 版直接读取原文件，不会复制影片。')});
function add(el,tag,txt,cls){let n=document.createElement(tag);n.textContent=txt;if(cls)n.className=cls;el.appendChild(n);return n}
async function preview(x){try{let d=await post('/preview',{path:x.output});$('previewCard').hidden=false;$('previewTitle').textContent=x.name+' · '+d.rows.length+' 条字幕 · '+d.flags.length+' 项提示';let v=$('video');v.hidden=!d.video;v.replaceChildren();if(v.dataset.trackURL){URL.revokeObjectURL(v.dataset.trackURL);delete v.dataset.trackURL}if(d.video){v.src='/media?token='+encodeURIComponent(token)+'&path='+encodeURIComponent(d.video);let vtt='WEBVTT\n\n'+d.rows.map(r=>r.time.replace(/,/g,'.')+'\n'+r.bilingual.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')+'\n').join('\n');let url=URL.createObjectURL(new Blob([vtt],{type:'text/vtt'}));v.dataset.trackURL=url;let tr=document.createElement('track');tr.kind='subtitles';tr.label='双语（上中文 / 下日语）';tr.srclang='zh';tr.src=url;tr.default=true;v.appendChild(tr);tr.track.mode='showing'}else{v.removeAttribute('src');v.load()}$('previewWarning').textContent='播放支持取决于浏览器编码；MKV 等请使用 IINA/VLC。质量提示不是确定错误。';let root=$('previewRows');root.replaceChildren();for(let r of d.rows){let box=add(root,'div','','job');let btn=add(box,'button',r.id+' · '+r.time);btn.onclick=()=>{if(!v.hidden)v.currentTime=r.seconds};add(box,'strong',r.zh);add(box,'p',r.ja);if(r.flags.length)add(box,'p',r.flags.join('；'),'error')}$('previewCard').scrollIntoView({behavior:'smooth'})}catch(e){notice(e)}}
async function environment(){if(busy)return;try{let d=await post('/detect',{});let ready=d.models.includes('translategemma:4b');$('pull').hidden=ready||$('taskMode').value!=='translate';$('environment').hidden=ready&&!!(d.ffmpeg&&(d.whisper||d.mlx));if($('taskMode').value!=='translate'){$('environment').hidden=false;$('environment').textContent=d.ffmpeg&&d.mlx?'语音识别环境就绪 · 无需 Ollama':'语音识别环境待确认';return}$('environment').textContent=ready?(d.ffmpeg&&(d.whisper||d.mlx)?'本机环境就绪':'翻译可用 · 语音环境待确认'):(d.error?'Ollama 未就绪，请打开 Ollama':'请先下载 4B 模型');$('environment').title='仅本机处理'}catch(e){$('environment').textContent='本机环境待确认'}}
function elapsed(sec){if(sec==null||sec<0)return '暂无法估算';sec=Math.floor(sec);return (sec>=3600?Math.floor(sec/3600)+'小时':'')+Math.floor(sec%3600/60)+'分'+sec%60+'秒'}
function roughTime(sec){let m=Math.max(1,Math.ceil(sec/60));return (m>=60?Math.floor(m/60)+'小时':'')+(m%60?m%60+'分钟':'')}
function showQueueETA(e){let panel=$('queueETA'),title=$('etaTitle'),detail=$('etaDetails');panel.hidden=!e;if(!e)return;
if(e.status==='paused'){title.textContent='队列预计完成：已暂停';detail.textContent='继续任务后重新测量速度。';return}
if(e.status==='inactive'){title.textContent='队列未运行';detail.textContent='请查看任务状态后再继续。';return}
if(e.status==='finished'){title.textContent='队列本轮已结束';detail.textContent='请查看完成、部分完成及失败文件。';return}
let work=e.kind==='audio'?'已知剩余音频约 '+(e.remaining/3600).toFixed(2)+' 小时':'已知剩余字幕 '+Math.round(e.remaining)+' 条';
let unknown=e.unknown?'；另有 '+e.unknown+' 个文件的工作量尚未确定':'';
if(e.status==='measuring'){title.textContent='队列预计完成：正在估算';detail.textContent=work+unknown+'。等待实际处理样本或结束当前阶段。';return}
let when=new Date(Date.now()+e.seconds*1000);let speed=e.kind==='audio'?e.rate.toFixed(1)+'× 实时速度':(60*e.rate).toFixed(1)+' 条/分钟';
title.textContent=e.status==='partial'?'已知任务预计还需约 '+roughTime(e.seconds):'整个队列预计还需约 '+roughTime(e.seconds)+' · 约 '+when.toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false})+' 完成';
detail.textContent=work+unknown+(e.historical?' · 历史速度 ':' · 最近实测 ')+speed+(e.calibrating?' · 初步估算':'')+'。每次保存进度后更新；未单独计入未来音频提取、模型加载、审校、重试等额外耗时。';}
const tuningLabels={chunk:'识别分段（秒）',batch:'翻译批次（条）',num_ctx:'翻译上下文',keep_alive:'Ollama 模型保留（分钟）',timeout:'GPU 单片段超时（分钟）',disk:'磁盘安全余量（GiB）',retries:'GPU 异常重试次数',no_speech:'静音判断阈值',temperature:'识别温度',previous:'继承片段内前文',eta_window:'ETA 采样窗口'};
const tuneDefault={chunk:120,batch:6,num_ctx:4096,keep_alive:2,timeout:15,disk:1,retries:1,no_speech:0.6,temperature:0,previous:false,eta_window:16};let tuneChoices={},benchFolder='',labReady=false;
function valueLabel(v){return typeof v==='boolean'?(v?'开启':'关闭'):String(v)}
function fillTuning(cfg){let root=$('tuningFields');root.replaceChildren();for(let [k,vals] of Object.entries(tuneChoices)){let box=add(root,'div','');add(box,'label',tuningLabels[k]||k);let select=add(box,'select','');select.id='tune_'+k;for(let v of vals){let opt=add(select,'option',valueLabel(v));opt.value=JSON.stringify(v);opt.selected=v===cfg[k]}}}
async function loadTuning(){try{let d=await post('/tuning',{});tuneChoices=d.choices;fillTuning(d.settings);$('tuningMessage').textContent=d.active?'当前运行配置：'+JSON.stringify(d.active):'已读取本地保存的配置。';benchModeChanged();labReady=true}catch(e){$('tuningMessage').textContent=e.message}}
async function saveTuning(){try{let settings={};for(let k of Object.keys(tuneChoices))settings[k]=JSON.parse($('tune_'+k).value);let d=await post('/tuning',{settings});$('tuningMessage').textContent='配置已保存；下一次新队列 / 新实验生效，未完成队列不改变。';fillTuning(d.settings);benchValues()}catch(e){$('tuningMessage').textContent=e.message}}
function resetTuning(){fillTuning(tuneDefault);$('tuningMessage').textContent='默认参数已填入，点击保存才生效。'}
let activeView='main';
const views=['main','history','bench','settings'];
function showView(name){if(!views.includes(name))return;activeView=name;for(let v of views){$(v+'View').hidden=v!==name;let button=$('nav'+v[0].toUpperCase()+v.slice(1));if(v===name)button.setAttribute('aria-current','page');else button.removeAttribute('aria-current')}window.scrollTo(0,0);if(name==='history')loadHistory(0);if(name==='settings'||name==='bench'){if(!labReady)loadTuning();if(name==='bench'&&$('benchHistoryDetails').open)loadBench()}}
function toggleLab(){showView(activeView==='settings'?'main':'settings')}
document.addEventListener('keydown',e=>{if(e.key==='F5'){e.preventDefault();toggleLab()}else if(e.key==='Escape'&&activeView!=='main'){e.preventDefault();showView('main')}});
$('queueDetails').addEventListener('toggle',()=>{if($('queueDetails').open)poll()});
$('benchHistoryDetails').addEventListener('toggle',()=>{if($('benchHistoryDetails').open&&activeView==='bench')loadBench()});
function closePreview(){let v=$('video');v.pause();v.removeAttribute('src');v.replaceChildren();if(v.dataset.trackURL){URL.revokeObjectURL(v.dataset.trackURL);delete v.dataset.trackURL}v.load();$('previewCard').hidden=true}
function showCurrent(s){let root=$('currentJob');root.replaceChildren();let x=s.jobs.find(x=>!['完成','已存在，跳过','部分完成','失败','已暂停','未开始','排队'].includes(x.stage));if(!s.busy||!x)return;let box=add(root,'div','','job');add(box,'strong',x.name);add(box,'p',x.stage+(x.total?' · '+x.done+'/'+x.total+' 条':''));let pct=x.stage==='翻译'&&x.total?100*x.done/x.total:x.percent;if(pct!=null){let b=add(box,'div','','bar');let inner=add(b,'div','');inner.style.width=Math.min(100,Math.max(0,pct))+'%'}if(x.detail)add(box,'small',x.detail);if(x.audio_warning||x.error)add(box,'p',x.audio_warning||x.error,'error')}

function benchModeChanged(){let translate=$('benchMode').value==='translate',sel=$('benchFactor');sel.replaceChildren();for(let k of (translate?['batch','num_ctx']:['chunk','no_speech','temperature','previous'])){let o=add(sel,'option',tuningLabels[k]);o.value=k}for(let id of ['benchMinutesBox','benchOffsetBox','benchRefBox'])$(id).hidden=translate;$('benchLinesBox').hidden=!translate;benchValues()}
function benchValues(){let k=$('benchFactor').value,root=$('benchValues');root.replaceChildren();for(let v of (tuneChoices[k]||[])){let label=add(root,'label','');let c=add(label,'input','');c.type='checkbox';c.value=JSON.stringify(v);c.checked=k==='chunk'?[60,120,180].includes(v):k==='batch'?[3,6,9].includes(v):(tuneChoices[k].length<=3||v===tuneDefault[k]);label.append(' '+valueLabel(v))}}
async function chooseBench(){if(busy)return;try{let d=await post('/choose',{folder:false});if(d.paths.length===1)$('benchSource').value=d.paths[0];else if(d.paths.length)$('benchMessage').textContent='请选择单个文件。'}catch(e){$('benchMessage').textContent=e.message}}
async function startBench(){if(busy||checking||uploading)return;checking=true;$('benchStart').disabled=true;try{let values=Array.from($('benchValues').querySelectorAll('input:checked')).map(x=>JSON.parse(x.value));let source=$('benchSource').value.trim();await post('/benchmark',{source,mode:$('benchMode').value,factor:$('benchFactor').value,values,minutes:Number($('benchMinutes').value),offset:Number($('benchOffset').value),lines:Number($('benchLines').value),reference:$('benchRef').value});busy=true;$('benchMessage').textContent='实验已启动；可返回工作台查看进度，结束后在实验结果与历史中查看。';showView('main');poll()}catch(e){$('benchMessage').textContent=e.message}finally{checking=false;$('benchStart').disabled=busy}}
async function openBenchFolder(){if(benchFolder)try{await post('/open',{path:benchFolder})}catch(e){$('benchMessage').textContent=e.message}}
async function loadBench(){try{let d=await post('/bench_history',{});benchFolder=d.folder;let root=$('benchResults');root.replaceChildren();if(!d.runs.length)add(root,'p','暂无实验。');for(let r of d.runs){let box=add(root,'div','','job');add(box,'strong',new Date(r.created*1000).toLocaleString()+' · '+(asrLabels[r.mode]||'翻译')+' · '+(tuningLabels[r.factor]||r.factor)+' · '+r.status);add(box,'p',r.source+(r.sample_seconds?' · 样本 '+r.sample_seconds.toFixed(1)+' 秒，起点 '+r.offset+' 秒':r.sample_lines?' · 样本 '+r.sample_lines+' 条':''));if(r.error)add(box,'p',r.error,'error');let completed=r.trials.filter(x=>x.status==='完成'&&Number.isFinite(x.rate));let fastest=completed.length?Math.max(...completed.map(x=>x.rate)):null;for(let t of r.trials){let row=add(box,'div','','job');add(row,'strong',valueLabel(t.value)+' · '+t.status+(t.status==='完成'&&t.rate===fastest?' · 本轮最快（非质量最优）':''));if(t.seconds!=null)add(row,'p',t.seconds.toFixed(1)+' 秒'+(t.rate!=null?' · '+t.rate.toFixed(2)+(r.mode==='translate'?' 条/秒':'× 实时'):'')+(t.lines!=null?' · '+t.lines+' 条':'')+(t.flags!=null?' · 提示 / 未译 '+t.flags:'')+(t.cer!=null?' · CER '+(t.cer*100).toFixed(1)+'%':'')+(t.peak_rss_mib!=null?' · 抽样 RSS '+t.peak_rss_mib.toFixed(0)+' MiB':''));if(t.error)add(row,'p',t.error,'error');add(row,'small','配置 '+t.config_id+' · '+JSON.stringify(t.config));if(t.status==='完成'||t.status==='部分完成'){let b=add(row,'button','打开该组字幕目录');b.onclick=()=>post('/open',{path:t.output}).catch(notice);if(t.status==='完成'){let a=add(row,'button','采用该组参数（下一新队列）');a.onclick=async()=>{try{await post('/tuning',{settings:t.config});await loadTuning();$('tuningMessage').textContent='已采用实验配置。原有字幕仍自动复用。'}catch(e){$('tuningMessage').textContent=e.message}}}}}}}catch(e){$('benchMessage').textContent=e.message}}

let historyOffset=0,historyPath='',historyBusy=false,wasBusy=false;
async function openHistoryFolder(){if(historyPath)try{await post('/open',{path:historyPath.substring(0,historyPath.lastIndexOf('/'))})}catch(e){notice(e)}}
async function loadHistory(offset=0){if(historyBusy)return;historyBusy=true;try{let d=await post('/history',{query:$('historyQuery').value,mode:$('historyMode').value,offset});historyOffset=d.offset;historyPath=d.path;let t=d.totals;$('historySummary').textContent=`累计完整任务 ${t.complete} · 部分完成 ${t.partial} · 不重复媒体 ${t.media_count} · 识别媒体时长（按语言任务累计） ${(t.audio_seconds/3600).toFixed(1)} 小时 · 翻译 ${t.translated_lines} 条 · 旧字幕补录 ${t.imported} · 复用次数 ${t.reused} · 历史失败次数 ${t.failed} · 新处理累计耗时 ${elapsed(t.processing_seconds)}`;$('historyModes').textContent=d.by_mode.map(x=>(asrLabels[x.mode]||'日语→中文')+' '+x.complete+' 完整 / '+x.partial+' 部分').join('；');$('historyPage').textContent=`历史执行记录 ${d.count?d.offset+1:0}–${Math.min(d.count,d.offset+50)} / ${d.count}`;$('historyPrev').disabled=d.offset===0;$('historyNext').disabled=d.offset+50>=d.count;let root=$('historyRows');root.replaceChildren();for(let x of d.rows){let r=add(root,'div','','job');add(r,'strong',x.source.split('/').pop()+' · '+(asrLabels[x.mode]||x.mode)+' · '+x.status+' · '+x.action);add(r,'p',new Date(x.ended*1000).toLocaleString()+' · '+elapsed(x.elapsed)+(x.lines?' · '+x.lines+' 条':''));add(r,'small',x.source);if(x.output&&['完成','部分完成','已存在，跳过'].includes(x.status)){add(r,'p',x.output);let b=add(r,'button','打开字幕目录');b.onclick=()=>post('/open',{path:x.output}).catch(notice)}if(x.error)add(r,'p',x.error,'error')}}catch(e){$('historySummary').textContent='历史暂不可用：'+e.message}finally{historyBusy=false}}
async function poll(){try{let r=await fetch('/status',{headers:{'X-Studio-Token':token}});let s=await r.json();busy=s.busy;if(wasBusy&&!busy){if(activeView==='history')loadHistory(0);if(activeView==='bench'&&$('benchHistoryDetails').open)loadBench()}$('benchStart').disabled=busy||checking;$('benchStop').disabled=!busy||!s.benchmark_id;wasBusy=busy;recovery=s.recoveries?.[$('taskMode').value]||null;$('taskMode').disabled=busy||checking;$('recoveryCard').hidden=busy||!recovery;if(recovery){$('recoveryInfo').textContent=recovery.error||(recovery.mode==='both'?'旧版任务（恢复时只翻译；缺日语字幕请先切换日语识别）：':'')+recovery.tasks.map(t=>t.name+' · '+(t.total==null?'待识别':t.done+'/'+t.total+' 条')).join('；');$('resume').disabled=checking||!!recovery.error}$('start').disabled=busy||uploading||checking||!!recovery;$('stop').disabled=!busy;$('pull').disabled=busy||uploading||checking;$('quit').disabled=busy||uploading||checking;$('summary').textContent=s.message+' · '+s.jobs.length+' 个文件 · '+s.jobs.filter(x=>x.stage==='完成').length+' 完成 · '+s.jobs.filter(x=>x.stage==='部分完成').length+' 部分完成 · '+s.jobs.filter(x=>x.stage==='已存在，跳过').length+' 跳过 · '+s.jobs.filter(x=>x.stage==='失败').length+' 失败'+(s.batch_started?' · 运行 '+elapsed((s.batch_finished||Date.now()/1000)-s.batch_started):'');let terminal=s.jobs.filter(x=>['完成','部分完成','已存在，跳过','失败'].includes(x.stage)).length;$('queueProgress').style.width=(s.jobs.length?100*terminal/s.jobs.length:0)+'%';$('queueCount').textContent='已结束 '+terminal+' / '+s.jobs.length+'（按文件数，含失败）';showQueueETA(s.queue_eta);showCurrent(s);let lg=$('log'),follow=lg.scrollHeight-lg.scrollTop-lg.clientHeight<35;let contents=s.log.join('\n');if(lg.textContent!==contents){lg.textContent=contents;if(follow)lg.scrollTop=lg.scrollHeight}let j=$('jobs');for(let x of s.jobs)if(['完成','已存在，跳过','部分完成'].includes(x.stage)&&(x.output||x.ja_output))lastOutput=x.output||x.ja_output;if(!$('queueDetails').open)return;j.replaceChildren();for(let x of s.jobs){let box=add(j,'div','','job');add(box,'strong',x.name);add(box,'p',x.stage+(x.total?` · ${x.done}/${x.total} 条`:x.stage.startsWith('Whisper ')&&x.done?` · 已保存 ${x.done} 条`:''));let pct=x.stage==='翻译'&&x.total?100*x.done/x.total:x.percent;if(pct!=null){add(box,'small',Math.floor(pct)+'%（当前阶段）');let bar=add(box,'div','','bar');let inner=add(bar,'div','');inner.style.width=Math.min(100,Math.max(0,pct))+'%'}if(x.detail)add(box,'p',x.detail);let active=!['完成','已存在，跳过','部分完成','失败','已暂停','未开始','排队'].includes(x.stage);if(active&&x.stage_started){let now=Date.now()/1000;add(box,'p','阶段已耗时 '+elapsed(now-x.stage_started)+(x.eta!=null&&x.eta>=0?' · 阶段预计剩余 '+elapsed(x.eta):'')+(x.pid?' · 进程 PID '+x.pid:'')+(x.last_output?' · 距最近输出 '+elapsed(now-x.last_output):''));if(x.last_output&&now-x.last_output>60)add(box,'small','超过60秒没有新输出；可能正在计算或下载，不能据此判断卡死。','error')}if(x.audio_warning)add(box,'small',x.audio_warning,'error');if(x.error)add(box,'small',x.error,'error');if(x.ja_output&&['完成','已存在，跳过','部分完成'].includes(x.stage)){add(box,'p',(asrLabels[x.asr_language]||'日语')+'字幕：'+x.ja_output);if(!x.output){lastOutput=x.ja_output;let btn=add(box,'button','打开字幕目录');btn.onclick=()=>post('/open',{path:x.ja_output}).catch(notice)}}if(x.output){add(box,'p',(['完成','已存在，跳过','部分完成'].includes(x.stage)?'中文字幕：':'预计输出：')+x.output);if(['完成','已存在，跳过','部分完成'].includes(x.stage)){lastOutput=x.output;let btn=add(box,'button','打开成品目录');btn.onclick=()=>post('/open',{path:x.output}).catch(notice);let pv=add(box,'button','日中对照预览');pv.onclick=()=>preview(x);if(x.dual_output)add(box,'p','双语字幕（上中文 / 下日语）：'+x.dual_output);if(x.report_output)add(box,'small','质量提示：'+x.quality_flags+' 项；审校修改 '+x.audit_changes+' 条')}}}}catch(e){$('queueETA').hidden=true;$('summary').textContent='暂时无法连接本地程序，正在重试；任务状态未知。'} }setInterval(poll,1200);setInterval(environment,20000);poll();environment();
</script></html>'''

def pull_4b():
    job={'name':'TranslateGemma 4B','stage':'下载翻译模型','done':0,'total':0,'stage_started':time.time()}
    with LOCK:STATE['jobs']=[job]
    try:
        req=urllib.request.Request('http://127.0.0.1:11434/api/pull',data=json.dumps({'model':'translategemma:4b','stream':True}).encode(),headers={'Content-Type':'application/json'})
        last=-10; prev=''; success=False
        with OPENER.open(req,timeout=90) as f:
            for line in f:
                check_stop(); d=json.loads(line)
                if d.get('error'):raise RuntimeError(d['error'])
                status=d.get('status','下载中');total=d.get('total') or 0;completed=d.get('completed') or 0
                pct=min(100,100*completed/total) if total else None
                detail=status+(f' · {completed/1e9:.2f} / {total/1e9:.2f} GB' if total else '')
                update(job,percent=pct,detail=detail,last_output=time.time())
                if status!=prev or time.monotonic()-last>=5:log(detail);last=time.monotonic();prev=status
                if status=='success':success=True
        if not success:raise RuntimeError('下载流提前结束，请重试')
        update(job,stage='完成',percent=100,detail='4B 模型已就绪');log('4B 模型下载完成')
        STATE['message']='4B 已就绪，可以选择视频'
    except Stopped:
        update(job,stage='已暂停');STATE['message']='已停止等待下载；Ollama 可能仍在后台下载，可稍后检查模型'
    except Exception as e:
        update(job,stage='失败',error=str(e));STATE['message']='模型下载失败，请确认 Ollama 和网络后重试';log(str(e))
    finally:
        with LOCK:STATE['busy']=False

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def respond(self,obj,status=200):
        data=json.dumps(obj,ensure_ascii=False).encode();self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(data)
    def valid(self):
        return self.headers.get('Host')==f'127.0.0.1:{self.server.server_port}' and self.headers.get('X-Studio-Token')==TOKEN
    def media(self,qs):
        if qs.get('token',[''])[0]!=TOKEN:return self.respond({'error':'Forbidden'},403)
        path=qs.get('path',[''])[0]
        with LOCK:allowed=any(j.get('file')==path and Path(path).suffix.lower() in ('.mp4','.m4v','.webm','.mov') for j in STATE['jobs'])
        if not allowed:return self.respond({'error':'Not found'},404)
        p=Path(path);size=p.stat().st_size
        start,end=0,size-1;header=self.headers.get('Range')
        if header:
            m=re.fullmatch(r'bytes=(\d*)-(\d*)',header)
            if not m or not any(m.groups()):return self.respond({'error':'Invalid range'},416)
            if not m[1]:start=max(0,size-int(m[2]))
            else:start=int(m[1]);end=min(end,int(m[2])) if m[2] else end
            if start>end or start>=size:return self.respond({'error':'Invalid range'},416)
        self.send_response(206 if header else 200);self.send_header('Content-Type',mimetypes.guess_type(path)[0] or 'video/mp4');self.send_header('Accept-Ranges','bytes');self.send_header('Content-Length',str(end-start+1));self.send_header('Cache-Control','no-store')
        if header:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
        self.end_headers()
        try:
            with p.open('rb') as f:
                f.seek(start);remaining=end-start+1
                while remaining:
                    buf=f.read(min(remaining,1024*1024))
                    if not buf:break
                    self.wfile.write(buf);remaining-=len(buf)
        except (BrokenPipeError,ConnectionResetError):pass
    def do_GET(self):
        if self.headers.get('Host')!=f'127.0.0.1:{self.server.server_port}':return self.respond({'error':'Forbidden'},403)
        u=urlsplit(self.path)
        if u.path=='/media':return self.media(parse_qs(u.query))
        if self.path=='/':
            data=HTML.replace('__TOKEN__',TOKEN).encode();self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.send_header('X-Frame-Options','DENY');self.end_headers();self.wfile.write(data)
        elif self.path=='/status' and self.valid():
            with LOCK: snapshot=dict(STATE,jobs=[j.copy() for j in STATE['jobs']],log=list(STATE['log']))
            snapshot['queue_eta']=queue_eta(snapshot['jobs'],snapshot.get('eta_mode'),snapshot['busy'],STOP.is_set(),snapshot.get('history_rate'),snapshot.get('active_tuning',{}).get('eta_window',16))
            if MAC_APP and not snapshot['busy']:
                snapshot['recovery']=pending_summary();snapshot['recoveries']={m:pending_summary(m) for m in ASR_MODES};snapshot['recoveries']['translate']=snapshot['recovery']
            self.respond(snapshot)
        else:self.respond({'error':'Not found'},404)
    def do_POST(self):
        if not self.valid():return self.respond({'error':'Forbidden'},403)
        try:
            u=urlsplit(self.path);n=int(self.headers.get('Content-Length','0'))
            if u.path=='/upload':
                if MAC_APP:raise ValueError('Mac 版直接读取文件，请使用「选择文件」或粘贴完整路径，不复制视频。')
                if STATE['busy']:raise RuntimeError('处理期间不能导入')
                q=parse_qs(u.query);name=q['name'][0];group=q['group'][0]
                if not group.isdigit() or Path(name).name!=name or name in ('.','..') or Path(name).suffix.lower() not in EXT:raise ValueError('不支持的文件类型或名称')
                folder=ROOT/'Input'/group;folder.mkdir(parents=True,exist_ok=True);dest=folder/name
                if dest.exists():raise FileExistsError('同名文件已存在')
                tmp=folder/('.'+name+'.upload');remaining=n
                try:
                    with tmp.open('xb') as f:
                        while remaining:
                            chunk=self.rfile.read(min(remaining,1024*1024))
                            if not chunk:raise IOError('文件复制中断')
                            f.write(chunk);remaining-=len(chunk)
                    if n==0:raise ValueError('空文件')
                    tmp.rename(dest)
                finally:tmp.unlink(missing_ok=True)
                return self.respond({'path':str(dest)})
            if n>200000:raise ValueError('请求太大')
            d=json.loads(self.rfile.read(n) or b'{}')
            if u.path=='/tuning':
                with LOCK:
                    if 'settings' in d:
                        cfg=tuning.validate(d['settings']);atomic(tuning_path(),json.dumps(cfg,indent=2))
                    return self.respond({'settings':saved_tuning(),'active':STATE.get('active_tuning') if STATE['busy'] else None,'choices':tuning.CHOICES})
            if u.path=='/bench_history':
                return self.respond({'runs':benchmark_history(),'folder':str(benchmark_root())})
            if u.path=='/benchmark':
                with LOCK:
                    if STATE['busy']:raise RuntimeError('请先结束或暂停当前运行')
                    spec=benchmark_spec(d)
                    STOP.clear();STATE.update(busy=True,jobs=[],log=[],eta_mode=None,batch_started=time.time(),batch_finished=None,message='准备对照实验',benchmark_id=None,active_tuning=spec['configs'][0])
                    threading.Thread(target=benchmark_worker,args=(spec,),daemon=True).start()
                return self.respond({'ok':True})
            if u.path=='/history':
                return self.respond(history_store().summary(str(d.get('query',''))[:500],str(d.get('mode',''))[:30],max(0,int(d.get('offset',0)))))
            if u.path=='/preview':
                with LOCK:j=next((x.copy() for x in STATE['jobs'] if x.get('output')==d.get('path') and x.get('stage') in ('完成','已存在，跳过','部分完成')),None)
                if not j:raise ValueError('没有对应的已完成任务')
                ja,_=read_srt(Path(j['ja_output']));zh,_=read_srt(Path(j['output']));flags=[]
                if j.get('report_output'):flags=json.loads(Path(j['report_output']).read_text(encoding='utf-8')).get('flags',[])
                by={}
                for f in flags:by.setdefault(str(f['id']),[]).append(f['reason'])
                return self.respond({'rows':[{'id':a[0],'time':a[1],'seconds':clock_seconds(a[1].split('-->')[0].strip()) or 0,'ja':a[2],'zh':b[2],'bilingual':t,'flags':by.get(a[0],[])} for a,b,t in zip(ja,zh,bilingual_rows(ja,zh))],'flags':flags,'video':j['file'] if Path(j['file']).suffix.lower() in ('.mp4','.m4v','.webm','.mov') else None})
            if u.path=='/choose':return self.respond({'paths':choose(bool(d['folder']))})
            if u.path=='/detect':
                error='';models=[]
                try:models=[m.get('name',m.get('model')) for m in api('/api/tags',timeout=3).get('models',[])]
                except Exception as e:error=str(e)
                return self.respond({'ffmpeg':binary('ffmpeg'),'whisper':binary('whisper'),'mlx':binary('mlx_whisper'),'models':models,'error':error})
            if u.path=='/open':
                p=Path(d.get('path') or ROOT).expanduser();p=p.parent if p.suffix.lower()=='.srt' else p;p.mkdir(parents=True,exist_ok=True);
                if sys.platform=='win32': os.startfile(str(p))
                else: subprocess.run(['open',str(p)],check=True)
                return self.respond({'ok':True})
            if u.path=='/pull4b' and MAC_APP:
                with LOCK:
                    if STATE['busy']:raise RuntimeError('已有任务运行')
                    STOP.clear();STATE.update(busy=True,jobs=[],log=[],eta_mode=None,batch_started=None,batch_finished=None,benchmark_id=None,message='正在下载 4B 模型')
                threading.Thread(target=pull_4b,daemon=True).start();return self.respond({'ok':True})
            if u.path=='/quit' and MAC_APP:
                with LOCK:
                    if STATE['busy']:raise RuntimeError('请先完成或暂停任务')
                    STATE['busy']=True
                self.respond({'ok':True});threading.Thread(target=self.server.shutdown,daemon=True).start();return
            if u.path=='/stop':STOP.set();return self.respond({'ok':True})
            if u.path=='/discard_pending' and MAC_APP:
                with LOCK:
                    if STATE['busy']:raise RuntimeError('请先暂停任务')
                    queue_file(d.get('task_mode','both')).unlink(missing_ok=True)
                return self.respond({'ok':True})
            if u.path=='/resume' and MAC_APP:
                with LOCK:
                    if STATE['busy']:raise RuntimeError('已有任务运行')
                    q=read_pending(d.get('task_mode','both'))
                    if not q:raise ValueError('没有待恢复任务')
                    entries=[t for t in q['tasks'] if t.get('status')!='complete'];cfg=q['config'];files=[Path(t['file']) for t in entries]
                    if not q.get('speed_revision'):
                        cfg=speed_queue_config(cfg);q['config']=cfg;q['speed_revision']=1;save_pending(q)
                    if d.get('task_mode')=='translate' and cfg.get('task_mode','both')=='both':
                        cfg=dict(cfg,task_mode='translate');q['config']=cfg
                    for t,p in zip(entries,files):
                        if file_identity(p)!=t['identity']:raise ValueError('原文件已变化，不能安全恢复：'+str(p))
                    warnings=preflight(files,cfg,entries)
                    if warnings and not d.get('allow_download'):return self.respond({'confirm':warnings})
                    save_pending(q)
                    STOP.clear();STATE.update(busy=True,jobs=[],log=[],eta_mode=None,batch_started=None,batch_finished=None,benchmark_id=None,message='正在恢复任务')
                    threading.Thread(target=worker,args=([],cfg,q,True),daemon=True).start()
                return self.respond({'ok':True})
            if u.path=='/start':
                if not d.get('paths'):raise ValueError('请先选择文件')
                if 'quality' in d:
                    if d['quality'] not in ('fast','auto','high'):raise ValueError('质量设置无效')
                    d.update(model_config(d))
                if d.get('task_mode','both') not in (*ASR_MODES,'translate','both'):raise ValueError('任务模式无效')
                if d['model'] not in ('translategemma:4b','translategemma:12b') or d['engine'] not in ('auto','whisper','mlx') or d['batch'] not in tuning.CHOICES['batch']:raise ValueError('配置无效')
                with LOCK:
                    if STATE['busy']:raise RuntimeError('已有队列运行')
                    pending=None
                    if MAC_APP:
                        d['tuning']=saved_tuning();d['batch']=d['tuning']['batch']
                        if read_pending(d.get('task_mode','both')):raise RuntimeError('本模式有未完成任务，请先继续或放弃任务记录（已保存字幕不删除）')
                        warnings=preflight(collect_for_mode(d['paths'],d),d)
                        if warnings and not d.get('allow_download'):return self.respond({'confirm':warnings})
                        pending=make_queue(d['paths'],d)
                    STOP.clear();STATE.update(busy=True,jobs=[],log=[],eta_mode=None,batch_started=None,batch_finished=None,benchmark_id=None,message='正在处理')
                    threading.Thread(target=worker,args=(d['paths'],d,pending,MAC_APP),daemon=True).start()
                return self.respond({'ok':True})
            self.respond({'error':'Not found'},404)
        except Exception as e:self.respond({'error':str(e)},400)

def main():
    setup_path()
    if sys.platform=='win32':
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    ROOT.mkdir(parents=True,exist_ok=True)
    if MAC_APP:cleanup_scratch()
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);url=f'http://127.0.0.1:{server.server_port}'
    print('Local Subtitle Studio: '+url,flush=True)
    session=os.environ.get('LSS_SESSION_FILE')
    if session:atomic(Path(session),json.dumps({'url':url,'token':TOKEN,'pid':os.getpid()}))
    else:webbrowser.open(url)
    try:server.serve_forever()
    except KeyboardInterrupt:STOP.set();print('\n已退出。')
    finally:
        server.server_close()
        if session:
            try:
                p=Path(session)
                if json.loads(p.read_text())['token']==TOKEN:p.unlink()
            except (OSError,ValueError,KeyError):pass
        if sys.platform=='win32': ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
if __name__=='__main__':main()
