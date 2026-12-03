"""Lease one ready elastic verifier and replay its signed result on the CI host."""

import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import selectors
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import kproof_certificate as certificates

CONFIG = Path(os.environ.get('ELASTIC_CONFIG','/etc/goldbach-ci/elastic-pool'))
STATE = Path(os.environ.get('ELASTIC_STATE','/var/lib/goldbach-ci-elastic-pool'))
APP = Path(os.environ.get('ELASTIC_APP','/opt/goldbach-ci/elastic-pool'))
LOGGER = logging.getLogger(__name__)
NODE = re.compile(r'worker-[1-6]')
OUTPUT_LIMIT = 90 * 1024 * 1024


def read_state(path, maximum=16_384):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or info.st_size > maximum:
        raise ValueError('Unexpected elastic pool state file')
    return json.loads(path.read_bytes())


def policy():
    if (STATE / 'audit-mismatch').exists():
        return None
    current = read_state(CONFIG / 'policy.json')
    if (current.get('enabled') is not True or not isinstance(current.get('workers'), dict)
            or type(current.get('audit_percent')) is not int or not 0 <= current['audit_percent'] <= 100):
        return None
    return current


def ready_workers(base):
    revision = (base / 'PROOF_MERGE_REVISION').read_text().strip()
    catalogue = (base / 'CATALOGUE_REVISION').read_text().strip()
    use_jit = os.environ.get('ELASTIC_PROTOCOL') == '2'
    if use_jit:
        from elastic_jit_dispatch import jit, TOOLCHAIN, OWN
        current_l0=jit.l0(base,TOOLCHAIN,OWN)
    ready = read_state(STATE / 'ready.json')
    registry = read_state(CONFIG / 'nodes.json')
    now = time.time()
    for node, data in ready['nodes'].items():
        if (NODE.fullmatch(node or '') and node in registry and data.get('status') == 'ready'
                and (data.get('l0') == current_l0 if use_jit else
                     data.get('revision') == revision and data.get('catalogue') == catalogue)
                and (not use_jit or registry[node].get('cpu_admitted') is True)
                and data.get('instance') == registry[node]['instance'] and 0 <= now - data['seen'] <= 150
                and (not registry[node]['expires'] or registry[node]['expires'] > now + 300)):
            expires = registry[node]['expires']
            yield node, min(7180, int(expires-now)-90) if expires else 7180


@contextmanager
def lease(base, allowed):
    leases = STATE / 'leases'
    leases.mkdir(mode=0o700, exist_ok=True)
    candidates = list(ready_workers(base))
    def last_use(item):
        path = leases / item[0]
        return path.stat().st_mtime if path.exists() else 0
    for node, budget in sorted(candidates, key=last_use):
        if node not in allowed:
            continue
        with (leases / node).open('a') as worker:
            try:
                fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            os.utime(worker.fileno(), None)
            yield node, budget
            return
    yield None


def capture(command, data, timeout, limit):
    """Bound untrusted remote output and runtime without accumulating stderr."""
    end = time.monotonic() + timeout
    with tempfile.TemporaryFile() as request:
        request.write(data)
        request.seek(0)
        with subprocess.Popen(command, stdin=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            replies = bytearray()
            try:
                with selectors.DefaultSelector() as watcher:
                    watcher.register(child.stdout, selectors.EVENT_READ)
                    while True:
                        if not watcher.select(max(0, end - time.monotonic())):
                            raise TimeoutError('Elastic worker exceeded its window')
                        chunk = os.read(child.stdout.fileno(), min(65536, limit + 1 - len(replies)))
                        if not chunk:
                            break
                        replies.extend(chunk)
                        if len(replies) > limit:
                            raise ValueError('Elastic response exceeds its limit')
                if child.wait(timeout=max(.1, end - time.monotonic())) != 0:
                    raise OSError('Elastic command failed')
                return bytes(replies)
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=9)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()


def cache_plan(work, base, toolchain):
    request = certificates.encoded({'work': str(work), 'base': str(base), 'toolchain': str(toolchain)})
    result = capture(['/usr/bin/python3', '-B', str(APP/'cache-plan.py')], request, 19, 256*1024)
    return json.loads(result)


