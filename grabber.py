import base64, fcntl, json, logging, os, random, re, signal, time, uuid, queue, threading
from pathlib import Path
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import oci

logging.basicConfig(level=logging.INFO, format='[%(asctime)s] %(message)s')
LOG=logging.getLogger('ophelia')
ACTIVE={'PROVISIONING','STARTING','RUNNING','STOPPING','STOPPED','CREATING','MOVING'}
ATTACHED={'ATTACHING','ATTACHED','DETACHING'}
STOP=False

def stop(*_):
    global STOP
    STOP=True

def wait(seconds):
    until=time.monotonic()+max(0,seconds)
    while not STOP and time.monotonic()<until:
        time.sleep(min(1,max(0,until-time.monotonic())))

def spec(n):
    c=2 if n%12==0 else 1
    return c,c*6

def classify(status,message):
    m=message.lower()
    if status==429 or 'toomanyrequests' in m or 'throttl' in m: return 'rate'
    if any(x in m for x in ('out of host capacity','outofhostcapacity','insufficient capacity')): return 'capacity'
    if re.search(r'quotaexceeded|limitexceeded|quota.*exceed|limit.*exceed|service limit',m): return 'quota'
    if re.search(r'alreadyattached|attached to|volume.*attached|attached.*volume',m): return 'attached'
    if status in (401,403,404): return 'auth'
    if status is None or status>=500: return 'uncertain'
    return 'other'

def retry(s,kind,jitter):
    if kind=='rate':
        s['delay']=min(90,s['delay']+5)
        return 90+jitter
    return (max(120,s['delay']) if kind in ('quota','auth','attached','preflight') else s['delay'])+jitter

def throttle_delay(error, fallback=120):
    """Respect Retry-After (seconds or HTTP date); never shorten cooldown."""
    headers={str(k).lower():v for k,v in (getattr(error,'headers',None) or {}).items()}
    raw=headers.get('retry-after')
    if raw is None: return fallback
    try:
        return max(fallback,float(raw))
    except (ValueError,TypeError):
        try: return max(fallback,parsedate_to_datetime(str(raw)).timestamp()-time.time())
        except (ValueError,TypeError,OverflowError): return fallback

def capacity_interval():
    return max(90,int(os.getenv('CAPACITY_REPORT_INTERVAL','90')))

def capacity_diagnostic(cloud,path,s):
    """Opt-in, single bounded sample during an existing launch cooldown."""
    if os.getenv('CAPACITY_DIAGNOSTIC','0')!='1' or s.get('capacity_diagnostic_done'):
        return
    if s.get('pending') or s.get('accepted') or s.get('success'):
        return
    # Never sample during a shared rate-limit cooldown.
    if time.time()<s.get('capacity_next_at',0) and s.get('capacity_error'):
        return
    if s.get('next_at',0)-time.time()<65:
        return
    s['capacity_diagnostic_done']=True
    save(path,s)
    started=time.monotonic()
    count=0
    outcome='completed'
    for n in range(1,7):
        if STOP or s['next_at']-time.time()<15:
            outcome='stopped before launch deadline'
            break
        try:
            rows,elapsed=cloud.capacity()
            count+=1
            s['capacity_rows']=rows
            s['capacity_checks']=s.get('capacity_checks',0)+1
            LOG.info('Diagnostic %s/6 | %.2fs | %s',n,elapsed,rows)
        except Exception as e:
            status,msg=describe(e)
            outcome=f'HTTP {status}' if status else type(e).__name__
            s['capacity_error']=str(status) if status else type(e).__name__
            if classify(status,msg)=='rate':
                delay=throttle_delay(e,120)
                s['next_at']=max(s['next_at'],time.time()+delay)
                s['capacity_next_at']=s['next_at']
            LOG.warning('Capacity diagnostic stopped: %s',msg)
            break
        if n<6:
            wait(10)
    elapsed=round(time.monotonic()-started,2)
    s['capacity_next_at']=max(s.get('capacity_next_at',0),time.time()+capacity_interval())
    s['capacity_diagnostic_result']={'successful':count,'elapsed_seconds':elapsed,'outcome':outcome}
    save(path,s)
    report(f'Capacity diagnostic: {count}/6 successful | {elapsed}s | {outcome}. Sample only; not an exact rate limit.')

