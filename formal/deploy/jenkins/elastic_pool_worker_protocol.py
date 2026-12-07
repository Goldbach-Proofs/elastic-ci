import base64
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

# This file is reached only through the CI-only forced SSH command.
SLOT=Path(sys.argv[1]).resolve(strict=True)
NODE=sys.argv[2]
ACTIVE=SLOT/'active-base'
TOOLCHAIN=Path((SLOT/'toolchain.path').read_text()).resolve(strict=True)
LOCK=Path('/opt/goldbach-overflow/runner/worker.lock')
IDENTITY=Path(os.environ["GOLDBACH_NODE_SIGNING_KEY"])
sys.path.insert(0,str(SLOT/'controller'))
import overflow_worker
import kproof_certificate


def stop(_signal, _frame):
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGHUP,stop)
    logging.basicConfig(level=logging.INFO)
    raw=sys.stdin.buffer.read(overflow_worker.MAX_MESSAGE+1)
    if not 0<len(raw)<=overflow_worker.MAX_MESSAGE:
        raise ValueError('Invalid guarded verification request length')
    request=json.loads(raw)
    target=request.get('snapshot')
    if target is not None:
        assert isinstance(target,list) and len(target)==2 and all(re.fullmatch('[a-f0-9]{40}',v or '') for v in target)
        candidate=SLOT/'pool-bases'/'-'.join(target)
        if not candidate.is_dir():
            candidate=SLOT/'base'
    else:
        candidate=ACTIVE if ACTIVE.is_symlink() else SLOT/'base'
    base=candidate.resolve(strict=True)
    assert base==SLOT/'base' or base.parent==SLOT/'pool-bases'
    baseline=request['baseline']
    if not isinstance(baseline,str) or not re.fullmatch(r'[a-f0-9]{64}',baseline):
        raise ValueError('Invalid proof base identity')
    revision=(base/'PROOF_MERGE_REVISION').read_text().strip()
    catalogue=(base/'CATALOGUE_REVISION').read_text().strip()
    if target is not None and [revision,catalogue]!=target:
        raise ValueError('Requested trusted snapshot is unavailable')
    digest=hashlib.sha256(raw).hexdigest()
    with tempfile.TemporaryDirectory(prefix='remote-proof.',dir=SLOT) as name:
        work=Path(name)
        if set(request['files'])!=set(kproof_certificate.PREPARED_FILES):
            raise ValueError('Invalid guarded proof request fields')
        for key,value in request['files'].items():
            data=base64.b64decode(value,validate=True)
            maximum=kproof_certificate.MAX_SOURCE_BYTES if key=='proof.lean' else 65536
            if len(data)>maximum:
                raise ValueError('Guarded proof input is too large')
            (work/key).write_bytes(data)
        context=kproof_certificate.expected(request['job'],request['attempt'],digest,work,base,revision,catalogue)
        leaf=work/'leaf.kproof'
        cache_dir=SLOT/'cache'
        missing_before=[]
        cpus=min(overflow_worker.ELASTIC_CPUS,len(overflow_worker.available_cpus()))
        try:
            from lean_dep_cache import dependency_keys, native_build_id
            dep_keys=dependency_keys(base,work,native_build_id(TOOLCHAIN,cpus))
            missing_before=[k+'.olean' for k in dep_keys.values() if not (cache_dir/(k+'.olean')).is_file()]
        except (OSError,ValueError):
            dep_keys={}
        result=overflow_worker.handle(raw,base,TOOLCHAIN,SLOT/'controller/build-ownership.sh',LOCK,
                                      native=True,native_cache=cache_dir,certificate_path=leaf)
        output={k:result[k] for k in ('job','attempt','request_sha256','status')}
        if result['status']=='rejected' and result.get('reason'):
            output['reason']=str(result['reason'])[:500]
        if result['status']=='accepted':
            assert leaf.is_file()
            message=work/'signed-message'
            message.write_bytes(kproof_certificate.signed_bytes(context,NODE,leaf))
            signature=subprocess.check_output(['openssl','pkeyutl','-sign','-rawin','-inkey',str(IDENTITY),
                                               '-in',str(message)],timeout=5)
            output.update(worker=NODE,signature=base64.b64encode(signature).decode(),
                          certificate=base64.b64encode(leaf.read_bytes()).decode())
            signer_identity=os.environ.get('GOLDBACH_WORKER_CACHE_SIGNER_IDENTITY')
            if signer_identity and os.environ.get('GOLDBACH_SIGNER_DESTINATION'):
                try:
                    from goldbach_cache_pool import BUCKET, ENDPOINT, stage_upload
                    from lean_dep_cache import context as cache_context, key as cache_key, native_build_id
                    from publish_proof_base import SignedOssStorage

                    signer=SignedOssStorage(os.environ['GOLDBACH_SIGNER_DESTINATION'],Path(signer_identity),
                                            Path(os.environ['GOLDBACH_SSH_KNOWN_HOSTS']),BUCKET,ENDPOINT)
                    to_stage=list(missing_before)
                    module=(work/'pr.module').read_text().strip()
                    proof_bytes=(work/'proof.lean').read_bytes()
                    ctx_digest=cache_context(base/'lean',work,native_build_id(TOOLCHAIN,cpus))
                    leaf_key=cache_key(ctx_digest,module,proof_bytes,dep_keys)
                    if (cache_dir/(leaf_key+'.olean')).is_file():
                        to_stage.append(leaf_key+'.olean')
                    to_stage.append((leaf_key+'.kproof',leaf))
                    staged=stage_upload(cache_dir,signer,NODE,to_stage)
                    if staged:
                        output['staged_artifacts']=staged
                except Exception:
                    logging.warning('Worker cache staging upload skipped',exc_info=True)
        print(json.dumps(output,separators=(',',':')),flush=True)

if __name__=='__main__':
    main()
