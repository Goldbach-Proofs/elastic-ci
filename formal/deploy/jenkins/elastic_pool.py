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
from verify_proof import ProofCancelled, ProofRejected

CONFIG = Path(os.environ.get('ELASTIC_CONFIG','/etc/goldbach-ci/elastic-pool'))
STATE = Path(os.environ.get('ELASTIC_STATE','/var/lib/goldbach-ci-elastic-pool'))
APP = Path(os.environ.get('ELASTIC_APP','/opt/goldbach-ci/elastic-pool'))
LOGGER = logging.getLogger(__name__)
NODE = re.compile(r'worker-[1-6]')
OUTPUT_LIMIT = 90 * 1024 * 1024
DEFAULT_QUEUE_TIMEOUT_SECONDS = 1800
DEFAULT_QUEUE_POLL_SECONDS = 5
DEFAULT_MAX_QUEUED_JOBS = 64


class ElasticPoolUnavailable(RuntimeError):
    """No elastic worker could complete the proof while dispatch_only is enabled."""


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


def is_dispatch_only(current=None):
    if os.environ.get('ELASTIC_DISPATCH_ONLY') == '1':
        return True
    if current is None:
        try:
            current = policy()
        except (OSError, ValueError, TypeError):
            current = None
    return bool(current and current.get('dispatch_only') is True)


def queue_settings(current=None):
    current = current or {}
    timeout = current.get('queue_timeout_seconds', DEFAULT_QUEUE_TIMEOUT_SECONDS)
    poll = current.get('queue_poll_seconds', DEFAULT_QUEUE_POLL_SECONDS)
    max_queued = current.get('max_queued_jobs', DEFAULT_MAX_QUEUED_JOBS)
    if type(timeout) is not int or not 1 <= timeout <= 14400:
        timeout = DEFAULT_QUEUE_TIMEOUT_SECONDS
    if type(poll) not in (int, float) or not 0.05 <= poll <= 60:
        poll = DEFAULT_QUEUE_POLL_SECONDS
    if type(max_queued) is not int or not 1 <= max_queued <= 512:
        max_queued = DEFAULT_MAX_QUEUED_JOBS
    return timeout, poll, max_queued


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
def lease(base, allowed, *, exclude=()):
    leases = STATE / 'leases'
    leases.mkdir(mode=0o700, exist_ok=True)
    excluded = set(exclude or ())
    candidates = list(ready_workers(base))
    def last_use(item):
        path = leases / item[0]
        return path.stat().st_mtime if path.exists() else 0
    for node, budget in sorted(candidates, key=last_use):
        if node not in allowed or node in excluded:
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


@contextmanager
def _queue_slot(max_queued):
    queue_dir = STATE / 'queue'
    queue_dir.mkdir(mode=0o700, exist_ok=True)
    for index in range(max_queued):
        slot = queue_dir / f'slot-{index}.lock'
        handle = slot.open('a')
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            continue
        try:
            yield index
        finally:
            handle.close()
        return
    LOGGER.error('elastic_pool_queue_full max_queued=%d', max_queued)
    raise ElasticPoolUnavailable(f'Elastic worker queue is full ({max_queued} waiting jobs)')


@contextmanager
def queued_lease(base, allowed, *, timeout_seconds=DEFAULT_QUEUE_TIMEOUT_SECONDS,
                 poll_seconds=DEFAULT_QUEUE_POLL_SECONDS, max_queued=DEFAULT_MAX_QUEUED_JOBS,
                 cancelled=None, exclude=()):
    """Wait boundedly for a ready worker instead of falling back to local main CI."""
    with _queue_slot(max_queued):
        deadline = time.monotonic() + timeout_seconds
        while True:
            if cancelled is not None and cancelled.is_set():
                raise ProofCancelled('Proof verification cancelled while waiting for an elastic worker')
            with lease(base, allowed, exclude=exclude) as selection:
                if selection is not None:
                    yield selection
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                LOGGER.error('elastic_pool_queue_timeout timeout_seconds=%d', timeout_seconds)
                raise ElasticPoolUnavailable(
                    f'No elastic worker became available within {timeout_seconds}s'
                )
            time.sleep(min(poll_seconds, remaining))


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


def cache_plan(work, base, toolchain, *, schema=None, cpus=None):
    payload = {'work': str(work), 'base': str(base), 'toolchain': str(toolchain)}
    if schema == 2:
        payload['schema'] = 2
        if cpus is not None:
            payload['cpus'] = cpus
    request = certificates.encoded(payload)
    result = capture(['/usr/bin/python3', '-B', str(APP/'cache-plan.py')], request, 19, 256*1024)
    return json.loads(result)