def has_hot_dependencies(work, plan):
    required = (work/'outside-build-order.txt').read_text().splitlines()
    kinds = ('olean', 'kproof')
    return all(sum(item['record']['name'].endswith('.'+kind) for item in plan['objects']) == len(required) for kind in kinds)


def queue_audit(job, context, work, base, manifest):
    audits = STATE/'audits'
    audits.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=audits, prefix='.pending.', delete=False) as out:
        name = Path(out.name)
        try:
            body = {'job': job, 'context': context, 'snapshot': base.name, 'manifest': manifest,
                    'files': {key:base64.b64encode((work/key).read_bytes()).decode() for key in certificates.PREPARED_FILES}}
            out.write(certificates.encoded(body))
            out.flush()
            os.fsync(out.fileno())
            os.replace(name, audits/f'{job}-{context["request_sha256"]}.json')
        finally:
            name.unlink(missing_ok=True)


def verify(job, work, project, toolchain, ownership, *, cancelled=None):
    """Return a checked manifest, or None to run the canonical source verifier."""
    from verify_proof import grh_reached

    base = project.parent.resolve(strict=True)
    try:
        current = policy()
        if (current is None or (work/'task.kind').read_text().strip() != 'prove'
                or (work/'proof.lean').stat().st_size > current['max_source_bytes'] or grh_reached(work)):
            return None
        if cancelled is not None and cancelled.is_set():
            return None
        with lease(base, current['workers']) as selection:
            if selection is None:
                return None
            node, budget = selection
            plan = cache_plan(work, base, toolchain)
            if not has_hot_dependencies(work, plan):
                LOGGER.info('Elastic job %s uses canonical source because its cache is cold', job)
                return None
            args = [str(work), str(base), str(toolchain), str(ownership), str(job)]
            packed = capture(['/usr/bin/python3','-B',str(APP/'pack.py'), *args], certificates.encoded(plan), 16, 4*1024**2)
            command = ['/usr/bin/ssh','-T','-F',os.environ["GOLDBACH_NODES_SSH_CONFIG"],node,'verify']
            result = json.loads(capture(command, packed, budget, OUTPUT_LIMIT))
            attempt = json.loads(packed)['attempt']
            digest = hashlib.sha256(packed).hexdigest()
            if (result['job'] != str(job) or result['attempt'] != attempt or result['request_sha256'] != digest
                    or result['status'] != 'accepted' or result['worker'] != node):
                return None
            revision = (base/'PROOF_MERGE_REVISION').read_text().strip()
            catalogue = (base/'CATALOGUE_REVISION').read_text().strip()
            ctx = certificates.expected(job, attempt, digest, work, base, revision, catalogue)
            with tempfile.TemporaryDirectory(prefix='cert.', dir=STATE) as folder:
                destination = Path(folder)
                leaf = destination/'proof.kproof'
                contents = base64.b64decode(result['certificate'], validate=True)
                if not 0 < len(contents) <= certificates.MAX_CERTIFICATE_BYTES:
                    return None
                leaf.write_bytes(contents)
                leaf.chmod(0o644)
                salt = Path(os.environ["GOLDBACH_AUDIT_SALT_FILE"]).read_bytes()
                replay_payload = certificates.encoded({'work': str(work),'temp': folder,'base':str(base),
                                                       'toolchain':str(toolchain),'ownership':str(ownership)})
                def check():
                    output = capture(['/usr/bin/python3','-B',str(APP/'kernel.py')], replay_payload, 57, 512*1024)
                    return json.loads(output)
                decision = certificates.evaluate(ctx,node,result['signature'],leaf,CONFIG/'policy.json',check,audit_salt=salt)
                if decision['status'] != 'verified':
                    LOGGER.info('Elastic job %s uses canonical source after %s', job, decision['reason'])
                    return None
                manifest = decision['manifest']
                if decision['audit']:
                    queue_audit(job,ctx,work,base,manifest)
                LOGGER.info('Elastic job %s used %s with kernel replay %.3fs', job, node, decision['seconds'])
                return manifest
    except (OSError, ValueError, KeyError, RuntimeError, TypeError, subprocess.SubprocessError) as error:
        LOGGER.warning('Elastic job %s uses canonical source after %s', job, type(error).__name__)
        return None