STAGED_GAPS=(5,4,3,2,1)
STAGED_COUNT=50

def staged_enabled(s):
    return os.getenv('CAPACITY_STAGED_DIAGNOSTIC','0')=='1' and not s.get('capacity_staged_v1',{}).get('done')

def staged_stop(path,s,outcome,error=None):
    d=s.get('capacity_staged_v1')
    if not d or d.get('done'): return
    d.update(done=True,outcome=outcome,inflight=False,finished_at=time.time())
    if error is not None: d['error']=error
    s['capacity_next_at']=max(s.get('capacity_next_at',0),time.time()+capacity_interval())
    save(path,s)
    summary=' | '.join(f"{gap}s: {v['ok']}/{STAGED_COUNT}" for gap,v in d['results'].items())
    report(f"Staged capacity diagnostic stopped: {outcome} | {summary} | {d['sent']} total requests. Observed sample, not a guaranteed rate limit.")

def capacity_staged_diagnostic(cloud,path,s):
    """One bounded staged campaign; serial checks only inside launch waits."""
    if not staged_enabled(s) or s.get('pending') or s.get('accepted') or s.get('success'):
        return
    if time.time()<s.get('oci_cooldown_until',0):
        return
    if time.time()<s.get('capacity_next_at',0) and s.get('capacity_error'):
        return
    if s.get('next_at',0)-time.time()<45 or STOP:
        return
    d=s.setdefault('capacity_staged_v1',{'stage':0,'sent':0,'results':{},'next_probe_at':0,'done':False,'inflight':False,'started_at':time.time()})
    if d.get('inflight'):
        staged_stop(path,s,'interrupted request; not repeating unknown outcome')
        return
    while not STOP and not d['done']:
        if s['next_at']-time.time()<45: return
        gap=STAGED_GAPS[d['stage']]
        v=d['results'].setdefault(str(gap),{'ok':0,'seconds_sum':0.0,'min_seconds':None,'max_seconds':0.0})
        due=d.get('next_probe_at',0)-time.time()
        if due>0:
            if s['next_at']-time.time()<45+due: return
            wait(due)
            if STOP: return
        if s['next_at']-time.time()<45: return
        # Count before the request; an uncertain crash never adds extra probes.
        d['sent']+=1
        d['inflight']=True
        save(path,s)
        try:
            rows,elapsed=cloud.capacity()
        except Exception as e:
            status,msg=describe(e)
            s['capacity_error']=str(status) if status else type(e).__name__
            if classify(status,msg)=='rate':
                delay=throttle_delay(e,120)
                s['oci_cooldown_until']=max(s.get('oci_cooldown_until',0),time.time()+delay)
                s['next_at']=max(s['next_at'],s['oci_cooldown_until'])
                s['capacity_next_at']=max(s.get('capacity_next_at',0),s['oci_cooldown_until'])
            staged_stop(path,s,f"HTTP {status}" if status else type(e).__name__,msg)
            return
        d['inflight']=False
        if not rows:
            staged_stop(path,s,'empty capacity response')
            return
        s['capacity_rows']=rows
        s['capacity_checks']=s.get('capacity_checks',0)+1
        s['capacity_error']=None
        v['ok']+=1
        v['seconds_sum']+=elapsed
        v['min_seconds']=elapsed if v['min_seconds'] is None else min(v['min_seconds'],elapsed)
        v['max_seconds']=max(v['max_seconds'],elapsed)
        d['next_probe_at']=time.time()+gap
        LOG.info('Staged diagnostic %ss | %s/%s | total %s/250 | %.2fs | %s',gap,v['ok'],STAGED_COUNT,d['sent'],elapsed,rows)
        finished=v['ok']>=STAGED_COUNT
        if finished:
            d['stage']+=1
            if d['stage']>=len(STAGED_GAPS):
                staged_stop(path,s,'completed all stages')
                return
        save(path,s)
        if any(row.get('status')=='AVAILABLE' for row in rows):
            LOG.info('Capacity available during sample; normal launch cooldown remains in effect.')
        if finished:
            report(f"Capacity diagnostic {gap}s: {v['ok']}/{STAGED_COUNT} successful | avg {v['seconds_sum']/v['ok']:.2f}s | next stage {STAGED_GAPS[d['stage']]}s")
        # A stage can span several cooldown windows; no parallel launch or probe.
        if s['next_at']-time.time()<45: return