def has_hot_dependencies(work, plan):
    required = (work/'outside-build-order.txt').read_text().splitlines()
    if plan.get('schema') == 2:
        return sum(item['record']['name'].endswith('.olean') for item in plan['objects']) == len(required)
    kinds = ('olean', 'kproof')
    return all(sum(item['record']['name'].endswith('.'+kind) for item in plan['objects']) == len(required) for kind in kinds)


def queue_audit(job, context, work, base, manifest, *, worker=None):
    audits = STATE/'audits'
    audits.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=audits, prefix='.pending.', delete=False) as out:
        name = Path(out.name)
        try:
            body = {'job': job, 'context': context, 'snapshot': base.name, 'manifest': manifest,
                    'files': {key:base64.b64encode((work/key).read_bytes()).decode() for key in certificates.PREPARED_FILES}}
            if worker is not None:
                body['worker'] = worker
            out.write(certificates.encoded(body))
            out.flush()
            os.fsync(out.fileno())
            os.replace(name, audits/f'{job}-{context["request_sha256"]}.json')
        finally:
            name.unlink(missing_ok=True)


def promote_worker_artifacts(staged_artifacts):
    """Best-effort controller promotion of staged worker artifacts after verified replay."""
    if not staged_artifacts:
        return {'promoted': 0, 'errors': 0}
    try:
        from goldbach_cache_pool import BUCKET, ENDPOINT, promote_staged
        from publish_proof_base import SignedOssStorage

        signer = SignedOssStorage(
            os.environ['GOLDBACH_SIGNER_DESTINATION'],
            Path(os.environ['GOLDBACH_CACHE_SIGNER_IDENTITY']),
            Path(os.environ['GOLDBACH_SSH_KNOWN_HOSTS']),
            BUCKET,
            ENDPOINT,
        )
        return promote_staged(Path(os.environ.get('GOLDBACH_CACHE_MIRROR_STATE', '/var/lib/goldbach-ci-cache-mirror')),
                              signer, staged_artifacts)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        LOGGER.warning('Unable to promote staged worker cache artifacts (%s)', type(exc).__name__)
        return {'promoted': 0, 'errors': len(staged_artifacts)}


def store_trusted_kproof(leaf, work, toolchain):
    """Persist a controller-verified leaf .kproof into the trusted local replay pool."""
    try:
        from lean_dep_cache import kproof_content_key

        pool_dir = Path(os.environ.get('GOLDBACH_TRUSTED_KPROOF_CACHE',
                                       '/var/lib/goldbach-ci-cache-mirror/trusted-kproofs'))
        pool_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        module = (Path(work) / 'pr.module').read_text().strip()
        source = (Path(work) / 'proof.lean').read_bytes()
        key = kproof_content_key(toolchain, module, source)
        target = pool_dir / f'{key}.kproof'
        if target.is_file():
            return target
        with tempfile.NamedTemporaryFile(dir=pool_dir, prefix='.kproof.', delete=False) as out:
            temp_path = Path(out.name)
            try:
                out.write(Path(leaf).read_bytes())
                out.flush()
                os.fsync(out.fileno())
                os.chmod(temp_path, 0o644)
                os.replace(temp_path, target)
            finally:
                temp_path.unlink(missing_ok=True)
        return target
    except (OSError, ValueError) as exc:
        LOGGER.warning('Unable to persist verified trusted kproof (%s)', type(exc).__name__)
        return None


def _run_on_worker(node, budget, job, work, base, toolchain, ownership, current):
    schema = 2 if (current.get('native_cache_plan') or is_dispatch_only(current)) else None
    cpus = current.get('worker_cpus', 8) if schema == 2 else None
    try:
        plan = cache_plan(work, base, toolchain, schema=schema, cpus=cpus)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        if not is_dispatch_only(current):
            raise
        LOGGER.warning('Elastic job %s proceeding without cache plan in dispatch_only mode', job)
        plan = {'schema': 2, 'cpus': cpus or 8, 'lean_sha256': '', 'objects': []}
    if not is_dispatch_only(current) and not has_hot_dependencies(work, plan):
        LOGGER.info('Elastic job %s uses canonical source because its cache is cold', job)
        return None, None, None
    args = [str(work), str(base), str(toolchain), str(ownership), str(job)]
    packed = capture(['/usr/bin/python3','-B',str(APP/'pack.py'), *args], certificates.encoded(plan), 16, 4*1024**2)
    command = ['/usr/bin/ssh','-T','-F',os.environ["GOLDBACH_NODES_SSH_CONFIG"],node,'verify']
    result = json.loads(capture(command, packed, budget, OUTPUT_LIMIT))
    attempt = json.loads(packed)['attempt']
    digest = hashlib.sha256(packed).hexdigest()
    return result, attempt, digest


