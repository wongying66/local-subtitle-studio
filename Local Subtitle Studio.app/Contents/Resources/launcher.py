"""Own the local server for exactly the lifetime of the native Mac window."""
import fcntl,json,os,subprocess,sys,time,urllib.request,re,signal
from pathlib import Path
ROOT=Path.home()/"Library/Application Support/Local Subtitle Studio Mac"
SESSION=ROOT/'session.json'; LOG=ROOT/'startup.log'
OPENER=urllib.request.build_opener(urllib.request.ProxyHandler({}))

def request(session,path,payload=None,timeout=1):
    url=session['url'];token=session['token']
    if not re.fullmatch(r'http://127\.0\.0\.1:\d{1,5}',url):raise ValueError('非法本地地址')
    data=None if payload is None else json.dumps(payload).encode()
    req=urllib.request.Request(url+path,data=data,headers={'X-Studio-Token':token,'Content-Type':'application/json'})
    with OPENER.open(req,timeout=timeout) as r:return json.load(r)

def current():
    try:
        data=json.loads(SESSION.read_text());request(data,'/status');return data
    except Exception:return None

def shutdown_server(p,session,grace=4):
    """Ask worker to pause, then shut down only this launcher's process group."""
    if session and p.poll() is None:
        try:request(session,'/stop',{},timeout=.8)
        except Exception:pass
        deadline=time.monotonic()+grace
        while p.poll() is None and time.monotonic()<deadline:
            try:
                if not request(session,'/status',timeout=.5)['busy']:
                    request(session,'/quit',{},timeout=.8);p.wait(timeout=1);break
            except Exception:pass
            time.sleep(.15)
    # The group belongs to our own newly spawned server; ffmpeg/Whisper inherit it.
    # An externally running Ollama service is deliberately not terminated.
    try:os.killpg(p.pid,signal.SIGTERM)
    except ProcessLookupError:pass
    try:p.wait(timeout=2)
    except subprocess.TimeoutExpired:pass
    try:os.killpg(p.pid,signal.SIGKILL)
    except ProcessLookupError:pass
    try:p.wait(timeout=2)
    except subprocess.TimeoutExpired:pass

def launch():
    ROOT.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (ROOT/'launch.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return # Finder normally activates the already running window.
        old=current()
        if old:
            if request(old,'/status')['busy']:raise RuntimeError('旧版工作台仍在处理任务。请在旧版网页暂停任务并退出工作台，再打开新版。')
            request(old,'/quit',{})
            for _ in range(50):
                if not current():break
                time.sleep(.1)
            else:raise RuntimeError('旧版服务尚未退出，请先退出旧版。')
        SESSION.unlink(missing_ok=True)
        try:
            with OPENER.open('http://127.0.0.1:11434/api/tags',timeout=1):pass
        except Exception:
            subprocess.run(['/usr/bin/open','-a','Ollama'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        env=dict(os.environ,LSS_MAC_APP='1',LSS_NATIVE_WINDOW='1',LSS_SESSION_FILE=str(SESSION),PYTHONUNBUFFERED='1')
        p=None;ui=None;wake=None;session=None
        with LOG.open('wb') as log:
            try:
                p=subprocess.Popen([sys.executable,str(Path(__file__).with_name('studio.py'))],stdin=subprocess.DEVNULL,stdout=log,stderr=log,env=env,start_new_session=True)
                for _ in range(100):
                    session=current()
                    if session and session.get('pid')==p.pid:break
                    if p.poll() is not None:raise RuntimeError('本地服务启动失败。日志：'+str(LOG))
                    time.sleep(.15)
                else:raise RuntimeError('本地服务未就绪。日志：'+str(LOG))
                # Stay awake only while the server is alive.
                wake=subprocess.Popen(['/usr/bin/caffeinate','-i','-w',str(p.pid)],stdin=subprocess.DEVNULL,stdout=log,stderr=log)
                ui=subprocess.Popen(['/usr/bin/osascript','-l','JavaScript',str(Path(__file__).with_name('window.js')),session['url']],stdin=subprocess.DEVNULL,stdout=log,stderr=log)
                while ui.poll() is None and p.poll() is None:time.sleep(.2)
                if ui.poll() is not None and ui.returncode:raise RuntimeError('应用窗口启动或运行失败。日志：'+str(LOG))
                if p.poll() is not None and p.returncode != 0:raise RuntimeError('本地服务意外退出。日志：'+str(LOG))
            finally:
                if ui and ui.poll() is None:ui.terminate()
                if p:shutdown_server(p,session)
                if wake and wake.poll() is None:wake.terminate()
                try:
                    if session and json.loads(SESSION.read_text()).get('token')==session['token']:SESSION.unlink(missing_ok=True)
                except (OSError,ValueError):pass

def main():
    def interrupt(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,interrupt);signal.signal(signal.SIGINT,interrupt)
    try:launch()
    except KeyboardInterrupt:pass
    except Exception as e:
        subprocess.run(['/usr/bin/osascript','-e','on run argv','-e','display alert "字幕工作台启动失败" message (item 1 of argv) as warning','-e','end run',str(e)])
        return 1
    return 0
if __name__=='__main__':sys.exit(main())
