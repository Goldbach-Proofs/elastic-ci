"""Poll every registered verifier even when the OSS manifest service is down."""
import concurrent.futures
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import elastic_pool as pool
import elastic_jit_dispatch as dispatch


def probe(node, member, expected):
    command=['ssh','-T','-F',os.environ["GOLDBACH_NODES_SSH_CONFIG"],node,'ready']
    try:
        result=json.loads(pool.capture(command,b'',12,16384))
        if result['worker']!=node or result['instance']!=member['instance']:raise ValueError('node identity mismatch')
        result['status']='ready' if result['l0']==expected else 'l0_mismatch'
        result['single_mib_s']=member.get('single_mib_s')
        result['multi_mib_s']=member.get('multi_mib_s')
        if result['status']=='ready' and not member.get('cpu_admitted'):result['status']='cpu_hold'
        return dict(result,seen=int(time.time()))
    except (OSError,KeyError,ValueError,subprocess.SubprocessError) as exc:
        return dict(status='unreachable',reason=type(exc).__name__,seen=int(time.time()),instance=member['instance'])


def main():
    base=dispatch.CURRENT.resolve(strict=True)
    from elastic_jit_attest import attest
    try:
        attest(base)
        expected=dispatch.jit.l0(base,dispatch.TOOLCHAIN,dispatch.OWN)
    except (OSError,RuntimeError,ValueError,KeyError,subprocess.SubprocessError):
        expected=None
    registry=pool.read_state(pool.CONFIG/'nodes.json')
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        futures={n:executor.submit(probe,n,v,expected) for n,v in registry.items()}
        nodes={n:f.result() for n,f in futures.items()}
    failed=subprocess.run(['systemctl','is-failed','--quiet','goldbach-ci-proof-base-publish.service']).returncode==0
    result=dict(time=int(time.time()),revision=(base/'PROOF_MERGE_REVISION').read_text().strip(),
                l0=expected,nodes=nodes,routed=(pool.STATE/'routed').is_file(),oss='publish_failed' if failed else 'publisher_healthy')
    with sqlite3.connect('file:/var/lib/goldbach-ci-webhook/deliveries.db?mode=ro',uri=True,timeout=3) as db:
        due=db.execute("SELECT count(*) FROM ci_jobs j JOIN jenkins_dispatch_times t ON j.id=t.job_id WHERE j.kind='authoritative' AND j.trigger LIKE 'bundle:slow:%' AND t.dispatched_at>=?",(int(time.time())-900,)).fetchone()[0]
    routed=pool.STATE/'routed'
    result['idle_alarm']=bool(routed.exists() and time.time()-routed.stat().st_mtime>=900 and due
                              and all(v.get('jobs15',0)==0 for v in nodes.values()))
    logs=subprocess.run(['journalctl','--no-pager','-u','goldbach-ci-jit-ingress.service',
                                  '--since','-24 hours','-g','elastic_event','-n','2000','-o','cat'],text=True,capture_output=True,timeout=7).stdout
    for line in logs.splitlines():
        try:
            e=json.loads(line.split('elastic_event ',1)[1]);node=nodes[e['node']]
            if e['phase'] in ('oss_degraded','direct_delta','fallback'):node['alarm']=e['phase']
        except (IndexError,ValueError,KeyError):continue
    with tempfile.NamedTemporaryFile(dir=pool.STATE,delete=False,mode='w') as out:
        json.dump(result,out);out.flush();os.fsync(out.fileno())
    os.replace(out.name,pool.STATE/'ready.json')
    command=['ssh','-T','-F','/dev/null','-oBatchMode=yes','-oIdentitiesOnly=yes','-oStrictHostKeyChecking=yes',
             '-oConnectTimeout=4','-oUserKnownHostsFile=' + os.environ["GOLDBACH_SSH_KNOWN_HOSTS"],
             '-i',os.environ["GOLDBACH_STATUS_PUBLISHER_IDENTITY"],os.environ["GOLDBACH_SIGNER_DESTINATION"]]
    push=subprocess.run(command,input=json.dumps(result).encode(),capture_output=True,timeout=12)
    if push.returncode:print('Dashboard publish failed',flush=True)
    print(json.dumps({'ready':sum(x['status']=='ready' for x in nodes.values()),'oss':result['oss']}),flush=True)


if __name__=='__main__':main()
