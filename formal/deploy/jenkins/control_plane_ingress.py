#!/usr/bin/env python3
"""Pull-mode ingress for Goldbach control-plane jobs (/api/v1/worker/*).

Lives alongside `elastic_pool_runner.py` in `formal/deploy/jenkins/` and
delegates all Lean compilation and kernel checks directly to elastic-ci's
canonical verifier (`control_plane_verify.py` -> `verify_proof.py` /
`proof_routing.py`).

Security & correctness invariants:
- Authenticates payload/renew/result calls with both worker Bearer token and active `lease_token`.
- Verifies SHA-256 of every synced proof blob before materializing an immutable snapshot directory.
- Never advances `known_verified_sha` if any proof download fails or mismatches its digest.
- Passes an immutable overlay snapshot directory to each running job so parallel slots never race.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import logging
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

LOG = logging.getLogger("goldbach.control_plane_ingress")

_TELEMETRY_LOCK = threading.Lock()
_METRICS_JSONL = Path(os.environ.get("GOLDBACH_VERIFY_METRICS_FILE", "/var/log/goldbach-ci/verify_metrics.jsonl"))
_FAILURE_ARCHIVE_DIR = Path(os.environ.get("GOLDBACH_FAILURE_ARCHIVE", "/var/lib/goldbach-ci-failures"))
_STATUS_FILE = Path(os.environ.get("GOLDBACH_CONTROL_PLANE_STATUS_FILE", "/var/lib/goldbach-ci-control-plane/status.json"))
_CST = datetime.timezone(datetime.timedelta(hours=8))


def _private_archive_dir(path: Path, *, root: bool = False) -> Path:
    """Create one private component, or repair an owned legacy 0755 child."""
    path.mkdir(mode=0o700, parents=root, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        # The configured root is a trust boundary. Only narrow children inside it
        # that other users could never write, as left by the old V3 writer.
        forbidden = 0o077 if root else 0o022
        if info.st_uid != os.geteuid() or info.st_mode & forbidden:
            raise PermissionError(f"Unsafe failure archive directory: {path}")
        if info.st_mode & 0o077:
            os.fchmod(fd, info.st_mode & 0o700)
    finally:
        os.close(fd)
    return path


def _atomic_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as stream:
            stream.write(text)
        if mode != 0o600:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _record_v3_telemetry(
    worker_id: str,
    job: dict[str, Any],
    result: dict[str, Any],
    *,
    bundle_files: dict[str, Any] | None = None,
) -> None:
    """Emit v3 job metrics to verify_metrics.jsonl and write failure.json on rejection/error."""
    try:
        now = time.time()
        payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
        job_id = str(job.get("job_id") or "unknown")
        kind = str(job.get("kind") or "verify")
        task_id = str(payload.get("task_id") or payload.get("parent_id") or job.get("target_id") or "")
        manifest = result.get("manifest") if isinstance(result.get("manifest"), dict) else {}
        module = str(payload.get("module") or manifest.get("module") or "")
        handle = str(payload.get("author_handle") or payload.get("handle") or "")
        raw_verdict = str(result.get("verdict") or "error").lower()
        verdict_upper = {"accepted": "ACCEPTED", "rejected": "REJECTED"}.get(raw_verdict, "ERROR")
        elapsed_ms = float(result.get("elapsed_ms") or 0)
        total_s = round(max(0.0, elapsed_ms / 1000.0), 3)
        compile_s = float(result.get("compile_s") or 0.0)
        replay_s = float(result.get("replay_s") or 0.0)
        if compile_s <= 0.0 and total_s > 0.0:
            compile_s = total_s

        rec = {
            "ts": round(now, 3),
            "source": "v3",
            "worker_id": worker_id,
            "job_id": job_id,
            "kind": kind,
            "task_id": task_id,
            "module": module,
            "handle": handle,
            "verdict": verdict_upper,
            "total_s": total_s,
            "compile_s": compile_s,
            "replay_s": replay_s,
            "replay_fallback": False,
        }
        try:
            with _TELEMETRY_LOCK:
                _METRICS_JSONL.parent.mkdir(parents=True, exist_ok=True)
                with _METRICS_JSONL.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError as exc:
            LOG.warning("[%s] v3 metrics write failed: %s", worker_id, exc)

        if raw_verdict in ("rejected", "error"):
            dt = datetime.datetime.fromtimestamp(now, tz=_CST)
            iso_now = dt.isoformat(timespec="seconds")
            safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in job_id)[:80]
            dest_dir = _private_archive_dir(_FAILURE_ARCHIVE_DIR, root=True)
            for part in (dt.strftime("%Y-%m-%d"), dt.strftime("%H"), f"v3-{safe_id}"):
                dest_dir = _private_archive_dir(dest_dir / part)
            src_out = dest_dir / "source.lean"
            if isinstance(bundle_files, dict) and bundle_files:
                entry_file = str(payload.get("entry_file") or "")
                src_text = (
                    bundle_files.get(entry_file)
                    if entry_file in bundle_files
                    else next(iter(bundle_files.values()), None)
                )
                if isinstance(src_text, str) and src_text:
                    _atomic_text(src_out, src_text[: 2 * 1024 * 1024])
            diag = str(result.get("diagnostic") or f"{verdict_upper}: v3 verification failed")[:4000]
            stage = "infra" if raw_verdict == "error" else ("statement" if kind == "check_statement" else "source")
            failure_doc = {
                "schema": 1,
                "source": "v3-control-plane",
                "job_id": job_id,
                "verdict": verdict_upper,
                "rejection_stage": stage,
                "reason": diag,
                "archived_at": iso_now,
                "finished_at": iso_now,
                "observed_at": iso_now,
                "source_status": "saved" if not src_out.is_symlink() and src_out.is_file() else "none",
                "source_judge": "leck",
                "worker_id": worker_id,
                "elapsed_ms": int(elapsed_ms),
                "task": {
                    "gap": task_id,
                    "handle": handle,
                    "module": module,
                    "kind": kind,
                },
            }
            _atomic_text(dest_dir / "failure.json", json.dumps(failure_doc, ensure_ascii=False, indent=2) + "\n")
    except Exception as exc:
        LOG.warning("[%s] v3 telemetry write failed: %s", worker_id, exc)


def _write_local_status(worker_id: str, slots_total: int, slots_busy: int) -> None:
    try:
        _STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        status = {
            "ts": int(time.time()),
            "worker_id": worker_id,
            "slots_total": slots_total,
            "slots_busy": slots_busy,
        }
        _atomic_text(_STATUS_FILE, json.dumps(status) + "\n", mode=0o644)
    except OSError as exc:
        LOG.warning("[%s] local status write failed: %s", worker_id, exc)


class ControlPlaneClient:
    """Minimal stdlib HTTP client for `/api/v1/worker/*`."""

    def __init__(self, base_url: str, token: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.timeout = timeout

    def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: Any = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        if params:
            path = f"{path}?{urlencode(params)}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "goldbach-elastic-ci/control-plane",
        }
        if extra_headers:
            headers.update(extra_headers)
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        url = self.base_url + path
        req = Request(url, data=data, headers=headers, method=method)
        host = urlparse(url).hostname or ""
        opener = build_opener(ProxyHandler({})) if host in ("127.0.0.1", "localhost", "::1") else None
        ctx = opener.open(req, timeout=self.timeout) if opener else urlopen(req, timeout=self.timeout)
        with ctx as resp:
            raw = resp.read()
            ct = resp.headers.get("Content-Type") or ""
            if "json" in ct or raw.startswith((b"{", b"[")):
                return json.loads(raw.decode("utf-8"))
            return raw, dict(resp.headers.items())


def free_memory_mb() -> int:
    try:
        with open("/proc/meminfo", encoding="utf-8") as stream:
            for line in stream:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def base_revision(proof_base: Path) -> str:
    rev_file = proof_base / "PROOF_MERGE_REVISION"
    if rev_file.is_file():
        return rev_file.read_text(encoding="utf-8").strip()[:16]
    return proof_base.name[:16]


class ProofOverlayCache:
    """Content-addressed, SHA-256-verified immutable snapshot cache of accepted proofs."""

    def __init__(self, client: ControlPlaneClient, overlay_dir: Path, worker_id: str):
        self.client = client
        self.worker_id = worker_id
        self.overlay_dir = overlay_dir.resolve()
        self.blobs_dir = self.overlay_dir / "blobs"
        self.snapshots_dir = self.overlay_dir / "snapshots"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.known_verified_sha = ""
        self.active_snapshot = self.snapshots_dir / "empty"
        self.active_snapshot.mkdir(parents=True, exist_ok=True)

    def sync(self) -> Path:
        with self._lock:
            try:
                res = self.client.call(
                    "GET",
                    "/api/v1/worker/proofs/sync",
                    params={"known_sha": self.known_verified_sha} if self.known_verified_sha else None,
                )
            except (OSError, HTTPError, URLError) as exc:
                LOG.warning("[%s] proof overlay sync error: %s", self.worker_id, exc)
                return self.active_snapshot

            if res.get("up_to_date"):
                return self.active_snapshot

            remote_sha = str(res.get("sha256", "")).strip()
            remote_mods: dict[str, str] = res.get("modules") or {}
            if not remote_sha:
                return self.active_snapshot

            had_error = False
            mod_relpaths: dict[str, str] = {}
            for mod, expected_sha in sorted(remote_mods.items()):
                blob_path = self.blobs_dir / expected_sha
                rel = "lean/" + mod.replace(".", "/") + ".lean"
                if blob_path.is_file():
                    if hashlib.sha256(blob_path.read_bytes()).hexdigest() == expected_sha:
                        mod_relpaths[mod] = rel
                        continue
                    blob_path.unlink(missing_ok=True)
                try:
                    raw, headers = self.client.call("GET", "/api/v1/worker/proofs/file", params={"module": mod})
                    actual_sha = hashlib.sha256(raw).hexdigest()
                    if actual_sha != expected_sha:
                        LOG.error(
                            "[%s] SHA-256 mismatch for %s: expected=%s actual=%s",
                            self.worker_id, mod, expected_sha, actual_sha,
                        )
                        had_error = True
                        continue
                    tmp_fd, tmp_name = tempfile.mkstemp(dir=self.blobs_dir, prefix=".blob-")
                    try:
                        with os.fdopen(tmp_fd, "wb") as fh:
                            fh.write(raw)
                        os.replace(tmp_name, blob_path)
                    finally:
                        Path(tmp_name).unlink(missing_ok=True)
                    mod_relpaths[mod] = headers.get("X-Goldbach-File") or rel
                except Exception as exc:
                    LOG.warning("[%s] failed to fetch proof %s: %s", self.worker_id, mod, exc)
                    had_error = True

            if had_error:
                return self.active_snapshot

            snap_dir = self.snapshots_dir / remote_sha[:16]
            if not snap_dir.is_dir():
                staging = Path(tempfile.mkdtemp(dir=self.snapshots_dir, prefix=".snap-"))
                try:
                    for mod, expected_sha in sorted(remote_mods.items()):
                        rel = mod_relpaths[mod]
                        dst = staging / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(self.blobs_dir / expected_sha, dst)
                    (staging / "verified-imports.json").write_text(
                        json.dumps(remote_mods, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
                    for attempt in range(5):
                        try:
                            os.replace(staging, snap_dir)
                            break
                        except PermissionError:
                            if snap_dir.is_dir():
                                shutil.rmtree(staging, ignore_errors=True)
                                break
                            if attempt == 4:
                                raise
                            time.sleep(0.05)
                except Exception:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise

            self.active_snapshot = snap_dir
            self.known_verified_sha = remote_sha
            existing = sorted(
                (
                    p for p in self.snapshots_dir.iterdir()
                    if p.is_dir() and not p.name.startswith(".") and p != snap_dir and p.name != "empty"
                ),
                key=lambda p: p.stat().st_mtime_ns,
                reverse=True,
            )
            for old in existing[4:]:
                shutil.rmtree(old, ignore_errors=True)
            return self.active_snapshot


class ControlPlaneIngress:
    """Pull-mode worker ingress bridged directly to `control_plane_verify`."""

    def __init__(
        self,
        *,
        client: ControlPlaneClient,
        worker_id: str,
        capabilities: list[str],
        slots: int,
        proof_base: Path,
        toolchain: Path,
        ownership_check: Path,
        overlay_dir: Path,
        work_dir: Path | None = None,
        poll_interval: float = 2.0,
        heartbeat_interval: float = 30.0,
        lease_seconds: int = 180,
        use_elastic_routing: bool = False,
        docker_runtime: str = "runsc",
        guard_image: str = "goldbach-site-agent:site-check",
        statement_timeout: int = 35,
        check_statement_fn: Callable[..., dict[str, Any]] | None = None,
        verify_job_fn: Callable[..., dict[str, Any]] | None = None,
    ):
        self.client = client
        self.worker_id = worker_id
        self.capabilities = capabilities
        self.slots = max(1, slots)
        self.proof_base = proof_base
        self.toolchain = toolchain.resolve()
        self.ownership_check = ownership_check.resolve()
        self.overlay = ProofOverlayCache(client, overlay_dir, worker_id)
        self.work_dir = (work_dir or (overlay_dir.resolve().parent / "work")).resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.lease_seconds = lease_seconds
        self.use_elastic_routing = use_elastic_routing
        self.docker_runtime = docker_runtime
        self.guard_image = guard_image
        self.statement_timeout = statement_timeout
        self._check_statement_fn = check_statement_fn
        self._verify_job_fn = verify_job_fn

        self._stop = threading.Event()
        self._busy_lock = threading.Lock()
        self._busy = 0

    def _busy_count(self) -> int:
        with self._busy_lock:
            return self._busy

    def _resolve_handlers(self) -> tuple[Callable[..., dict[str, Any]], Callable[..., dict[str, Any]]]:
        if self._check_statement_fn is not None and self._verify_job_fn is not None:
            return self._check_statement_fn, self._verify_job_fn
        import control_plane_verify

        return (
            self._check_statement_fn or control_plane_verify.check_statement,
            self._verify_job_fn or control_plane_verify.verify_job,
        )

    def send_heartbeat(self) -> None:
        try:
            _write_local_status(self.worker_id, self.slots, self._busy_count())
            self.client.call(
                "POST",
                "/api/v1/worker/heartbeat",
                body={
                    "worker_id": self.worker_id,
                    "capabilities": self.capabilities,
                    "slots_total": self.slots,
                    "slots_busy": self._busy_count(),
                    "cpu_count": os.cpu_count() or 1,
                    "mem_free_mb": free_memory_mb(),
                    "base_revision": base_revision(self.proof_base.resolve()),
                    "meta": {
                        "engine": "elastic-ci",
                        "elastic_routing": self.use_elastic_routing,
                        "host": socket.gethostname(),
                    },
                },
            )
        except Exception as exc:
            LOG.warning("[%s] heartbeat error: %s", self.worker_id, exc)

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            self.send_heartbeat()
            self._stop.wait(self.heartbeat_interval)

    def _execute_job(self, job: dict[str, Any]) -> None:
        job_id = job["job_id"]
        kind = job["kind"]
        lease_token = job["lease_token"]
        done = threading.Event()
        check_stmt_fn, verify_job_fn = self._resolve_handlers()

        def renew_loop() -> None:
            interval = max(10.0, self.lease_seconds / 4.5)
            while not done.wait(interval):
                try:
                    self.client.call(
                        "POST",
                        f"/api/v1/worker/jobs/{job_id}/renew",
                        body={
                            "lease_token": lease_token,
                            "stage": f"elastic-ci:{kind}",
                            "lease_seconds": self.lease_seconds,
                        },
                    )
                except Exception as exc:
                    LOG.warning("[%s] lease renew failed for %s: %s", self.worker_id, job_id, exc)

        threading.Thread(target=renew_loop, daemon=True).start()
        _write_local_status(self.worker_id, self.slots, self._busy_count())
        bundle_files: dict[str, Any] | None = None
        try:
            LOG.info("[%s] start job=%s kind=%s target=%s", self.worker_id, job_id, kind, job.get("target_id"))
            proof_base = self.proof_base.resolve(strict=True)
            snapshot = self.overlay.sync()
            if kind == "check_statement":
                result = check_stmt_fn(
                    job,
                    proof_base=proof_base,
                    toolchain=self.toolchain,
                    overlay_snapshot=snapshot,
                    docker_runtime=self.docker_runtime,
                    timeout=self.statement_timeout,
                )
            else:
                bundle = self.client.call(
                    "GET",
                    f"/api/v1/worker/jobs/{job_id}/payload",
                    extra_headers={"X-Goldbach-Lease": lease_token},
                )
                files = bundle.get("files") or {}
                bundle_files = files
                result = verify_job_fn(
                    job,
                    files,
                    proof_base=proof_base,
                    toolchain=self.toolchain,
                    ownership_check=self.ownership_check,
                    overlay_snapshot=snapshot,
                    work_root=self.work_dir,
                    is_assembly=(kind == "assembly"),
                    use_elastic_routing=self.use_elastic_routing,
                    guard_image=self.guard_image,
                    docker_runtime=self.docker_runtime,
                )

            self.client.call(
                "POST",
                f"/api/v1/worker/jobs/{job_id}/result",
                body={"lease_token": lease_token, **result},
            )
            LOG.info(
                "[%s] done job=%s verdict=%s elapsed=%sms",
                self.worker_id, job_id, result.get("verdict"), result.get("elapsed_ms", 0),
            )
            _record_v3_telemetry(self.worker_id, job, result, bundle_files=bundle_files)
        except Exception as exc:
            LOG.exception("[%s] job %s crashed", self.worker_id, job_id)
            try:
                self.client.call(
                    "POST",
                    f"/api/v1/worker/jobs/{job_id}/result",
                    body={"lease_token": lease_token, "verdict": "error", "diagnostic": str(exc)},
                )
            except Exception:
                pass
            _record_v3_telemetry(self.worker_id, job, {"verdict": "error", "diagnostic": str(exc), "elapsed_ms": 0}, bundle_files=bundle_files)
        finally:
            done.set()
            with self._busy_lock:
                self._busy = max(0, self._busy - 1)
            _write_local_status(self.worker_id, self.slots, self._busy_count())

    def run_once(self) -> bool:
        res = self.client.call(
            "POST",
            "/api/v1/worker/lease",
            body={
                "worker_id": self.worker_id,
                "capabilities": self.capabilities,
                "lease_seconds": self.lease_seconds,
            },
        )
        job = res.get("job")
        if not job:
            return False
        with self._busy_lock:
            self._busy += 1
        self._execute_job(job)
        return True

    def serve_forever(self) -> None:
        threading.Thread(target=self._heartbeat_loop, daemon=True).start()
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.slots) as pool:
            while not self._stop.is_set():
                if self._busy_count() >= self.slots:
                    self._stop.wait(0.5)
                    continue
                try:
                    res = self.client.call(
                        "POST",
                        "/api/v1/worker/lease",
                        body={
                            "worker_id": self.worker_id,
                            "capabilities": self.capabilities,
                            "lease_seconds": self.lease_seconds,
                        },
                    )
                    job = res.get("job")
                except Exception as exc:
                    LOG.warning("[%s] lease poll error: %s", self.worker_id, exc)
                    self._stop.wait(min(10.0, self.poll_interval * 2))
                    continue
                if not job:
                    self._stop.wait(self.poll_interval)
                    continue
                with self._busy_lock:
                    self._busy += 1
                pool.submit(self._execute_job, job)

    def stop(self) -> None:
        self._stop.set()


def load_token(token_arg: str, token_file_arg: str) -> str:
    if token_arg.strip():
        return token_arg.strip()
    if token_file_arg.strip():
        return Path(token_file_arg).read_text(encoding="utf-8").strip()
    return ""


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default=os.environ.get("GOLDBACH_CONTROL_PLANE_URL", ""))
    parser.add_argument("--token", default=os.environ.get("GOLDBACH_CONTROL_PLANE_TOKEN", ""))
    parser.add_argument("--token-file", default=os.environ.get("GOLDBACH_CONTROL_PLANE_TOKEN_FILE", ""))
    parser.add_argument("--worker-id", default=os.environ.get("GOLDBACH_WORKER_ID", f"elastic-ci-{socket.gethostname()}"))
    parser.add_argument("--capabilities", default=os.environ.get("GOLDBACH_WORKER_CAPABILITIES", "standard,statement"))
    parser.add_argument("--slots", type=int, default=int(os.environ.get("GOLDBACH_WORKER_SLOTS", "2")))
    parser.add_argument("--poll-interval", type=float, default=float(os.environ.get("GOLDBACH_POLL_INTERVAL", "2.0")))
    parser.add_argument("--proof-base", default=os.environ.get("GOLDBACH_TRUSTED_BASE", "/opt/goldbach-ci/proof-bases/current"))
    parser.add_argument("--toolchain", default=os.environ.get("GOLDBACH_TOOLCHAIN", "/opt/goldbach-ci/toolchains/lean-4.36.0"))
    parser.add_argument("--ownership-check", default=os.environ.get("GOLDBACH_OWNERSHIP_CHECK", "/opt/goldbach-ci/controller/build-ownership.sh"))
    parser.add_argument("--overlay-dir", default=os.environ.get("GOLDBACH_CONTROL_PLANE_OVERLAY_DIR", "/var/lib/goldbach-ci-control-plane/overlay"))
    parser.add_argument("--work-dir", default=os.environ.get("GOLDBACH_CONTROL_PLANE_WORK_DIR", ""))
    parser.add_argument("--docker-runtime", default=os.environ.get("GOLDBACH_CONTROL_PLANE_DOCKER_RUNTIME", "runsc"))
    parser.add_argument("--guard-image", default=os.environ.get("GOLDBACH_GUARD_IMAGE", "goldbach-site-agent:site-check"))
    parser.add_argument("--statement-timeout", type=int, default=int(os.environ.get("GOLDBACH_STATEMENT_TIMEOUT", "35")))
    parser.add_argument(
        "--elastic-routing",
        action="store_true",
        default=os.environ.get("GOLDBACH_CONTROL_PLANE_ELASTIC_ROUTING", "").strip().lower() in ("1", "true", "yes"),
    )
    parser.add_argument("--once", action="store_true", help="Claim and process at most one job, then exit")
    args = parser.parse_args()

    token = load_token(args.token, args.token_file)
    if not args.server or not token:
        parser.error("--server (GOLDBACH_CONTROL_PLANE_URL) and --token/--token-file are required")

    os.umask(0o022)
    caps = [c.strip() for c in args.capabilities.split(",") if c.strip()]
    ingress = ControlPlaneIngress(
        client=ControlPlaneClient(args.server, token),
        worker_id=args.worker_id,
        capabilities=caps,
        slots=args.slots,
        proof_base=Path(args.proof_base),
        toolchain=Path(args.toolchain),
        ownership_check=Path(args.ownership_check),
        overlay_dir=Path(args.overlay_dir),
        work_dir=Path(args.work_dir) if args.work_dir.strip() else None,
        poll_interval=args.poll_interval,
        use_elastic_routing=args.elastic_routing,
        docker_runtime=args.docker_runtime,
        guard_image=args.guard_image,
        statement_timeout=args.statement_timeout,
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        ingress.stop()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    if args.once:
        ingress.send_heartbeat()
        ingress.run_once()
        return 0

    ingress.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