def describe(e):
    if isinstance(e,oci.exceptions.ServiceError):
        return int(e.status),f'[{e.status} / {e.code}] {e.message} | request-id: {e.request_id}'
    return None,f'{type(e).__name__}: {str(e)}'

def save(path,s):
    if hasattr(path, 'persist'):
        path.persist(s)
        return
    tmp=path.with_suffix('.tmp')
    with tmp.open('w') as f:
        json.dump(s,f,indent=2); f.flush(); os.fsync(f.fileno())
    os.replace(tmp,path)
    fd=os.open(path.parent,os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)

def stamp():
    return datetime.now(timezone.utc).isoformat()

def load_settings():
    d=json.loads(Path(__file__).with_name('settings.json').read_text())
    for k in d:
        d[k]=os.getenv('OCI_'+k.upper(),d[k])
    missing=[k for k,v in d.items() if not v]
    if missing: raise ValueError('Missing OCI settings: '+', '.join(missing))
    key=os.getenv('OCI_PRIVATE_KEY','').strip()
    if not key and os.getenv('OCI_PRIVATE_KEY_B64'):
        key=base64.b64decode(os.environ['OCI_PRIVATE_KEY_B64'],validate=True).decode()
    key=key.replace('\\n','\n')
    if 'PRIVATE KEY-----' not in key: raise ValueError('Set OCI_PRIVATE_KEY_B64 or OCI_PRIVATE_KEY in environment')
    cfg={k:d[k] for k in ('region','tenancy','user','fingerprint')}
    cfg['key_content']=key
    if os.getenv('OCI_KEY_PASSPHRASE'): cfg['pass_phrase']=os.environ['OCI_KEY_PASSPHRASE']
    oci.config.validate_config(cfg)
    return d,cfg

def report(msg,ping=False):
    LOG.info('%s',msg)
    url=os.getenv('DISCORD_WEBHOOK','').strip()
    if not url: return True
    for i in range(0,len(msg),1850):
        body=json.dumps({'content':msg[i:i+1850],'allowed_mentions':{'parse':['everyone'] if ping and i==0 else []}}).encode()
        delivered=False
        for _ in range(2):
            try:
                with urlopen(Request(url,data=body,headers={'Content-Type':'application/json','User-Agent':'OpheliaRecovery/6'},method='POST'),timeout=10) as r:
                    delivered=r.status in (200,204)
                if delivered: break
            except HTTPError as e:
                LOG.warning('Discord HTTP %s',e.code)
                if e.code==429:
                    try: wait(min(60,max(1,float(e.headers.get('Retry-After','2')))))
                    except ValueError: wait(2)
                elif e.code>=500: wait(3)
                else: break
            except Exception as e:
                LOG.warning('Discord delivery failed: %s',type(e).__name__); wait(3)
        if not delivered: return False
    return True

