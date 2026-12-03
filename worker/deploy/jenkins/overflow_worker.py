"""Run CI-prepared proof inputs on a separate, explicitly provisioned worker."""

import argparse
import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import suppress
from pathlib import Path

import verify_proof
from elastic_native import NativeHostPressure, NativeOutOfMemory, distinct_core_cpus, host_under_pressure
from lean_dep_cache import COMMUNITY_CACHE_LIMIT, proof_base_revision, prune_community
from verdict_manifest import GRH_MODULE, MODULE, PROOF_MODULE, module_path


PREPARED_FILES = ("proof.lean", "statement.txt", "pr.module", "task.kind",
                  "base-imports.txt", "outside-build-order.txt")
MAX_MESSAGE = 4 * 1024 * 1024
MAX_PROOF = 2 * 1024 * 1024
ELASTIC_MAX_PROOF = 512 * 1024
MAX_RESULT = 512 * 1024
ELASTIC_PROOF_CPUS = 8
ELASTIC_RETRY_CPUS = 2
ELASTIC_CASE_SECONDS = 120 * 60
ELASTIC_CLEANUP_SECONDS = 60
CI_PHASE_MULTIPLIER = 3
# Active main CI phase ceilings for source replay, observed on 2026-12-01.
CI_DEPENDENCY_SECONDS = 30 * 60
CI_SUBMISSION_SECONDS = 60 * 60
CI_KERNEL_SECONDS = 20 * 60
CI_GRH_KERNEL_SECONDS = 75 * 60
CI_KPROOF_EXPORT_SECONDS = 120
CI_GRH_KPROOF_EXPORT_SECONDS = 600
CONTROLLER = Path(__file__).resolve().parent
UNSTARTED = {"busy", "baseline_mismatch", "unsupported_task"}
RETRYABLE = UNSTARTED | {"resource_limit", "infrastructure_error"}
RESOURCE_FAILURES = ("REJECTED (memory):", "REJECTED (timeout):")


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def baseline(base, toolchain, ownership_check, work):
    project = base / "lean"
    paths = [
        proof_base_revision(base), base / "CATALOGUE_REVISION",
        *(project / name for name in ("lean-toolchain", "lake-manifest.json", "lakefile.toml")),
        toolchain / "bin/lean", toolchain / "bin/lake", ownership_check,
        project / ".lake/build/bin/checklemma",
        *(CONTROLLER / name for name in ("verify_proof.py", "verdict_manifest.py", "lean_dep_cache.py",
                                         "elastic_native.py")),
    ]
    for module in (work / "base-imports.txt").read_text().splitlines():
        if MODULE.fullmatch(module) is None:
            raise ValueError("Invalid base import")
        paths.append(project / ".lake/build/lib/lean" / Path(module_path(module)).with_suffix(".olean"))
    for module in (work / "outside-build-order.txt").read_text().splitlines():
        if PROOF_MODULE.fullmatch(module) is None:
            raise ValueError("Invalid dependency module")
        paths.append(project / module_path(module))
    return hashlib.sha256(encoded([sha256(path) for path in paths])).hexdigest()


def request_for(job, work, base, toolchain, ownership_check, *, cache_plan=None):
    if not re.fullmatch(r"[1-9][0-9]{0,17}", str(job)):
        raise ValueError("Invalid CI job ID")
    request = {
        "job": str(job),
        "attempt": uuid.uuid4().hex,
        "baseline": baseline(base, toolchain, ownership_check, work),
        "files": {name: base64.b64encode((work / name).read_bytes()).decode() for name in PREPARED_FILES},
    }
    if cache_plan is not None:
        request["cache_plan"] = cache_plan
    payload = encoded(request)
    if len(payload) > MAX_MESSAGE:
        raise ValueError("Prepared proof is too large for overflow execution")
    return payload


