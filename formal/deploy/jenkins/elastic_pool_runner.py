"""Run a new Jenkins proof through an elastic lane with the canonical fallback."""

import contextvars
import fcntl
import json
import os
import re
import socket
import socketserver
import sqlite3
from contextlib import closing
from pathlib import Path

import elastic_pool
import formal_proof
import site_runner
from desk_outbox import ACTIVE_HEARTBEAT_TTL, mark_active_job

JOB = re.compile(rb'formal ([1-9][0-9]{0,17}) keepalive\n')
DIGEST = re.compile(r'[a-f0-9]{40}')
PARENT = Path('/run/goldbach-ci-site')
SOCKET = PARENT / os.environ.get('ELASTIC_SOCKET','elastic-formal.sock')
ORIGINAL = PARENT / 'runner.sock'
CURRENT_JOB = contextvars.ContextVar('goldbach_elastic_active_job', default=None)
SOURCE = formal_proof.verify


def source_or_certificate(file, work, project, toolchain, ownership_check, **options):
    job = CURRENT_JOB.get()
    dispatch_only = elastic_pool.is_dispatch_only()
    if job is not None and os.environ.get("ELASTIC_PROTOCOL")=="2":
        import elastic_jit_dispatch as dispatch
        manifest=dispatch.verify(job,work,project,toolchain,ownership_check,cancelled=options.get("cancelled"))
        if manifest is not None:return manifest
        if dispatch_only:
            raise elastic_pool.ElasticPoolUnavailable('Main CI local compilation is disabled in dispatch_only mode')
        return dispatch.source_fallback(job,SOURCE,file,work,project,toolchain,ownership_check,options)
    manifest = elastic_pool.verify(job, work, project, toolchain, ownership_check,
                                   cancelled=options.get('cancelled')) if job is not None else None
    if manifest is not None:
        return manifest
    if dispatch_only:
        raise elastic_pool.ElasticPoolUnavailable('Main CI local compilation is disabled in dispatch_only mode')
    return SOURCE(file, work, project, toolchain, ownership_check, **options)


def eligible(database, job):
    current = elastic_pool.policy()
    if current is None:
        return False
    if (not elastic_pool.is_dispatch_only(current)
            and not any(elastic_pool.ready_workers(site_runner.TRUSTED_BASE.resolve(strict=True)))):
        return False
    with closing(sqlite3.connect(Path(database).as_uri() + '?mode=ro', uri=True, timeout=4)) as db:
        row = db.execute("SELECT sha, pr, trigger FROM ci_jobs WHERE id=? AND kind='authoritative'", (job,)).fetchone()
    if not row:
        return False
    sha, pr, trigger = row
    if not DIGEST.fullmatch(sha) or pr != 0 or trigger != f'bundle:slow:{sha}':
        return False
    bundle = Path(os.environ['GOLDBACH_SUBMISSIONS_DIR']) / sha
    ticket = json.loads((bundle / 'ticket.json').read_bytes())
    work = (bundle / 'proof.lean').lstat()
    return (ticket['kind'] == 'prove' and ticket.get('kproof_sha256') is None
            and work.st_size <= 512 * 1024)


class Handler(socketserver.StreamRequestHandler):
    def relay(self, request):
        with socket.socket(socket.AF_UNIX) as original:
            original.settimeout(17700)
            original.connect(str(ORIGINAL))
            original.sendall(request)
            with original.makefile('rb') as reply:
                for row in reply:
                    self.wfile.write(row)
                    self.wfile.flush()

    def handle(self):
        self.connection.settimeout(15)
        request = self.rfile.readline(128)
        matches = JOB.fullmatch(request)
        if not matches:
            self.wfile.write(b'3\n')
            return
        job = int(matches[1])
        database = os.environ['GOLDBACH_CI_DATABASE']
        try:
            choose = eligible(database, job)
        except (OSError, ValueError, KeyError, sqlite3.Error):
            choose = False
        if not choose:
            self.relay(request)
            return
        locks = elastic_pool.STATE / 'jobs'
        locks.mkdir(mode=0o700, exist_ok=True)
        with (locks / str(job)).open('a') as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)

            def heartbeat():
                with closing(sqlite3.connect(database, timeout=5)) as db:
                    mark_active_job(db, job)

            def run():
                token = CURRENT_JOB.set(job)
                try:
                    return site_runner.check_formal(job)
                finally:
                    CURRENT_JOB.reset(token)

            site_runner.run_with_keepalive(self.wfile, True, run, on_tick=heartbeat,
                                         interval=min(ACTIVE_HEARTBEAT_TTL / 4, 15))


def main():
    # The sandbox reads prepared files as UID 1000, as in the primary runner.
    os.umask(0o022)
    formal_proof.verify = source_or_certificate
    SOCKET.unlink(missing_ok=True)
    try:
        with site_runner.RunnerServer(str(SOCKET), Handler) as server:
            os.chown(SOCKET, 0, 1000)
            SOCKET.chmod(0o660)
            server.serve_forever()
    finally:
        SOCKET.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