class Cloud:
    def __init__(self,d,cfg):
        self.d=d
        kw=dict(timeout=(8,25),retry_strategy=oci.retry.NoneRetryStrategy())
        self.c=oci.core.ComputeClient(cfg,**kw)
        self.b=oci.core.BlockstorageClient(cfg,**kw)
        self.v=oci.core.VirtualNetworkClient(cfg,**kw)
    def pages(self,fn,*a,**k):
        page=None
        while True:
            r=fn(*a,**k,**({'page':page} if page else {}))
            yield from r.data or []
            page=r.next_page
            if not page: return
    def inspect(self,p):
        d=self.d
        vol=self.b.get_boot_volume(d['boot_volume']).data
        for a in self.pages(self.c.list_boot_volume_attachments,d['availability_domain'],d['tenancy'],boot_volume_id=d['boot_volume']):
            if a.lifecycle_state not in ATTACHED: continue
            inst=self.c.get_instance(a.instance_id).data
            if inst.lifecycle_state in ACTIVE and inst.shape=='VM.Standard.A1.Flex' and (inst.display_name==d['name'] or (p and (inst.freeform_tags or {}).get('ophelia-attempt')==p['token'])):
                return 'found',inst
            return 'busy',None
        for inst in self.pages(self.c.list_instances,d['tenancy'],display_name=d['name']):
            if inst.lifecycle_state not in ACTIVE: continue
            if p and (inst.freeform_tags or {}).get('ophelia-attempt')==p['token']:
                return 'found',inst
            return 'busy',None
        return ('clear' if vol.lifecycle_state=='AVAILABLE' else 'busy'),None
    def capacity(self):
        m=oci.core.models
        details=m.CreateComputeCapacityReportDetails(
            compartment_id=self.d['tenancy'],
            availability_domain=self.d['availability_domain'],
            shape_availabilities=[
                m.CreateCapacityReportShapeAvailabilityDetails(
                    instance_shape='VM.Standard.A1.Flex',
                    instance_shape_config=m.CapacityReportInstanceShapeConfig(ocpus=c,memory_in_gbs=c*6))
                for c in (1,2)])
        start=time.monotonic()
        response=self.c.create_compute_capacity_report(details,retry_strategy=oci.retry.NoneRetryStrategy())
        rows=[]
        for item in response.data.shape_availabilities or []:
            cfg=item.instance_shape_config
            rows.append({'ocpus':cfg.ocpus if cfg else None,
                         'ram':cfg.memory_in_gbs if cfg else None,
                         'status':item.availability_status,
                         'count':item.available_count})
        return rows,round(time.monotonic()-start,2)

    def backup_count(self):
        return sum(b.lifecycle_state in ('AVAILABLE','CREATING','REQUEST_RECEIVED') for b in self.pages(self.b.list_boot_volume_backups,self.d['tenancy'],boot_volume_id=self.d['boot_volume']))
    def launch(self,p):
        d=self.d; m=oci.core.models
        details=m.LaunchInstanceDetails(
            availability_domain=d['availability_domain'],compartment_id=d['tenancy'],shape='VM.Standard.A1.Flex',
            shape_config=m.LaunchInstanceShapeConfigDetails(ocpus=p['ocpu'],memory_in_gbs=p['ram']),
            source_details=m.InstanceSourceViaBootVolumeDetails(boot_volume_id=d['boot_volume']),
            create_vnic_details=m.CreateVnicDetails(subnet_id=d['subnet'],assign_public_ip=True),
            display_name=d['name'],freeform_tags={'ophelia-attempt':p['token']})
        return self.c.launch_instance(details,opc_retry_token=p['token'],retry_strategy=oci.retry.NoneRetryStrategy()).data
    def public_ip(self,i):
        for a in self.pages(self.c.list_vnic_attachments,self.d['tenancy'],instance_id=i):
            if a.lifecycle_state=='ATTACHED' and a.vnic_id:
                v=self.v.get_vnic(a.vnic_id).data
                if v.public_ip: return v.public_ip
        return ''

def record(s,path,i,p):
    s['accepted']={'id':i.id,'spec':f"{p['ocpu']} OCPU / {p['ram']} GB" if p else 'existing A1','restored':stamp()}
    s.pop('pending',None); save(path,s)

