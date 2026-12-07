"""Forced-command worker with immutable runtime and isolated per-job source view."""
import base64
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import shutil
import re
import time
from pathlib import Path

SLOT=Path(sys.argv[1]).resolve(strict=True)
NODE=sys.argv[2]
sys.path.insert(0,str(SLOT/'controller'))
import elastic_jit as jit
import kproof_certificate as cert
import overflow_worker
from oss_transport import transfer

BASE=(SLOT/'active-base').resolve(strict=True) if (SLOT/'active-base').is_symlink() else SLOT/'base'
TC=Path((SLOT/'toolchain.path').read_text()).resolve(strict=True)
OWN=SLOT/'controller/build-ownership.sh'
CACHE=SLOT/'source-cache'
KEY=Path(os.environ["GOLDBACH_NODE_SIGNING_KEY"])


def execute(raw):
    request=json.loads(raw)
    attempt=request['attempt']
    common=dict(job=request['job'],attempt=attempt,worker=NODE,request_sha256=jit.digest(raw))
    l0=jit.l0(BASE,TC,OWN,installed=True)
    if request['l0']!=l0:
        return dict(common,status='core_changed')
    with tempfile.TemporaryDirectory(prefix='jit-proof.',dir=SLOT) as tmp:
        root=Path(tmp)
        work=root/'input';work.mkdir()
        if set(request['files'])!=set(jit.FILES):raise ValueError('invalid prepared files')
        for name,value in request['files'].items():
            blob=base64.b64decode(value,validate=True)
            if len(blob)>(524288 if name=='proof.lean' else 65536):raise ValueError('input too large')
            (work/name).write_bytes(blob)
        records=request['closure']['community']
        names=jit.modules(work,'outside-build-order.txt',jit.COMMUNITY,16)
        if names!=[r[0] for r in records] or any(not jit.HEX.fullmatch(r[1]) or type(r[2])!=int or r[2]<0 for r in records) or sum(r[2] for r in records)>jit.MAX_SOURCE:
            raise ValueError('invalid dependency manifest')
        stage=root/'snapshot';project=stage/'lean';project.mkdir(parents=True)
        for name in jit.LOCKS:
            os.link(BASE/'lean'/name,project/name)
        for name in jit.base_modules(work):
            path=jit.source_path(name)
            (project/path).parent.mkdir(parents=True,exist_ok=True)
            os.link((BASE/'lean'/path).resolve(strict=True),project/path)
        CACHE.mkdir(exist_ok=True,mode=0o700)
        missing=[]; direct=request.get('direct',{}); transferred=0;oss_bytes=0
        for r in records:
            name,h,size=r;rel=jit.relative(name).with_suffix('.lean')
            cached=CACHE/h
            installed=BASE/'lean'/rel
            if installed.is_file() and jit.file_hash(installed)==h:
                source=installed
            elif cached.is_file() and jit.file_hash(cached)==h:
                source=cached
            else:
                if name in direct:
                    transferred+=size
                    if transferred>jit.MAX_DIRECT:raise ValueError('direct cap exceeded')
                    cached.write_bytes(jit.validate_source(base64.b64decode(direct[name],validate=True),r))
                elif h in request.get('grants',{}):
                    try:
                        transfer('get',cached,{'key':'maintenance/goldbach-main/elastic-jit/v2/source/'+h+'.lean','size':size,'sha256':h},request['grants'][h])
                        oss_bytes+=size
                    except (OSError,ValueError,subprocess.SubprocessError):
                        missing.append(name);continue
                else:
                    missing.append(name);continue
                source=cached
            dest=project/rel;dest.parent.mkdir(parents=True,exist_ok=True)
            if not dest.exists():os.link(source,dest)
        if missing:
            return dict(common,status='need_delta',missing=missing)
        # Mount the installed read-only runtime into a per-job directory visible to systemd-run.
        kernel=request.get('grh_kernel')
        grh_names=sorted(n for n in jit.base_modules(work) if jit.GRH.fullmatch(n))
        if grh_names:
            if not kernel or kernel['record']['kind']!='kernel':return dict(common,status='cold_grh')
            from elastic_jit_artifacts import transfer as fetch, checked
            rec=kernel['record']
            if not jit.HEX.fullmatch(rec['sha256']):raise ValueError('invalid kernel identity')
            store=SLOT/'cache/kernel-v1';store.mkdir(mode=0o700,exist_ok=True)
            local=store/(rec['sha256']+'.kernel')
            try:
                if not local.exists():fetch(local,rec,kernel['grant'],'GET')
                checked(local,rec)
            except (OSError,ValueError,subprocess.SubprocessError):
                return dict(common,status='kernel_unavailable')
            replay=project/'.goldbach-replay';replay.mkdir()
            os.link(local,replay/'grh.kernel')
            (replay/'grh-modules').write_text('\n'.join(grh_names)+'\n')
        lake=project/'.lake';lake.mkdir()
        subprocess.run(['mount','--bind',str(BASE/'lean/.lake'),str(lake)],check=True)
        try:
            subprocess.run(['mount','-o','remount,bind,ro',str(lake)],check=True)
            actual=jit.closure(stage,work)
            if actual!=request['closure']:return dict(common,status='dependency_changed')
            # Native cache generation depends only on the immutable toolchain and this closure.
            stable=jit.digest(jit.encoded([l0,actual]))[:40]
            for mark in ('PROOF_MERGE_REVISION','CATALOGUE_REVISION'):(stage/mark).write_text(stable+'\n')
            inner=json.loads(overflow_worker.request_for(request['job'],work,stage,TC,OWN))
            inner['attempt']=attempt
            if request.get('cache_plan'):inner['cache_plan']=request['cache_plan']
            leaf=root/'leaf.kproof'
            sync_seconds=round(time.monotonic()-START,3)
            with sqlite3.connect(SLOT/'receipts.sqlite') as db:
                db.execute('CREATE TABLE IF NOT EXISTS intake(job TEXT,shadow INTEGER,started INTEGER,sync REAL,PRIMARY KEY(job,shadow))')
                db.execute('INSERT OR IGNORE INTO intake VALUES (?,?,?,?)',(str(request['job']),int(bool(request.get('shadow'))),int(time.time()),sync_seconds))
            from lean_dep_cache import dependency_keys, native_build_id
            profile=native_build_id(TC,len(os.sched_getaffinity(0)))
            candidates=[SLOT/'cache'/(k+'.olean') for k in dependency_keys(stage,work,profile).values()]
            missing_before=[p for p in candidates if not p.exists()]
            result=overflow_worker.handle(jit.encoded(inner),stage,TC,OWN,SLOT/'native.lock',native=True,
                                          native_cache=SLOT/'cache',certificate_path=leaf)
            if result['status']!='accepted':
                reply=dict(common,status=result['status'])
                if result['status']=='rejected' and result.get('reason'):
                    reply['reason']=str(result['reason'])[:500]
                return reply
            ctx=jit.binding(request['job'],attempt,common['request_sha256'],work,l0,actual)
            message=root/'message';message.write_bytes(cert.signed_bytes(ctx,NODE,leaf))
            signature=subprocess.check_output(['openssl','pkeyutl','-sign','-rawin','-inkey',str(KEY),'-in',str(message)],timeout=5)
            artifacts=[]
            for obj in missing_before:
                if obj.is_file() and not obj.is_symlink() and obj.stat().st_size<=64*1024**2:
                    artifacts.append(dict(name=obj.name,kind='olean',sha256=jit.file_hash(obj),size=obj.stat().st_size))
            resident=SLOT/'cache/kproof';resident.mkdir(mode=0o700,exist_ok=True)
            if leaf.stat().st_size<=32*1024**2:
                digest=jit.file_hash(leaf);obj=resident/(digest+'.kproof')
                if not obj.exists():
                    shutil.copyfile(leaf,obj);obj.chmod(0o444)
                    artifacts.append(dict(name=obj.name,kind='kproof',sha256=digest,size=obj.stat().st_size))
            return dict(common,status='accepted',artifacts=artifacts,signature=base64.b64encode(signature).decode(),
                        certificate=base64.b64encode(leaf.read_bytes()).decode(),sync_seconds=sync_seconds,direct_bytes=transferred,oss_bytes=oss_bytes)
        finally:
            subprocess.run(['umount',str(lake)],check=True)


