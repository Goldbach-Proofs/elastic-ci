"""Replay the sampled original source in the canonical sandbox or on an independent peer worker."""

import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path

import kproof_certificate as certificates
from elastic_pool import (
    APP,
    CONFIG,
    OUTPUT_LIMIT,
    STATE,
    ElasticPoolUnavailable,
    cache_plan,
    capture,
    is_dispatch_only,
    lease,
    policy,
    read_state,
)
from kproof_certificate import PREPARED_FILES, encoded, expected
from verdict_manifest import module_path
from verify_proof import ProofRejected, verify

ROOT = Path('/opt/goldbach-ci')
ITEM = re.compile(r'[1-9][0-9]{0,17}-[a-f0-9]{64}\.json')
SNAPSHOT = re.compile(r'[a-f0-9]{40}-stage-[A-Za-z0-9_]{1,48}')
LOGGER = logging.getLogger(__name__)


def fingerprint(manifest):
    value = {name:sorted(items,key=lambda item:item['module']) if name in ('rests_on','defs') else items
             for name,items in manifest.items()}
    return hashlib.sha256(encoded(value)).hexdigest()


def audit_on_peer_worker(registered, work, base, context):
    """Verify a sampled proof on an independent ready worker (never the original producer)."""
    current = policy()
    if current is None:
        raise ElasticPoolUnavailable('Elastic pool policy unavailable for peer audit')
    producer = registered.get('worker')
    exclude = {producer} if producer else set()
    toolchain = ROOT / 'toolchains/lean-4.36.0'
    ownership = ROOT / 'controller/build-ownership.sh'
    with lease(base, current['workers'], exclude=exclude) as selection:
        if selection is None:
            raise ElasticPoolUnavailable('No independent peer worker available for sampled audit')
        peer, budget = selection
        schema = 2 if (current.get('native_cache_plan') or is_dispatch_only(current)) else None
        cpus = current.get('worker_cpus', 8) if schema == 2 else None
        try:
            plan = cache_plan(work, base, toolchain, schema=schema, cpus=cpus)
        except Exception:
            plan = {'schema': 2, 'cpus': cpus or 8, 'lean_sha256': '', 'objects': []}
        args = [str(work), str(base), str(toolchain), str(ownership), str(registered['job'])]
        packed = capture(['/usr/bin/python3', '-B', str(APP / 'pack.py'), *args], encoded(plan), 16, 4 * 1024**2)
        command = ['/usr/bin/ssh', '-T', '-F', os.environ['GOLDBACH_NODES_SSH_CONFIG'], peer, 'verify']
        result = json.loads(capture(command, packed, budget, OUTPUT_LIMIT))
        attempt = json.loads(packed)['attempt']
        digest = hashlib.sha256(packed).hexdigest()
        if (result.get('job') != str(registered['job']) or result.get('attempt') != attempt
                or result.get('request_sha256') != digest):
            raise ElasticPoolUnavailable('Peer audit worker response mismatch')
        if result.get('status') == 'rejected':
            return False
        if result.get('status') != 'accepted' or result.get('worker') != peer:
            raise ElasticPoolUnavailable(f'Peer audit worker returned {result.get("status")}')
        revision = (base / 'PROOF_MERGE_REVISION').read_text().strip()
        catalogue = (base / 'CATALOGUE_REVISION').read_text().strip()
        peer_ctx = expected(registered['job'], attempt, digest, work, base, revision, catalogue)
        with tempfile.TemporaryDirectory(prefix='audit-cert.', dir=STATE) as folder:
            leaf = Path(folder) / 'proof.kproof'
            contents = base64.b64decode(result['certificate'], validate=True)
            if not 0 < len(contents) <= certificates.MAX_CERTIFICATE_BYTES:
                raise ElasticPoolUnavailable('Peer audit certificate invalid')
            leaf.write_bytes(contents)
            leaf.chmod(0o644)
            salt = Path(os.environ['GOLDBACH_AUDIT_SALT_FILE']).read_bytes()
            replay_payload = encoded({
                'work': str(work), 'temp': folder, 'base': str(base),
                'toolchain': str(toolchain), 'ownership': str(ownership),
            })
            def check():
                output = capture(['/usr/bin/python3', '-B', str(APP / 'kernel.py')], replay_payload, 57, 512 * 1024)
                return json.loads(output)
            decision = certificates.evaluate(peer_ctx, peer, result['signature'], leaf,
                                             CONFIG / 'policy.json', check, audit_salt=salt)
            if decision['status'] != 'verified':
                return False
            return fingerprint(decision['manifest']) == fingerprint(registered['manifest'])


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
        if is_dispatch_only():
            return audit_on_peer_worker(registered, work, base, context)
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
        try:
            matched = audit(todo)
        except ElasticPoolUnavailable as exc:
            LOGGER.info('Deferring sampled audit %s: %s', todo.name, exc)
            return
        if not matched:
            (STATE/'audit-mismatch').touch(exist_ok=True)
            todo.rename(todo.with_suffix('.quarantined'))
        else:
            todo.unlink()
        print(json.dumps({'elastic_audit':todo.name.split('-')[0],'match':matched}),flush=True)


if __name__ == '__main__':
    main()
