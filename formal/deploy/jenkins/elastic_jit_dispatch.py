"""Select a matching L0, ship bounded L1, then validate against the current guarded task."""
import base64
import json
import logging
import os
import sqlite3
import subprocess
import tempfile
import time
import uuid
import re
from contextlib import closing
from pathlib import Path

import elastic_jit as jit
import elastic_pool as pool
import kproof_certificate as cert
from prepare_proof import prepare_bundle
from verify_proof import ProofCancelled, ProofRejected, grh_reached

LOG=logging.getLogger(__name__)
CURRENT=Path(os.environ.get('GOLDBACH_TRUSTED_BASE','/opt/goldbach-ci/proof-bases/current'))
TOOLCHAIN=Path('/opt/goldbach-ci/toolchains/lean-4.36.0')
OWN=Path('/opt/goldbach-ci/controller/build-ownership.sh')


def bundle(job):
    with closing(sqlite3.connect(Path(os.environ['GOLDBACH_CI_DATABASE']).as_uri()+'?mode=ro',uri=True)) as db:
        row=db.execute("SELECT sha FROM ci_jobs WHERE id=? AND kind='authoritative' AND pr=0",(job,)).fetchone()
    if not row or not re.fullmatch('[a-f0-9]{40}',row[0]):raise ValueError('missing registered source')
    return Path(os.environ['GOLDBACH_SUBMISSIONS_DIR'])/row[0]


def accepted_against(job, origin, work, context, toolchain, ownership, latest):
    current=latest()
    if current==origin:
        return current
    with tempfile.TemporaryDirectory(prefix='goldbach-jit-current-') as path:
        prepared=Path(path)
        prepare_bundle(bundle(job),current,prepared)
        renewed=jit.binding(job,context['attempt'],context['request_sha256'],prepared,
                            jit.l0(current,toolchain,ownership),jit.closure(current,prepared))
        if renewed!=context or latest()!=current:
            raise ValueError('core, statement or dependency changed during verification')
    return current


def source_fallback(job, source, file, work, project, toolchain, ownership, options):
    current=CURRENT.resolve(strict=True)
    if current==project.parent.resolve(strict=True):
        return source(file,work,project,toolchain,ownership,**options)
    with tempfile.TemporaryDirectory(prefix='goldbach-jit-source-') as path:
        fresh=Path(path)
        target=prepare_bundle(bundle(job),current,fresh)
        return source(target,fresh,current/'lean',toolchain,ownership,**options)


def event(node,job,phase,**fields):
    data={'node':node,'job':job,'phase':phase,'time':int(time.time()),**fields}
    LOG.warning('elastic_event %s',json.dumps(data,separators=(',',':')))


def stage_sources(base, records):
    blobs={r[1]:base64.b64encode(jit.validate_source((base/'lean'/jit.relative(r[0]).with_suffix('.lean')).read_bytes(),r)).decode() for r in records}
    if not blobs:return {}
    return sign(blobs)


def sign(blobs):
    signer=['ssh','-T','-F','/dev/null','-oBatchMode=yes','-oIdentitiesOnly=yes','-oStrictHostKeyChecking=yes',
            '-oConnectTimeout=3','-oUserKnownHostsFile=' + os.environ["GOLDBACH_SSH_KNOWN_HOSTS"],
            '-i',os.environ["GOLDBACH_SOURCE_SIGNER_IDENTITY"],os.environ["GOLDBACH_SIGNER_DESTINATION"]]
    response=json.loads(pool.capture(signer,jit.encoded(blobs),12,64*1024))
    if 'error' in response:raise ValueError('OSS '+str(response['error'])[:60])
    return response['grants']


def offline_heat(base,work,toolchain):
    # Use the same exact artifact keys as the OSS planner while its signer is unavailable.
    payload=jit.encoded(dict(work=str(work),base=str(base),toolchain=str(toolchain),offline=True))
    try:
        planned=json.loads(pool.capture(['python3','-B',str(pool.APP/'cache-plan.py')],payload,12,256*1024))
        return pool.has_hot_dependencies(work,planned)
    except (OSError,ValueError,subprocess.SubprocessError):return False


def grh_kernel(base,work):
    from kernel_replay_cache import grh_receipt_keys, _valid_record
    from lean_dep_cache import PinnedInputs
    cache=Path('/var/cache/goldbach-lean-deps')
    project=base/'lean'
    names=sorted(n for n in jit.base_modules(work) if jit.GRH.fullmatch(n))
    pinned=PinnedInputs.read(project,work,cache)
    keys=grh_receipt_keys(project,pinned,names,('\n'.join(names)+'\n').encode('ascii'),cache=cache)
    for key in keys:
        if key:
            path=_valid_record(cache/'kernel-v1',key)
            if path and path.stat().st_size<=256*1024**2:
                return path,dict(kind='kernel',sha256=jit.file_hash(path),size=path.stat().st_size)
    return None


