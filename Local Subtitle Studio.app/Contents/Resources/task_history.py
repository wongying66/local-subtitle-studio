"""Local-only history. Full content fingerprints, per-mode results and SRT backups."""
import contextlib, hashlib, os, sqlite3, tempfile, time
from pathlib import Path

SCHEMA='''
CREATE TABLE IF NOT EXISTS fingerprints(path TEXT PRIMARY KEY, signature TEXT NOT NULL, digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS results(digest TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL, origin TEXT NOT NULL, source TEXT NOT NULL, output TEXT NOT NULL, updated REAL NOT NULL, duration REAL, lines INTEGER NOT NULL, warning TEXT, subtitle BLOB NOT NULL, report BLOB, PRIMARY KEY(digest,mode));
CREATE TABLE IF NOT EXISTS bindings(path TEXT NOT NULL, mode TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(path,mode));
CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY, digest TEXT, mode TEXT NOT NULL, source TEXT NOT NULL, output TEXT, status TEXT NOT NULL, action TEXT NOT NULL, ended REAL NOT NULL, elapsed REAL NOT NULL, duration REAL, lines INTEGER, units REAL, seconds REAL, error TEXT);
CREATE INDEX IF NOT EXISTS attempts_mode ON attempts(mode,ended);
CREATE INDEX IF NOT EXISTS results_updated ON results(updated);
'''
class History:
    def __init__(self, directory): self.path=Path(directory)/'task-history.sqlite3'
    @contextlib.contextmanager
    def db(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        c=sqlite3.connect(str(self.path),timeout=10)
        c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA journal_mode=WAL'); c.execute('PRAGMA synchronous=FULL'); c.executescript(SCHEMA)
            with c: yield c
        finally: c.close()
    def fingerprint(self,p,check=lambda:None):
        p=Path(p); st=p.stat(); sig=self.signature(st)
        with self.db() as c:
            row=c.execute('SELECT digest FROM fingerprints WHERE path=? AND signature=?',(str(p.resolve()),sig)).fetchone()
        if row:return row['digest']
        h=hashlib.sha256()
        with p.open('rb') as f:
            for data in iter(lambda:f.read(4*1024*1024),b''):
                check(); h.update(data)
        if self.signature(p.stat())!=sig:raise ValueError('文件在计算指纹时发生变化，请重新导入')
        digest=h.hexdigest()
        with self.db() as c:c.execute('INSERT OR REPLACE INTO fingerprints VALUES(?,?,?)',(str(p.resolve()),sig,digest))
        return digest
    @staticmethod
    def signature(st):return ':'.join(str(v) for v in (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns))
    def possible(self,p,mode):
        size=Path(p).stat().st_size
        with self.db() as c:
            return bool(c.execute("SELECT 1 FROM fingerprints f JOIN results r ON f.digest=r.digest WHERE r.mode=? AND f.signature LIKE ? LIMIT 1",(mode,f'%:%:{size}:%:%')).fetchone())
    def cached(self,p):
        p=Path(p)
        with self.db() as c:
            r=c.execute('SELECT digest FROM fingerprints WHERE path=? AND signature=?',(str(p.resolve()),self.signature(p.stat()))).fetchone()
        return r['digest'] if r else None
    def get(self,digest,mode):
        if not digest:return None
        with self.db() as c:r=c.execute('SELECT * FROM results WHERE digest=? AND mode=?',(digest,mode)).fetchone()
        return dict(r) if r else None
    def check_binding(self,path,mode,digest):
        if not Path(path).exists():return
        with self.db() as c:r=c.execute('SELECT digest FROM bindings WHERE path=? AND mode=?',(str(Path(path).resolve()),mode)).fetchone()
        if r and r['digest']!=digest:raise ValueError('原始内容已变化；同名旧字幕未覆盖，请先移走旧字幕：'+str(path))
    def record(self,digest,mode,source,output,status,action,duration,lines,warning,elapsed=0,units=0,seconds=0,error=None,report=None):
        now=time.time(); data=Path(output).read_bytes() if output and status in ('完成','部分完成','已存在，跳过') else None
        with self.db() as c:
            if digest and data:
                previous=c.execute('SELECT status,origin FROM results WHERE digest=? AND mode=?',(digest,mode)).fetchone()
                normalized='部分完成' if status=='部分完成' else '完成'
                # Never replace a complete backup with a partial one. Imported results are distinct from measured runs.
                if not previous or previous['status']!='完成' or normalized=='完成':
                    origin=previous['origin'] if previous and action=='历史恢复' else ('历史导入' if action=='已有字幕' and not previous else (previous['origin'] if previous and action=='已有字幕' else '本机生成'))
                    c.execute('INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(digest,mode,normalized,origin,str(source),str(output),now,duration,lines or 0,warning,data,report))
                c.execute('INSERT OR REPLACE INTO bindings VALUES(?,?,?)',(str(Path(output).resolve()),mode,digest))
            c.execute('INSERT INTO attempts(digest,mode,source,output,status,action,ended,elapsed,duration,lines,units,seconds,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(digest,mode,str(source),str(output) if output else None,status,action,now,elapsed,duration,lines,units,seconds,error))
    @staticmethod
    def restore(path,data):
        p=Path(path);p.parent.mkdir(parents=True,exist_ok=True)
        # Exclusive creation: never overwrite an existing subtitle, even on a race.
        fd,tmp=tempfile.mkstemp(prefix='.lss-history-',dir=p.parent)
        try:
            with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
            os.link(tmp,p)
        finally:os.unlink(tmp)
    def rate(self,mode):
        with self.db() as c:r=c.execute("SELECT units,seconds FROM attempts WHERE mode=? AND action='新生成' AND status='完成' AND units>0 AND seconds>0 ORDER BY id DESC LIMIT 20",(mode,)).fetchall()
        return (sum(x['units'] for x in r),sum(x['seconds'] for x in r)) if r else None
    def summary(self,query='',mode='',offset=0):
        with self.db() as c:
            totals=dict(c.execute("SELECT count(*) AS results, sum(CASE WHEN status='完成' THEN 1 ELSE 0 END) AS complete, sum(CASE WHEN status='部分完成' THEN 1 ELSE 0 END) AS partial, count(DISTINCT CASE WHEN mode!='translate' AND status='完成' THEN digest END) AS media_count, sum(CASE WHEN status='完成' AND mode!='translate' THEN coalesce(duration,0) ELSE 0 END) AS audio_seconds, sum(CASE WHEN status='完成' AND mode='translate' THEN lines ELSE 0 END) AS translated_lines, sum(CASE WHEN origin='历史导入' THEN 1 ELSE 0 END) AS imported FROM results").fetchone())
            attempts=dict(c.execute("SELECT count(*) AS attempts, sum(CASE WHEN action IN ('已有字幕','历史恢复') THEN 1 ELSE 0 END) AS reused, sum(CASE WHEN status='失败' THEN 1 ELSE 0 END) AS failed, sum(CASE WHEN action='新生成' THEN elapsed ELSE 0 END) AS processing_seconds FROM attempts").fetchone())
            by_mode=[dict(r) for r in c.execute("SELECT mode, count(*) AS count, sum(CASE WHEN status='完成' THEN 1 ELSE 0 END) AS complete, sum(CASE WHEN status='部分完成' THEN 1 ELSE 0 END) AS partial FROM results GROUP BY mode")]
            where='WHERE (?=\'\' OR mode=?) AND (instr(lower(source),lower(?))>0 OR instr(lower(coalesce(output,\'\')),lower(?))>0)'
            params=(mode,mode,query,query)
            count=c.execute('SELECT count(*) FROM attempts '+where,params).fetchone()[0]
            rows=[dict(r) for r in c.execute('SELECT mode,source,output,status,action,ended,elapsed,duration,lines,error FROM attempts '+where+' ORDER BY id DESC LIMIT 50 OFFSET ?',(*params,offset))]
        return {'totals':{k:v or 0 for k,v in {**totals,**attempts}.items()},'by_mode':by_mode,'rows':rows,'count':count,'offset':offset,'path':str(self.path)}