def run_legacy(cloud,path,s):
    need_check=True; checked=0
    report(f'Ophelia v9 SDK worker | attempts={s["attempts"]} | base={s["delay"]}s')
    while not STOP:
        if os.getenv('CAPACITY_STAGED_DIAGNOSTIC','0')=='1':
            capacity_staged_diagnostic(cloud,path,s)
        else:
            capacity_diagnostic(cloud,path,s)
        while not STOP and s.get('next_at',0)>time.time():
            wait(min(120,max(0,s['next_at']-time.time())))
            if not STOP and s['next_at']>time.time(): save(path,s)
        if STOP: break
        if s.get('success'):
            x=s['success']
            if not x.get('notified'):
                if report(f'@everyone A1 RUNNING | {x["spec"]} | instance: {x["id"]} | IP: {x["ip"] or "pending; see OCI Console"}',True):
                    x['notified']=True; save(path,s)
                else: wait(120); continue
            LOG.info('SUCCESS recorded. No more launch requests.')
            return 0
        if s.get('accepted'):
            a=s['accepted']
            try:
                i=cloud.c.get_instance(a['id']).data
                if i.lifecycle_state=='RUNNING':
                    # No new launch even if public IP lookup temporarily fails.
                    ip=cloud.public_ip(i.id)
                    s['success']={**a,'ip':ip,'notified':False}
                    s.pop('accepted',None); s['next_at']=0; save(path,s); continue
                if i.lifecycle_state in ('TERMINATING','TERMINATED'):
                    s.pop('accepted',None); save(path,s); need_check=True
                else:
                    LOG.info('Instance %s: %s; waiting',i.id,i.lifecycle_state)
                    wait(60); continue
            except Exception as e:
                _,msg=describe(e); report('Accepted instance check: '+msg); wait(90); continue
        p=s.get('pending')
        if need_check or p or time.monotonic()-checked>=1800:
            try:
                result,inst=cloud.inspect(p)
                if result=='found':
                    record(s,path,inst,p); continue
                if result!='clear':
                    LOG.info('Boot volume/instance busy; rechecking without launching.')
                    wait(120); continue
                need_check=False; checked=time.monotonic()
                if not s.get('backup_checked'):
                    count=cloud.backup_count()
                    report(f'Backup check: {count} existing usable/in-progress backups. No backup will be deleted or created automatically.')
                    s['backup_checked']=True; save(path,s)
                if p and time.time()-p['created']>=23*3600:
                    LOG.info('Old token reconciled after successful checks; starting a fresh request.')
                    s.pop('pending',None); save(path,s); p=None
            except Exception as e:
                status,msg=describe(e); kind=classify(status,msg)
                delay=retry(s,'rate' if kind=='rate' else 'preflight',random.randint(0,5))
                if kind=='rate':
                    delay=throttle_delay(e,delay)
                    s['oci_cooldown_until']=time.time()+delay
                    s['next_at']=s['oci_cooldown_until']
                    staged_stop(path,s,'preflight API throttled',msg)
                report(f'Preflight: {msg} | retry in {delay}s')
                s['next_at']=time.time()+delay; save(path,s); need_check=True; continue
        # Report and launch serially, under the same durable worker lease.
        if os.getenv('CAPACITY_REPORT_ENABLED','1')=='1' and not staged_enabled(s) and not p and time.time()>=s.get('capacity_next_at',0):
            s['capacity_next_at']=time.time()+capacity_interval()
            save(path,s)
            try:
                rows,elapsed=cloud.capacity()
                summary=' | '.join(f'{x["ocpus"]} OCPU/{x["ram"]} GB: {x["status"]} (count={x["count"]})' for x in rows) or 'no shape results'
                s['capacity_checks']=s.get('capacity_checks',0)+1
                msg=f'Capacity #{s["capacity_checks"]} | {summary} | {elapsed}s'
                changed=rows!=s.get('capacity_rows')
                s['capacity_rows']=rows
                s['capacity_error']=None
                s['capacity_next_at']=time.time()+capacity_interval()
                if changed or time.time()-s.get('capacity_notified_at',0)>=900:
                    if report(msg): s['capacity_notified_at']=time.time()
                else: LOG.info('%s',msg)
                save(path,s)
            except Exception as e:
                status,msg=describe(e)
                kind=classify(status,msg)
                s['capacity_error']=str(status) if status else type(e).__name__
                s['capacity_next_at']=time.time()+300
                if kind=='rate':
                    delay=throttle_delay(e,max(120,s.get('capacity_backoff',60)*2))
                    s['capacity_backoff']=delay
                    s['oci_cooldown_until']=time.time()+delay
                    s['capacity_next_at']=s['oci_cooldown_until']
                    s['next_at']=max(s.get('next_at',0),s['capacity_next_at'])
                    save(path,s)
                    report(f'Capacity API rate limited | {msg} | shared OCI cooldown {delay:.0f}s')
                    continue
                report(f'Capacity API unavailable | {msg} | next report in 300s; existing launch cadence retained')
                save(path,s)
        s['attempts']+=1; n=s['attempts']
        if not p:
            c,r=spec(n)
            p={'token':str(uuid.uuid4()),'ocpu':c,'ram':r,'created':time.time(),'uncertain':False}
        s['pending']=p; save(path,s)
        label=f'Try #{n} ({p["ocpu"]} OCPU / {p["ram"]} GB, base {s["delay"]}s)'
        LOG.info('%s',label)
        try:
            i=cloud.launch(p)
            if not i.id: raise RuntimeError('Launch returned no instance ID')
            record(s,path,i,p); report(label+' | launch accepted; waiting for RUNNING')
            continue
        except Exception as e:
            status,msg=describe(e); kind=classify(status,msg)
            if kind=='uncertain':
                p['uncertain']=True; need_check=True
            elif not p.get('uncertain'):
                s.pop('pending',None)
            if kind in ('auth','attached'): need_check=True
            delay=retry(s,kind,random.randint(0,5))
            if kind=='rate':
                delay=throttle_delay(e,delay)
                s['oci_cooldown_until']=time.time()+delay
                s['next_at']=s['oci_cooldown_until']
                s['capacity_next_at']=max(s.get('capacity_next_at',0),s['oci_cooldown_until'])
                staged_stop(path,s,'launch API throttled',msg)
            ping=kind=='quota' and not s.get('quota_alerted')
            if ping: s['quota_alerted']=True
            report(('@everyone ' if ping else '')+f'{label} | {msg} | retry in {delay}s',ping)
            s['next_at']=time.time()+delay; save(path,s)
    return 0