START=time.monotonic()
if sys.argv[3]=='ready':
    recent=0
    sampled=0;recent15=0
    if (SLOT/'receipts.sqlite').is_file():
        with sqlite3.connect((SLOT/'receipts.sqlite').as_uri()+'?mode=ro',uri=True) as db:
            counts=dict(db.execute('SELECT shadow,count(*) FROM intake WHERE started>=? GROUP BY shadow',(int(time.time())-86400,)))
            recent=counts.get(0,0);sampled=counts.get(1,0)
            recent15=db.execute('SELECT count(*) FROM intake WHERE started>=? AND shadow=0',(int(time.time())-900,)).fetchone()[0]
    print(json.dumps(dict(jobs24=recent,jobs15=recent15,shadow24=sampled,worker=NODE,instance=(SLOT/'instance').read_text().strip(),cpus=len(os.sched_getaffinity(0)),
                          l0=jit.l0(BASE,TC,OWN,installed=True),revision=(BASE/'PROOF_MERGE_REVISION').read_text().strip())))
elif sys.argv[3]=='return-cache':
    from elastic_jit_artifacts import transfer as send
    r=json.loads(sys.stdin.buffer.read(16385))
    n=r['name'];kind=r['kind']
    if kind not in ('olean','kproof') or not re.fullmatch('[a-f0-9]{64}\\.'+kind,n):
        raise ValueError('invalid artifact name')
    local=(SLOT/'cache' if kind=='olean' else SLOT/'cache/kproof')/n
    if not local.is_file():print(json.dumps({'status':'evicted'}))
    else:
        send(local,r,r['grant'],'PUT');print(json.dumps({'status':'stored'}))
else:
    raw=sys.stdin.buffer.read(9*1024**2+1)
    if len(raw)>9*1024**2:raise ValueError('oversized request')
    with (SLOT/'worker.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:print(json.dumps({'status':'busy'}));sys.exit()
        print(json.dumps(execute(raw),separators=(',',':')))
