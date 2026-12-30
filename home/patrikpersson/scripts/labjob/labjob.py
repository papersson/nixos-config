#!/usr/bin/env python3
"""labjob capacity | route | submit [--primary] -- COMMAND ... | status|log|patch JOB_ID"""
import hashlib, logging, json, os, re, shutil, socket, subprocess as sp, sys, tempfile, time, uuid
from pathlib import Path

os.umask(0o077)
HOME = Path.home()
BASE = HOME / ".local/share/labjob"
JOBS = HOME / ".local/state/labjob"
NODE = socket.gethostname().split('.')[0]
T14 = ['ssh','-T','-oBatchMode=yes','-oConnectTimeout=5','-oServerAliveInterval=10',
       '-oServerAliveCountMax=2','-oStrictHostKeyChecking=yes','-oIdentitiesOnly=yes',
       '-i',str(HOME/'.ssh/id_ed25519'),'-oUserKnownHostsFile='+str(BASE/'hosts'),'t14']
LIMIT = 256 * 1024**2

def write(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value)+'\n')
    tmp.replace(path)

def read(path):
    return json.loads(path.read_text())

def probe():
    primary = NODE == 'z840'
    def psi(path):
        return float(Path(path).read_text().split()[1].split('=')[1])
    cpu = psi('/proc/pressure/cpu')
    if primary:
        group = Path('/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/app-t3code.slice/app-t3code-agents.slice/cpu.pressure')
        if group.exists():
            cpu = max(cpu, psi(group))
    mem = int(Path('/proc/meminfo').read_text().split('MemAvailable:')[1].split()[0])//1048576
    ac = primary or Path('/sys/class/power_supply/AC/online').read_text().strip() == '1'
    return dict(cpu_wait_pct=cpu, memory_wait_pct=psi('/proc/pressure/memory'),
                free_gib=mem, ac=ac, disk_gib=shutil.disk_usage(HOME).free//2**30)

def available(p, node, count):
    return bool(p and p['ac'] and p['cpu_wait_pct'] < 15 and p['memory_wait_pct'] < 1
                and p['free_gib'] >= (16 if node=='z840' else 8)
                and p['disk_gib'] >= 10 and count < (4 if node=='z840' else 1))

def choose(stats, counts, primary):
    # Reserve the laptop's single slot for portable work. A burst can still
    # fill the server's four slots. An explicit host constraint always wins.
    for n in (['z840'] if primary else ['t14','z840']):
        if available(stats[n], n, counts[n]):
            return n

def send_data(cmd, meta, source=None):
    with sp.Popen(cmd, stdin=sp.PIPE, stdout=sp.PIPE) as proc:
        with proc.stdin:
            proc.stdin.write(json.dumps(meta).encode()+b'\n')
            if source:
                with source.open('rb') as f:
                    shutil.copyfileobj(f,proc.stdin)
        out=proc.stdout.read()
        if proc.wait(): raise RuntimeError('remote job operation failed')
        return out

def receive(j, spec):
    j.mkdir(mode=0o700)
    path=j/'source.tar'
    with path.open('xb') as f:
        remaining=spec['size']
        if not 0 < remaining <= LIMIT: raise ValueError('invalid archive size')
        digest=hashlib.sha256()
        while remaining:
            chunk=sys.stdin.buffer.read(min(remaining,1048576))
            if not chunk: raise EOFError('incomplete archive')
            digest.update(chunk)
            f.write(chunk)
            remaining-=len(chunk)
    if digest.hexdigest()!=spec['digest']: raise ValueError('archive mismatch')
    write(j/'job.json',spec)

def start(j):
    opts=['--slice=app-t3code-agents.slice'] if NODE=='z840' else ['-p','MemoryMax=16G','-p','CPUQuota=800%']
    sp.run(['systemd-run','--user','--quiet','--collect','--unit=labjob-'+j.name,
            '--setenv=PATH='+os.environ['PATH'],'-p','UMask=0077',*opts,
            sys.executable,str(BASE/'worker.py'),str(j)],check=True)

def result(j):
    if (j/'result.json').exists(): return read(j/'result.json')
    if time.time()-j.stat().st_mtime>60:
        r=sp.run(['systemctl','--user','show','labjob-'+j.name,'-p','ActiveState','--value'],capture_output=True)
        if r.stdout.strip() in (b'inactive',b'failed') and not (j/'result.json').exists():
            return dict(exit_code=125,errors=['worker stopped or failed to start; inspect journal before resubmitting'])
    return None

def endpoint():
    req=json.loads(sys.stdin.buffer.readline(1048576))
    op=req['op']
    if op=='probe': return probe()
    if not re.fullmatch('[a-f0-9]{16}',req['id']): raise ValueError('invalid id')
    j=JOBS/req['id']
    if op=='start':
        receive(j,req['spec'])
        start(j)
        return True
    if op=='result': return (result(j) or {}) if j.is_dir() else {'exit_code':125,'errors':['job missing on T14']}
    if op in ('log','patch'): stream(j,op); return None
    raise ValueError('unsupported request')

def stream(j,op):
    p=j/('output.log' if op=='log' else 'changes.patch')
    with p.open('rb') as src: shutil.copyfileobj(src,sys.stdout.buffer)

def stats():
    try: other=json.loads(send_data(T14,dict(op='probe')))
    except (OSError,ValueError,RuntimeError) as e:
        print('T14 unavailable:',e,file=sys.stderr)
        other=None
    return {'z840':probe(),'t14':other}

def tick():
    import fcntl
    with (JOBS/'lock').open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        dispatch()

def dispatch():
    counts={'z840':0,'t14':0}
    queue=[]
    for p in JOBS.glob('*/state.json'):
        state=read(p)
        if state['phase']=='queued': queue.append(p); continue
        if state['phase']!='running': continue
        j=p.parent
        node=state['node']
        try:
            done=result(j) if node=='z840' else json.loads(send_data(T14,dict(op='result',id=j.name)))
        except (OSError,ValueError,RuntimeError) as e:
            print(e,file=sys.stderr); done=None
        if not done: counts[node]+=1
        else:
            if node=='t14' and done.get('finished_at'):
                try:
                    for op, name in [('log','output.log'),('patch','changes.patch')]:
                        if op=='patch' and done.get('exit_code')==125: continue
                        temp=j/(name+'.part')
                        with temp.open('wb') as f:
                            sp.run(T14,input=json.dumps(dict(op=op,id=j.name)).encode()+b'\n',stdout=f,check=True)
                        temp.replace(j/name)
                except (OSError, sp.CalledProcessError) as exc:
                    logging.warning("Retrying artifact collection for %s on next tick: %s", j.name, exc)
                    counts[node]+=1
                    continue
            state.update(phase='finished',result=done)
            write(p,state)
    if not queue: return
    info=stats()
    for p in sorted(queue,key=lambda p:p.stat().st_mtime):
        j=p.parent
        spec=read(j/'job.json')
        node=choose(info,counts,spec['primary'])
        if not node: continue
        counts[node]+=1
        write(p,dict(phase='running',node=node,revision=spec['revision']))
        # Never blindly retry after an ambiguous disconnect.
        if node=='z840': start(j)
        else: send_data(T14,dict(op='start',id=j.name,spec=spec),j/'source.tar')

def serve():
    req=json.loads(sys.stdin.buffer.readline(1048576))
    op=req['op']
    if op in ('capacity','route'):
        info=stats()
        counts={'z840':0,'t14':0}
        for path in JOBS.glob('*/state.json'):
            item=read(path)
            if item['phase']=='running': counts[item['node']]+=1
        for node in counts:
            if info[node]: info[node]['active_jobs']=counts[node]
        print(json.dumps(info) if op=='capacity' else choose(info,counts,False) or 'queue')
        return
    if op=='submit':
        j=JOBS/uuid.uuid4().hex[:16]
        receive(j,req)
        write(j/'state.json',dict(phase='queued',revision=req['revision']))
        print(j.name,flush=True)
        sp.run(['systemctl','--user','start','--no-block','labjob-dispatch.service'],check=True)
        return
    if not re.fullmatch('[a-f0-9]{16}',req['id']): raise ValueError('invalid job id')
    j=JOBS/req['id']
    state=read(j/'state.json')
    if op=='status': print(json.dumps(state)); return
    if op not in ('log','patch') or 'node' not in state: raise ValueError('job has not started')
    if state['node']=='z840' or (j/('output.log' if op=='log' else 'changes.patch')).is_file(): stream(j,op)
    else: sp.run(T14,input=json.dumps(req).encode()+b'\n',check=True)

def client(args):
    cmd=[sys.executable,str(BASE/'labjob.py'),'serve'] if NODE=='z840' else ['ssh','-T','-oBatchMode=yes','z840','~/.local/bin/labjob serve']
    if args in (['capacity'],['route']): req=dict(op=args[0])
    elif len(args)==2 and args[0] in ('status','log','patch'): req=dict(op=args[0],id=args[1])
    elif args and args[0]=='submit':
        primary=args[1:2]==['--primary']
        argv=args[2 if primary else 1:]
        if len(argv)<2 or argv[0]!='--': raise SystemExit(__doc__)
        root=sp.check_output(['git','rev-parse','--show-toplevel'],text=True).strip()
        if sp.check_output(['git','status','--porcelain'],cwd=root): raise SystemExit('Dirty tree. Commit intended work or use a clean checkout.')
        rev=sp.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
        with tempfile.TemporaryDirectory() as d:
            src=Path(d)/'source.tar'
            sp.run(['git','archive','--format=tar','-o',str(src),rev],check=True,cwd=root)
            if src.stat().st_size>LIMIT: raise SystemExit('Source archive exceeds 256 MiB')
            req=dict(op='submit',primary=primary,revision=rev,argv=argv[1:],size=src.stat().st_size,digest=hashlib.sha256(src.read_bytes()).hexdigest())
            sys.stdout.buffer.write(send_data(cmd,req,src))
            return
    else: raise SystemExit(__doc__)
    sp.run(cmd,input=json.dumps(req).encode()+b'\n',check=True)

if __name__=='__main__':
    args=sys.argv[1:]
    if args in (['serve'],['tick'],['endpoint']): JOBS.mkdir(parents=True,exist_ok=True)
    if NODE=='t14' and args==['endpoint']:
        answer=endpoint()
        if answer is not None: print(json.dumps(answer))
    elif NODE=='z840' and args==['tick']: tick()
    elif NODE=='z840' and args==['serve']: serve()
    else: client(args)
