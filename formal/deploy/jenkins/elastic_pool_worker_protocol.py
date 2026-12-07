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
        result=overflow_worker.handle(raw,base,TOOLCHAIN,SLOT/'controller/build-ownership.sh',LOCK,
                                      native=True,native_cache=SLOT/'cache',certificate_path=leaf)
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
        print(json.dumps(output,separators=(',',':')),flush=True)

if __name__=='__main__':
    main()