# Live monitoring: one sequential read at a time, separate launch cooldown.
# A short diagnostic does not establish a sustained production quota.
def live_base():
    return max(0.5,float(os.getenv('CAPACITY_LIVE_DELAY','0.5')))

def available_spec(rows):
    allowed={(1,6),(2,12)}
    choices=[(int(x['ocpus']),int(x['ram'])) for x in rows
             if x.get('status')=='AVAILABLE' and (x.get('ocpus'),x.get('ram')) in allowed
             and x.get('count')!=0]
    return max(choices,default=None)

def background_checkpoint(path,s):
    if hasattr(path,'checkpoint'): path.checkpoint(s)
    else: save(path,s)

class NoticeQueue:
    def __init__(self):
        self.q=queue.Queue(maxsize=8)
        self.closed=threading.Event()
        threading.Thread(target=self.work,daemon=True).start()
    def close(self):
        self.closed.set()
    def work(self):
        while not STOP and not self.closed.is_set():
            try: msg=self.q.get(timeout=1)
            except queue.Empty: continue
            try: report(msg)
            except Exception: LOG.warning('Notification failed')
            finally: self.q.task_done()
    def send(self,msg):
        LOG.info('%s',msg)
        try: self.q.put_nowait(msg)
        except queue.Full: LOG.warning('Notification queue full; see logs')

def live_throttle(s,e):
    s['capacity_delay']=max(live_base(),float(s.get('capacity_delay',live_base())))+0.5
    s['rate_streak']=min(8,int(s.get('rate_streak',0))+1)
    pause=throttle_delay(e,min(1800,120*2**(s['rate_streak']-1))+random.randint(0,5))
    s['oci_cooldown_until']=max(s.get('oci_cooldown_until',0),time.time()+pause)
    s['next_at']=max(s.get('next_at',0),s['oci_cooldown_until'])
    s['capacity_next_at']=s['oci_cooldown_until']
    return pause

def run_live(cloud,path,s):
    notices=NoticeQueue()
    try:
        return _run_live(cloud,path,s,notices)
    finally:
        notices.close()