def verify(job, work, project, toolchain, ownership, *, cancelled=None, latest=None, shadow=False):
    base=project.parent.resolve(strict=True)
    latest=latest or (lambda:CURRENT.resolve(strict=True))
    node='none'
    dispatch_only=pool.is_dispatch_only()
    try:
        policy=pool.policy()
        if not policy:
            if dispatch_only:raise pool.ElasticPoolUnavailable('Elastic pool policy is disabled or quarantined')
            return None
        dispatch_only=pool.is_dispatch_only(policy)
        if (work/'task.kind').read_text().strip()!='prove' or (work/'proof.lean').stat().st_size>policy['max_source_bytes']:
            if dispatch_only:raise pool.ElasticPoolUnavailable('Proof task is outside elastic policy')
            return None
        l0=jit.l0(base,toolchain,ownership)
        imports=jit.closure(base,work)
        timeout_s,poll_s,max_queued=pool.queue_settings(policy)
        excluded=set()
        rejection_reason=None
        max_attempts=2 if dispatch_only else 1
        for attempt_index in range(max_attempts):
            request={'protocol':2,'job':str(job),'attempt':uuid.uuid4().hex,'l0':l0,'closure':imports,
                     'target':(base/'PROOF_MERGE_REVISION').read_text().strip(),'shadow':shadow,
                     'files':{n:base64.b64encode((work/n).read_bytes()).decode() for n in jit.FILES}}
            lease_ctx=(
                pool.queued_lease(base,policy['workers'],timeout_seconds=timeout_s,poll_seconds=poll_s,
                                  max_queued=max_queued,cancelled=cancelled,exclude=excluded)
                if dispatch_only else pool.lease(base,policy['workers'],exclude=excluded)
            )
            try:
                with lease_ctx as selection:
                    if not selection:return None
                    node,budget=selection
                    deadline=time.monotonic()+budget
                    if imports['community']:
                        schema=2 if (policy.get('native_cache_plan') or dispatch_only) else None
                        cpus=policy.get('worker_cpus',8) if schema==2 else None
                        try:
                            request['cache_plan']=pool.cache_plan(work,base,toolchain,schema=schema,cpus=cpus)
                            if not shadow and not dispatch_only and not pool.has_hot_dependencies(work,request['cache_plan']):
                                return None
                        except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
                            event(node,job,'oss_degraded',reason=type(exc).__name__)
                            if not shadow and not dispatch_only and not offline_heat(base,work,toolchain):return None
                    if grh_reached(work):
                        cached=grh_kernel(base,work)
                        if not cached:
                            if dispatch_only:raise pool.ElasticPoolUnavailable('GRH kernel snapshot unavailable')
                            return None
                        path,record=cached
                        try:
                            from elastic_jit_artifacts import transfer
                            grants=sign(dict(action='artifact',**record))
                            if 'put' in grants:transfer(path,record,grants['put'],'PUT')
                            request['grh_kernel']=dict(record=record,grant=grants['get'])
                        except (OSError,ValueError,subprocess.SubprocessError):
                            event(node,job,'oss_degraded',reason='GRH kernel unavailable')
                            if dispatch_only:raise pool.ElasticPoolUnavailable('GRH kernel transfer unavailable')
                            return None
                    try:
                        request['grants']=stage_sources(base,imports['community'])
                    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
                        event(node,job,'oss_degraded',reason=str(exc)[:90])
                    command=['ssh','-T','-F',os.environ["GOLDBACH_NODES_SSH_CONFIG"],node,'verify']
                    result=None
                    digest=None
                    for retry in range(2):
                        if cancelled is not None and cancelled.is_set():
                            if dispatch_only:raise ProofCancelled('Proof verification cancelled')
                            return None
                        packed=jit.encoded(request)
                        result=json.loads(pool.capture(command,packed,max(1,deadline-time.monotonic()),pool.OUTPUT_LIMIT))
                        digest=jit.digest(packed)
                        if result.get('status')=='busy':
                            result=None
                            break
                        if any(result.get(k)!=v for k,v in [('job',str(job)),('attempt',request['attempt']),('worker',node),('request_sha256',digest)]):
                            raise ValueError('worker response identity mismatch')
                        if result['status']=='need_delta' and retry==0:
                            request['direct']=jit.direct_sources(base,imports['community'],result['missing'])
                            event(node,job,'direct_delta',modules=len(request['direct']))
                            continue
                        break
                    if result is None:
                        if dispatch_only:
                            excluded.add(node)
                            continue
                        return None
                    if result['status']=='rejected':
                        reason=result.get('reason') or 'Elastic worker rejected the proof'
                        if not dispatch_only:
                            raise ValueError('worker rejected')
                        if (attempt_index==0 and policy.get('confirm_rejections',True)
                                and len(policy['workers'])>1):
                            rejection_reason=reason
                            excluded.add(node)
                            event(node,job,'confirm_rejection')
                            continue
                        raise ProofRejected(reason)
                    if result['status']!='accepted':
                        if dispatch_only:
                            excluded.add(node)
                            continue
                        raise ValueError('worker '+str(result['status'])[:40])
                    context=jit.binding(job,request['attempt'],digest,work,l0,imports)
                    with tempfile.TemporaryDirectory(prefix='cert.',dir=pool.STATE) as tmp:
                        leaf=Path(tmp)/'proof.kproof'; contents=base64.b64decode(result['certificate'],validate=True)
                        if not 0<len(contents)<=cert.MAX_CERTIFICATE_BYTES:raise ValueError('invalid certificate size')
                        leaf.write_bytes(contents);leaf.chmod(0o644)
                        replay=jit.encoded(dict(protocol=2,work=str(work),temp=tmp,base=str(base),toolchain=str(toolchain),ownership=str(ownership)))
                        def check():
                            return json.loads(pool.capture(['/usr/bin/python3','-B',str(pool.APP/'kernel.py')],replay,57,512*1024))
                        start=time.monotonic()
                        checked=accepted_against(job,base,work,context,toolchain,ownership,latest)
                        decision=cert.evaluate(context,node,result['signature'],leaf,pool.CONFIG/'policy.json',check,
                                               audit_salt=Path(os.environ["GOLDBACH_AUDIT_SALT_FILE"]).read_bytes())
                        if decision['status']!='verified':raise ValueError(decision['reason'])
                        expected_sources={n:h[0] for n,h in imports['base'].items()}
                        expected_sources.update({n:h for n,h,_ in imports['community']})
                        expected_sources[context['module']]=context['prepared_sha256']['proof.lean']
                        for entry in decision['manifest']['rests_on']+decision['manifest']['defs']:
                            if expected_sources.get(entry['module'])!=entry['sha256']:
                                raise ValueError('kernel dependency outside bound closure')
                        if latest()!=checked:
                            accepted_against(job,base,work,context,toolchain,ownership,latest)
                        if time.monotonic()-start>=60:raise ValueError('release window expired')
                        if cancelled is not None and cancelled.is_set():
                            if dispatch_only:raise ProofCancelled('Proof verification cancelled')
                            return None
                        pool.store_trusted_kproof(leaf, work, toolchain)
                        if decision['audit']:pool.queue_audit(job,context,work,base,decision['manifest'],worker=node)
                        artifacts=result.get('artifacts',[])
                        if artifacts:
                            from elastic_jit_returns import enqueue
                            try:enqueue(node,job,request['attempt'],artifacts)
                            except (OSError,ValueError):event(node,job,'cache_return_failed')
                        event(node,job,'verified',shadow=shadow,replay=decision['seconds'],sync=result['sync_seconds'],
                              direct_bytes=result['direct_bytes'],oss_bytes=result.get('oss_bytes',0),
                              release_seconds=round(time.monotonic()-start,3))
                        return decision['manifest']
            except pool.ElasticPoolUnavailable:
                if rejection_reason is not None:
                    raise ProofRejected(rejection_reason)
                raise
        if rejection_reason is not None:
            raise ProofRejected(rejection_reason)
        if dispatch_only:
            raise pool.ElasticPoolUnavailable(f'Elastic JIT job {job} could not be verified by any worker')
        return None
    except (ProofRejected,ProofCancelled,pool.ElasticPoolUnavailable):
        raise
    except (OSError,ValueError,KeyError,TypeError,RuntimeError,sqlite3.Error,subprocess.SubprocessError) as exc:
        if dispatch_only:
            event(node,job,'dispatch_only_error',reason=str(exc)[:100] if isinstance(exc,ValueError) else type(exc).__name__)
            raise pool.ElasticPoolUnavailable(f'Elastic JIT dispatch failed: {type(exc).__name__}') from exc
        event(node,job,'fallback',reason=str(exc)[:100] if isinstance(exc,ValueError) else type(exc).__name__)
        return None
