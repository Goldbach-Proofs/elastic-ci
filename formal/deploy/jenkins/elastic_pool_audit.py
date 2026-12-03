"""Replay the sampled original source in the canonical sandbox after admission."""

import base64
import fcntl
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from elastic_pool import STATE, read_state
from kproof_certificate import PREPARED_FILES, encoded, expected
from verdict_manifest import module_path
from verify_proof import ProofRejected, verify

ROOT = Path('/opt/goldbach-ci')
ITEM = re.compile(r'[1-9][0-9]{0,17}-[a-f0-9]{64}\.json')
SNAPSHOT = re.compile(r'[a-f0-9]{40}-stage-[A-Za-z0-9_]{1,48}')


def fingerprint(manifest):
    value = {name:sorted(items,key=lambda item:item['module']) if name in ('rests_on','defs') else items
             for name,items in manifest.items()}
    return hashlib.sha256(encoded(value)).hexdigest()


def audit(path):
    registered = read_state(path, maximum=2*1024**2)
    assert SNAPSHOT.fullmatch(registered['snapshot'])
    bases = ROOT/'proof-bases'
    base = (bases/registered['snapshot']).resolve(strict=True)
    assert base.parent == bases
    context = registered['context']
    with tempfile.TemporaryDirectory(prefix='sample.',dir=STATE) as raw:
        work = Path(raw)
        assert set(registered['files']) == set(PREPARED_FILES)
        for key,value in registered['files'].items():
            (work/key).write_bytes(base64.b64decode(value,validate=True))
        if context.get('protocol') == 2:
            import elastic_jit as jit
            actual=jit.binding(registered['job'],context['attempt'],context['request_sha256'],work,
                               jit.l0(base,ROOT/'toolchains/lean-4.36.0',ROOT/'controller/build-ownership.sh'),
                               jit.closure(base,work))
        else:
            actual = expected(registered['job'],context['attempt'],context['request_sha256'],work,base,
                              (base/'PROOF_MERGE_REVISION').read_text().strip(),(base/'CATALOGUE_REVISION').read_text().strip())
        assert actual == context
        try:
            manifest = verify('lean/'+module_path(context['module']),work,base/'lean',ROOT/'toolchains/lean-4.36.0',
                              ROOT/'controller/build-ownership.sh')
        except ProofRejected:
            return False
        return fingerprint(manifest) == fingerprint(registered['manifest'])


def main():
    # The canonical replay sandbox needs to read the files prepared by this service.
    os.umask(0o022)
    jobs = STATE/'audits'
    if not jobs.exists():
        return
    with (STATE/'audit.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        todo = next((p for p in sorted(jobs.iterdir()) if ITEM.fullmatch(p.name)),None)
        if todo is None:
            return
        matched = audit(todo)
        if not matched:
            (STATE/'audit-mismatch').touch(exist_ok=True)
            todo.rename(todo.with_suffix('.quarantined'))
        else:
            todo.unlink()
        print(json.dumps({'elastic_audit':todo.name.split('-')[0],'match':matched}),flush=True)


if __name__ == '__main__':
    main()