def _run_live(cloud,path,s,notices):
    # Migrate existing state, preserving retry token, counters, accepted instance and cooldown.
    for k in ('capacity_diagnostic_result','capacity_diagnostic_done','capacity_staged_v1',
              'capacity_notified_at','capacity_backoff'):
        s.pop(k,None)
    # Apply the new default once, even if the previous release persisted 10s.
    # Keep an active shared cooldown intact; future adaptive increases survive restarts.
    if s.get('capacity_delay_revision')!=2:
        s['capacity_delay']=live_base()
        s['capacity_delay_revision']=2
    else:
        s['capacity_delay']=max(live_base(),float(s.get('capacity_delay',live_base())))
    s['delay']=max(90,s.get('delay',90))
    s['capacity_checks']=int(s.get('capacity_checks',0))
    s['capacity_attempts']=max(s['capacity_checks'],int(s.get('capacity_attempts',0)))
    s['capacity_next_at']=max(s.get('oci_cooldown_until',0),s.get('capacity_next_at',0) if s.get('capacity_error') else 0)
    save(path,s)
    heartbeat=max(300,int(os.getenv('HEARTBEAT_INTERVAL','600')))
    notices.send(f'Ophelia v10 | launches={s["attempts"]} | capacity checks={s["capacity_checks"]} | poll gap={s["capacity_delay"]}s')
    checkpoint_at=time.monotonic()+60
    heartbeat_at=time.monotonic()+heartbeat
    checked=0
    need_check=True
    was_available=False
    while not STOP:
        if hasattr(path,'check'): path.check()
        now=time.time()
        if time.monotonic()>=checkpoint_at:
            background_checkpoint(path,s)
            checkpoint_at=time.monotonic()+60
        if time.monotonic()>=heartbeat_at:
            notices.send(f'Online | capacity checks={s["capacity_checks"]} | launch attempts={s["attempts"]} | poll gap={s["capacity_delay"]}s')
            heartbeat_at=time.monotonic()+heartbeat
        if s.get('success'):
            x=s['success']
            if not x.get('notified'):
                if report(f'@everyone A1 RUNNING | {x["spec"]} | instance: {x["id"]} | IP: {x["ip"] or "pending; see OCI Console"}',True):
                    x['notified']=True
                    save(path,s)
                else:
                    wait(120)
                    continue
            return 0
        if now<s.get('oci_cooldown_until',0):
            wait(min(10,s['oci_cooldown_until']-now))
            continue
        if s.get('accepted'):
            a=s['accepted']
            try:
                i=cloud.c.get_instance(a['id']).data
                if i.lifecycle_state=='RUNNING':
                    try: ip=cloud.public_ip(i.id)
                    except Exception: ip=''
                    s['success']={**a,'ip':ip,'notified':False}
                    s.pop('accepted',None)
                    save(path,s)
                    continue
                if i.lifecycle_state in ('TERMINATING','TERMINATED'):
                    s.pop('accepted',None)
                    save(path,s)
                    need_check=True
                else:
                    wait(30)
                    continue
            except Exception as ex:
                status,msg=describe(ex)
                if classify(status,msg)=='rate':
                    pause=live_throttle(s,ex)
                    save(path,s)
                    notices.send(f'OCI rate limited during instance status | cooldown {pause:.0f}s')
                else:
                    LOG.warning('Instance status: %s',msg)
                    wait(60)
                continue
        p=s.get('pending')
        # A pending token always gets reconciled; it cannot be replaced by a fresh token blindly.
        if p and now<s.get('next_at',0):
            wait(min(10,s['next_at']-now))
            continue
        if need_check or (p and time.monotonic()-checked>=60) or time.monotonic()-checked>=1800:
            try:
                result,inst=cloud.inspect(p)
                if result=='found':
                    record(s,path,inst,p)
                    continue
                if result!='clear':
                    LOG.info('Boot volume/instance busy; no launch')
                    wait(60)
                    continue
                if not s.get('backup_checked'):
                    LOG.info('Backup check: %s existing usable/in-progress backups',cloud.backup_count())
                    s['backup_checked']=True
                    save(path,s)
                if p and time.time()-p['created']>=23*3600:
                    s.pop('pending',None)
                    save(path,s)
                    p=None
                need_check=False
                checked=time.monotonic()
            except Exception as ex:
                status,msg=describe(ex)
                if classify(status,msg)=='rate':
                    pause=live_throttle(s,ex)
                    save(path,s)
                    notices.send(f'OCI preflight rate limited | cooldown {pause:.0f}s')
                else:
                    LOG.warning('Preflight: %s',msg)
                    wait(60)
                continue
        now=time.time()
        if now<s.get('capacity_next_at',0):
            wait(min(5,s['capacity_next_at']-now))
            continue
        try:
            s['capacity_attempts']+=1
            rows,elapsed=cloud.capacity()
            s['capacity_checks']+=1
            s['capacity_rows']=rows
            s['capacity_error']=None
            s['rate_streak']=0
            s['capacity_next_at']=time.time()+s['capacity_delay']
        except Exception as ex:
            status,msg=describe(ex)
            s['capacity_error']=str(status) if status else type(ex).__name__
            if classify(status,msg)=='rate':
                pause=live_throttle(s,ex)
                save(path,s)
                notices.send(f'Capacity HTTP 429 | cooldown {pause:.0f}s | new poll gap {s["capacity_delay"]}s')
            else:
                s['capacity_next_at']=time.time()+120
                LOG.warning('Capacity error: %s',msg)
                background_checkpoint(path,s)
            continue
        chosen=available_spec(rows)
        if chosen and not was_available:
            notices.send(f'A1 capacity detected | {chosen[0]} OCPU / {chosen[1]} GB | launch cooldown remaining {max(0,s.get("next_at",0)-time.time()):.1f}s')
        was_available=bool(chosen)
        if not chosen or time.time()<s.get('next_at',0):
            continue
        if p and (p['ocpu'],p['ram'])!=chosen:
            # Reuse an unresolved token only for its original shape.
            if not any(x.get('status')=='AVAILABLE' and (x.get('ocpus'),x.get('ram'))==(p['ocpu'],p['ram']) and x.get('count')!=0 for x in rows):
                continue
            chosen=(p['ocpu'],p['ram'])
        if not p:
            p={'token':str(uuid.uuid4()),'ocpu':chosen[0],'ram':chosen[1],'created':time.time(),'uncertain':False}
        s['attempts']+=1
        s['pending']=p
        # Mandatory durable write before the mutating API call. No per-poll DB writes.
        s['next_at']=time.time()+90
        save(path,s)
        if STOP: break
        label=f'Try #{s["attempts"]} ({p["ocpu"]} OCPU / {p["ram"]} GB)'
        try:
            i=cloud.launch(p)
            if not i.id: raise RuntimeError('Launch returned no instance ID')
            record(s,path,i,p)
            notices.send(label+' | launch accepted; waiting for RUNNING')
        except Exception as ex:
            status,msg=describe(ex)
            kind=classify(status,msg)
            if kind=='uncertain':
                p['uncertain']=True
                need_check=True
            elif not p.get('uncertain'):
                s.pop('pending',None)
            if kind in ('auth','attached'): need_check=True
            if kind=='rate':
                pause=live_throttle(s,ex)
                notices.send(f'Launch rate limited | cooldown {pause:.0f}s | poll gap {s["capacity_delay"]}s')
            else:
                pause=max(90,retry(s,kind,random.randint(0,5)))
            s['next_at']=max(s.get('next_at',0),time.time()+pause)
            save(path,s)
            LOG.info('%s | %s | launch cooldown %.0fs',label,msg,pause)
    save(path,s)
    return 0

