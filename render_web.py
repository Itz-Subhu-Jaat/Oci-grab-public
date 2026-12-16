import json, logging, os, signal, threading, time, uuid, copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.parse import urlencode
import grabber

LOG=logging.getLogger('ophelia')
STATUS={'phase':'starting','attempts':0,'next_at':0}

class Store:
    def __init__(self):
        self.token=os.environ['OPHELIA_DB_TOKEN']
        self.url=os.environ['SUPABASE_URL'].rstrip('/')+'/rest/v1/ophelia_worker_state_v7'
        self.key=os.environ['SUPABASE_PUBLISHABLE_KEY']
        self.owner=str(uuid.uuid4())
        self.version=None
        self.io_lock=threading.Lock()
        self.pending_lock=threading.Lock()
        self.pending=None
        self.failure=None
        self.closed=threading.Event()
        self.wake=threading.Event()
        self.writer=None
    def call(self,method,params,data=None):
        req=Request(self.url+'?'+urlencode(params),data=json.dumps(data).encode() if data is not None else None,method=method,headers={'apikey':self.key,'x-ophelia-token':self.token,'Content-Type':'application/json','Prefer':'return=representation'})
        with urlopen(req,timeout=15) as response:
            return json.load(response)
    def claim(self):
        rows=self.call('GET',{'id':'eq.1','select':'*'})
        if len(rows)!=1: raise RuntimeError('State unavailable; check database token')
        row=rows[0]
        if row['lease_until']>time.time(): return None
        v=row['version']
        s=row['state'] or {'attempts':int(os.getenv('INITIAL_ATTEMPTS','0')),'delay':max(65,min(90,int(os.getenv('INITIAL_DELAY','90')))),'next_at':0}
        rows=self.call('PATCH',{'id':'eq.1','version':'eq.'+str(v)},{'owner':self.owner,'version':v+1,'lease_until':time.time()+600,'state':s})
        if not rows: return None
        self.version=v+1
        return s
    def check(self):
        if self.failure is not None:
            raise RuntimeError('Background state checkpoint failed') from self.failure
    def checkpoint(self,s):
        self.check()
        with self.pending_lock:
            self.pending=copy.deepcopy(s)
        self.wake.set()
    def start_writer(self):
        self.writer=threading.Thread(target=self.write_loop,daemon=True)
        self.writer.start()
    def write_loop(self):
        while not self.closed.is_set():
            self.wake.wait(1)
            self.wake.clear()
            if self.closed.is_set(): return
            try:
                with self.io_lock:
                    with self.pending_lock:
                        s=self.pending
                        self.pending=None
                    if s is not None: self._persist(s)
            except Exception as ex:
                self.failure=ex
                return
    def persist(self,s):
        with self.io_lock:
            self.check()
            with self.pending_lock:
                self.pending=None
            self._persist(copy.deepcopy(s))
    def _persist(self,s):
        if self.version is None: raise RuntimeError('No worker lease')
        v=self.version
        rows=self.call('PATCH',{'id':'eq.1','owner':'eq.'+self.owner,'version':'eq.'+str(v),'lease_until':'gt.'+str(time.time())},{'version':v+1,'lease_until':time.time()+600,'state':s})
        if len(rows)!=1: raise RuntimeError('Worker lease lost; stopping')
        self.version=v+1
        STATUS.update(phase='success' if s.get('success') else 'accepted' if s.get('accepted') else 'running',attempts=s['attempts'],next_at=s.get('next_at',0),capacity_checks=s.get('capacity_checks',0),capacity=s.get('capacity_rows',[]),capacity_error=s.get('capacity_error'),capacity_delay=s.get('capacity_delay'),capacity_attempts=s.get('capacity_attempts',0),capacity_diagnostic={k:v for k,v in s.get('capacity_staged_v1',{}).items() if k in ('stage','sent','results','done','outcome')})
    def release(self):
        self.closed.set()
        self.wake.set()
        if self.writer: self.writer.join(timeout=20)
        with self.io_lock:
            if self.version is not None:
                self.call('PATCH',{'id':'eq.1','owner':'eq.'+self.owner,'version':'eq.'+str(self.version)},{'version':self.version+1,'lease_until':0,'owner':None})
                self.version=None

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ('/','/health','/status'):
            self.send_error(404); return
        data=json.dumps({**STATUS,'seconds_to_retry':max(0,int(STATUS['next_at']-time.time()))}).encode()
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length',str(len(data)))
        self.end_headers(); self.wfile.write(data)
    def log_message(self,*args): pass

def worker():
    while not grabber.STOP:
        store=None
        try:
            store=Store()
            s=store.claim()
            if s is None:
                STATUS['phase']='waiting_for_lease'
                grabber.wait(60); continue
            store.persist(s)
            store.start_writer()
            d,cfg=grabber.load_settings()
            # grabber synchronously persists the retry token under the lease before each launch.
            cloud=grabber.Cloud(d,cfg)
            grabber.run(cloud,store,s)
            if s.get('success'):
                STATUS['phase']='success'; return
        except Exception as e:
            STATUS['phase']='retrying_configuration_or_database'
            LOG.error('Worker stopped safely: %s',type(e).__name__)
        finally:
            if store:
                try: store.release()
                except Exception: pass
        grabber.wait(120)

def main():
    server=ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','10000'))),Handler)
    server.timeout=1
    for sig in (signal.SIGINT,signal.SIGTERM): signal.signal(sig,grabber.stop)
    t=threading.Thread(target=worker,daemon=True); t.start()
    while not grabber.STOP: server.handle_request()
    server.server_close(); t.join(timeout=35)

if __name__=='__main__': main()