def handle(raw, base, toolchain, ownership_check, lock_path, *, memory_gib=16, native=False,
           native_cache=None, one_thread_per_core=False, certificate_path=None):
    deadline = time.monotonic() + ELASTIC_CASE_SECONDS - ELASTIC_CLEANUP_SECONDS
    payload = json.loads(raw)
    job, attempt = payload["job"], payload["attempt"]
    files = payload["files"]
    if (not re.fullmatch(r"[1-9][0-9]{0,17}", job) or not re.fullmatch(r"[0-9a-f]{32}", attempt)
            or set(files) != set(PREPARED_FILES)):
        raise ValueError("Invalid overflow request")
    receipt = {"job": job, "attempt": attempt, "request_sha256": hashlib.sha256(raw).hexdigest()}
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**receipt, "status": "busy"}
        if native and host_under_pressure():
            return {**receipt, "status": "busy"}
        if native_cache is not None:
            info = native_cache.stat()
            if native_cache.is_symlink() or not native_cache.is_dir() or info.st_uid != 0 or info.st_mode & 0o022:
                return {**receipt, "status": "infrastructure_error"}
            if not prune_community(native_cache):
                return {**receipt, "status": "resource_limit", "reason": "Elastic cache disk is below its free-space floor"}
        if native and shutil.disk_usage(tempfile.gettempdir()).free < COMMUNITY_CACHE_LIMIT:
            return {**receipt, "status": "resource_limit", "reason": "Elastic job disk is below its free-space floor"}
        with tempfile.TemporaryDirectory(prefix="goldbach-overflow-") as directory:
            work = Path(directory)
            for name in PREPARED_FILES:
                data = base64.b64decode(files[name], validate=True)
                if len(data) > (MAX_PROOF if name == "proof.lean" else 65536):
                    raise ValueError("Prepared proof file is too large")
                if name == "proof.lean" and len(data) > ELASTIC_MAX_PROOF:
                    return {**receipt, "status": "unsupported_task"}
                (work / name).write_bytes(data)
            try:
                ready_baseline = baseline(base, toolchain, ownership_check, work)
            except FileNotFoundError:
                return {**receipt, "status": "baseline_mismatch"}
            if payload["baseline"] != ready_baseline:
                return {**receipt, "status": "baseline_mismatch"}
            module = (work / "pr.module").read_text().strip()
            if not PROOF_MODULE.fullmatch(module) or (work / "task.kind").read_text().strip() != "prove":
                return {**receipt, "status": "unsupported_task"}
            base_imports = (work / "base-imports.txt").read_text().splitlines()
            grh = any(GRH_MODULE.fullmatch(name) or name.startswith(("ResearchSupport.GRH.", "ResearchSupport.GRHSource."))
                      or name in {"ResearchSupport.GRH", "ResearchSupport.GRHSource"} for name in base_imports)
            kernel_seconds = CI_GRH_KERNEL_SECONDS if grh else CI_KERNEL_SECONDS
            export_seconds = CI_GRH_KPROOF_EXPORT_SECONDS if grh else CI_KPROOF_EXPORT_SECONDS
            containers = set()
            logical_cpus = ()
            if native:
                with suppress(AttributeError, OSError):
                    logical_cpus = tuple(sorted(os.sched_getaffinity(0)))
            cpu_affinity = ()
            if one_thread_per_core and logical_cpus:
                try:
                    cpu_affinity = distinct_core_cpus(logical_cpus)
                except OSError:
                    logging.warning("CPU topology is unavailable; using the available logical CPUs", exc_info=True)
            available_cpus = cpu_affinity or logical_cpus
            primary_cpus = len(available_cpus) if available_cpus else ELASTIC_PROOF_CPUS
            retry_cpus = min(ELASTIC_RETRY_CPUS, max(1, primary_cpus - 1))

            def track_container(name, started):
                if started:
                    containers.add(name)

            def verify_attempt(replay, cpus, **options):
                if cpu_affinity:
                    options["native_cpu_affinity"] = cpu_affinity[:cpus]
                if certificate_path is not None:
                    options["certificate_path"] = certificate_path
                return verify_proof.verify(
                    "lean/" + module_path(module), replay, base / "lean", toolchain, ownership_check,
                    memory_gib=memory_gib, cpus=cpus, on_container=track_container,
                    dependency_seconds=CI_PHASE_MULTIPLIER * CI_DEPENDENCY_SECONDS,
                    submission_seconds=CI_PHASE_MULTIPLIER * CI_SUBMISSION_SECONDS,
                    kernel_seconds=CI_PHASE_MULTIPLIER * kernel_seconds,
                    kproof_export_seconds=CI_PHASE_MULTIPLIER * export_seconds, **options,
                )

            try:
                if native:
                    if native_cache is not None and "cache_plan" in payload:
                        from goldbach_cache_pool import prime

                        prime(native_cache, work, base, toolchain, primary_cpus, payload["cache_plan"])
                    try:
                        manifest = verify_attempt(work, primary_cpus, native_deadline=deadline,
                                                  native_cache=native_cache)
                    except NativeOutOfMemory:
                        with tempfile.TemporaryDirectory(prefix="goldbach-overflow-retry-") as retry:
                            replay = Path(retry)
                            for name in PREPARED_FILES:
                                shutil.copyfile(work / name, replay / name)
                            manifest = verify_attempt(replay, retry_cpus, native_deadline=deadline,
                                                      native_cache=native_cache)
                else:
                    manifest = verify_attempt(work, ELASTIC_PROOF_CPUS, job_deadline=deadline)
            except NativeOutOfMemory:
                threads = "one thread" if retry_cpus == 1 else "two threads"
                return {**receipt, "status": "resource_limit", "reason": f"Elastic replay exceeded its memory limit at {threads}"}
            except NativeHostPressure:
                return {**receipt, "status": "resource_limit", "reason": "Host memory pressure paused elastic replay"}
            except verify_proof.ProofRejected as exc:
                reason = str(exc)
                resource_limit = reason.startswith(RESOURCE_FAILURES)
                return {**receipt, "status": "resource_limit" if resource_limit else "rejected", "reason": reason}
            except subprocess.CalledProcessError as exc:
                if exc.returncode in (124, 137):
                    return {**receipt, "status": "resource_limit", "reason": "Elastic dependency exceeded its resource limit"}
                return {**receipt, "status": "infrastructure_error"}
            except (OSError, subprocess.TimeoutExpired):
                return {**receipt, "status": "infrastructure_error"}
            except KeyboardInterrupt:
                if containers:
                    with suppress(OSError, subprocess.TimeoutExpired):
                        subprocess.run(["docker", "rm", "-f", *sorted(containers)], timeout=10,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                raise
            finally:
                if native_cache is not None:
                    try:
                        prune_community(native_cache)
                    except OSError:
                        logging.warning("Unable to trim the elastic community cache", exc_info=True)
            return {**receipt, "status": "accepted", "manifest": manifest}


def dispatch(command, payload, timeout):
    """Use a fixed local command or a host-key-pinned SSH command; never retry here."""
    result = subprocess.run(command, input=payload, stdout=subprocess.PIPE, check=True, timeout=timeout)
    if len(result.stdout) > MAX_RESULT:
        raise ValueError("Overflow worker response exceeds size limit")
    receipt = json.loads(result.stdout)
    request = json.loads(payload)
    if (receipt.get("job") != request["job"] or receipt.get("attempt") != request["attempt"]
            or receipt.get("request_sha256") != hashlib.sha256(payload).hexdigest()
            or receipt.get("status") not in RETRYABLE | {"rejected", "accepted"}):
        raise ValueError("Overflow worker response does not match the active request")
    if receipt["status"] == "accepted" and not isinstance(receipt.get("manifest"), dict):
        raise ValueError("Overflow worker did not return the verification manifest")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--toolchain", type=Path, required=True)
    parser.add_argument("--ownership-check", type=Path, required=True)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--native", action="store_true", help="Use systemd on a dedicated elastic worker")
    parser.add_argument("--dep-cache", type=Path, help="Worker-owned community cache directory")
    parser.add_argument("--one-thread-per-core", action="store_true", help="Bind native verification to one vCPU per core")
    args = parser.parse_args()
    if args.dep_cache is not None and not args.native:
        parser.error("--dep-cache requires --native")
    if args.one_thread_per_core and not args.native:
        parser.error("--one-thread-per-core requires --native")
    raw = sys.stdin.buffer.read(MAX_MESSAGE + 1)
    if len(raw) > MAX_MESSAGE:
        raise SystemExit("Overflow request exceeds size limit")
    if not args.lock.parent.is_dir():
        raise SystemExit("Overflow lock directory was not provisioned")
    def interrupted(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    # Keep the response on stdout and send child verifier diagnostics to stderr.
    stdout = sys.stdout.buffer
    saved_stdout = stdout.fileno()
    with os.fdopen(os.dup(saved_stdout), "wb") as response:
        os.dup2(sys.stderr.fileno(), saved_stdout)
        result = handle(raw, args.base.resolve(strict=True), args.toolchain,
                        args.ownership_check, args.lock, native=args.native, native_cache=args.dep_cache,
                        one_thread_per_core=args.one_thread_per_core)
        response.write(encoded(result) + b"\n")


if __name__ == "__main__":
    main()