def run(cloud,path,s):
    if os.getenv('CAPACITY_MODE','live')=='legacy':
        return run_legacy(cloud,path,s)
    return run_live(cloud,path,s)

def main():
    os.umask(0o077)
    for sig in (signal.SIGTERM,signal.SIGINT): signal.signal(sig,stop)
    mount=os.getenv('RAILWAY_VOLUME_MOUNT_PATH')
    if not mount and os.getenv('RAILWAY_SERVICE_ID'):
        LOG.error('Attach a Railway persistent Volume at /data before starting (protects retry tokens across redeployments).')
        return 2
    root=Path(mount or os.getenv('STATE_DIR','state')); root.mkdir(parents=True,exist_ok=True)
    path=root/'state.json'
    with (root/'worker.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.error('Another worker is active; not launching.'); return 1
        s=json.loads(path.read_text()) if path.exists() else {'attempts':max(0,int(os.getenv('INITIAL_ATTEMPTS','0'))),'delay':max(65,min(90,int(os.getenv('INITIAL_DELAY','90')))),'next_at':0}
        save(path,s)
        try:
            d,cfg=load_settings()
            return run(Cloud(d,cfg),path,s)
        except Exception as e:
            LOG.error('Worker initialization failed: %s',type(e).__name__)
            # Do not print secrets or SDK config.
            if isinstance(e,ValueError): LOG.error('Check OCI private key/config and state variables.')
            return 1

if __name__=='__main__':
    raise SystemExit(main())
