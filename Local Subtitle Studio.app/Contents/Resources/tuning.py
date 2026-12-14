"""Validated, persistent configuration and independent benchmark helpers."""
import hashlib, json, math, re, unicodedata
DEFAULTS={'chunk':120,'batch':6,'num_ctx':4096,'keep_alive':2,'timeout':15,'disk':1,'retries':1,'no_speech':0.6,'temperature':0.0,'previous':False,'eta_window':16}
CHOICES={'chunk':(60,120,180,300),'batch':(1,3,4,6,8,9,12),'num_ctx':(2048,4096,8192),'keep_alive':(0,2,5,15),'timeout':(5,10,15,20,30),'disk':(1,2,3,5,10),'retries':(0,1,2),'no_speech':(0.4,0.6,0.8),'temperature':(0.,0.2,0.4),'previous':(False,True),'eta_window':(4,8,16,24,32)}
FACTORS={'chunk','batch','num_ctx','no_speech','temperature','previous'}
TRANSLATION_FACTORS={'batch','num_ctx'}
def validate(data):
    if not isinstance(data,dict) or set(data)-set(DEFAULTS):raise ValueError('高级配置字段无效')
    out=dict(DEFAULTS)
    for k,v in data.items():
        if isinstance(v,bool)!=(k=='previous') or v not in CHOICES[k]:raise ValueError('参数超出范围：'+k)
        out[k]=next(x for x in CHOICES[k] if x==v)
    return out

def load(path):
    if not path.exists():return dict(DEFAULTS)
    return validate(json.loads(path.read_text(encoding='utf-8')))

def fingerprint(cfg,keys=None):
    return hashlib.sha256(json.dumps({k:cfg[k] for k in sorted(keys or cfg)},sort_keys=True).encode()).hexdigest()[:16]

def trials(base,factor,values):
    base=validate(base)
    if factor not in FACTORS or not isinstance(values,list) or not 2<=len(values)<=4:raise ValueError('请选择一个因素及2–4个候选值')
    out=[]
    for v in values:
        c=validate(dict(base,**{factor:v}))
        if c not in out:out.append(c)
    if len(out)<2:raise ValueError('至少需要两个不同参数')
    return out

def normalized(text):
    return ''.join(c for c in unicodedata.normalize('NFKC',text).casefold() if not c.isspace() and not unicodedata.category(c).startswith('P'))

def cer(reference,hypothesis):
    a,b=normalized(reference),normalized(hypothesis)
    if not a:return None
    # Limit quadratic work on abnormally large transcriptions.
    if len(a)*len(b)>25_000_000:return None
    row=list(range(len(b)+1))
    for i,x in enumerate(a,1):
        new=[i]
        for j,y in enumerate(b,1):new.append(min(row[j]+1,new[-1]+1,row[j-1]+(x!=y)))
        row=new
    return row[-1]/len(a)