def verify(job, work, project, toolchain, ownership, *, cancelled=None):
    """Return a checked manifest, or None to run the canonical source verifier.

    When dispatch_only is enabled, local main-CI fallback is disabled: jobs wait
    in a bounded worker queue, cold dependencies compile on workers, rejections
    are optionally confirmed on an independent peer worker, and pool exhaustion
    raises ElasticPoolUnavailable.
    """
    from verify_proof import grh_reached

    base = project.parent.resolve(strict=True)
    dispatch_only = is_dispatch_only()
    try:
        current = policy()
        if current is None:
            if dispatch_only:
                raise ElasticPoolUnavailable('Elastic pool policy is disabled or quarantined')
            return None
        dispatch_only = is_dispatch_only(current)
        if ((work/'task.kind').read_text().strip() != 'prove'
                or (work/'proof.lean').stat().st_size > current['max_source_bytes'] or grh_reached(work)):
            if dispatch_only:
                raise ElasticPoolUnavailable('Proof task is outside elastic pool policy while dispatch_only is enabled')
            return None
        if cancelled is not None and cancelled.is_set():
            if dispatch_only:
                raise ProofCancelled('Proof verification cancelled before elastic dispatch')
            return None

        timeout_s, poll_s, max_queued = queue_settings(current)
        excluded = set()
        rejection_reason = None
        max_attempts = 2 if dispatch_only else 1
        for attempt_index in range(max_attempts):
            lease_ctx = (
                queued_lease(base, current['workers'], timeout_seconds=timeout_s,
                             poll_seconds=poll_s, max_queued=max_queued,
                             cancelled=cancelled, exclude=excluded)
                if dispatch_only
                else lease(base, current['workers'], exclude=excluded)
            )
            try:
                with lease_ctx as selection:
                    if selection is None:
                        return None
                    node, budget = selection
                    result, attempt, digest = _run_on_worker(
                        node, budget, job, work, base, toolchain, ownership, current
                    )
                    if result is None:
                        return None
                    if (result.get('job') != str(job) or result.get('attempt') != attempt
                            or result.get('request_sha256') != digest):
                        if dispatch_only:
                            excluded.add(node)
                            continue
                        return None
                    if result.get('status') == 'rejected':
                        reason = result.get('reason') or 'Elastic worker rejected the proof'
                        if not dispatch_only:
                            return None
                        if (attempt_index == 0 and current.get('confirm_rejections', True)
                                and len(current['workers']) > 1):
                            rejection_reason = reason
                            excluded.add(node)
                            LOGGER.info('Elastic job %s rejected by %s; confirming on a peer worker', job, node)
                            continue
                        raise ProofRejected(reason)
                    if result.get('status') != 'accepted' or result.get('worker') != node:
                        if dispatch_only:
                            excluded.add(node)
                            continue
                        return None
                    revision = (base/'PROOF_MERGE_REVISION').read_text().strip()
                    catalogue = (base/'CATALOGUE_REVISION').read_text().strip()
                    ctx = certificates.expected(job, attempt, digest, work, base, revision, catalogue)
                    with tempfile.TemporaryDirectory(prefix='cert.', dir=STATE) as folder:
                        destination = Path(folder)
                        leaf = destination/'proof.kproof'
                        contents = base64.b64decode(result['certificate'], validate=True)
                        if not 0 < len(contents) <= certificates.MAX_CERTIFICATE_BYTES:
                            if dispatch_only:
                                excluded.add(node)
                                continue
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
                            LOGGER.info('Elastic job %s failed kernel replay after %s', job, decision['reason'])
                            if dispatch_only:
                                excluded.add(node)
                                continue
                            return None
                        manifest = decision['manifest']
                        store_trusted_kproof(leaf, work, toolchain)
                        if result.get('staged_artifacts'):
                            promote_worker_artifacts(result['staged_artifacts'])
                        if decision['audit']:
                            queue_audit(job, ctx, work, base, manifest, worker=node)
                        LOGGER.info('Elastic job %s used %s with kernel replay %.3fs', job, node, decision['seconds'])
                        return manifest
            except ElasticPoolUnavailable:
                if rejection_reason is not None:
                    raise ProofRejected(rejection_reason)
                raise
        if rejection_reason is not None:
            raise ProofRejected(rejection_reason)
        if dispatch_only:
            raise ElasticPoolUnavailable(f'Elastic job {job} could not be verified by any worker')
        return None
    except (ProofRejected, ProofCancelled, ElasticPoolUnavailable):
        raise
    except (OSError, ValueError, KeyError, RuntimeError, TypeError, subprocess.SubprocessError) as error:
        if dispatch_only:
            LOGGER.error('Elastic job %s failed in dispatch_only mode after %s', job, type(error).__name__)
            raise ElasticPoolUnavailable(f'Elastic dispatch failed: {type(error).__name__}') from error
        LOGGER.warning('Elastic job %s uses canonical source after %s', job, type(error).__name__)
        return None
