#!/usr/bin/env python3
"""Goldbach v3 standalone Pull-mode worker daemon (zero Jenkins, zero SSH tunnels).

Key guarantees:
- Authenticates every payload/renew/result call with both worker Bearer token and active lease_token.
- Verifies SHA-256 of every synced verified proof before publishing an immutable snapshot directory.
- Never advances `_known_verified_sha` if any proof download fails or mismatches digest.
- Each running job reads from an immutable overlay snapshot directory so parallel slots never race.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from .engines import DEFAULT_GUARD_IMAGE, DEFAULT_SANDBOX_IMAGE, LeckEngine, MockEngine, VerificationEngine


class WorkerHttpClient:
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
            "User-Agent": "gb-worker/3.0",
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
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


class WorkerDaemon:
    def __init__(
        self,
        *,
        client: WorkerHttpClient,
        engine: VerificationEngine,
        worker_id: str,
        capabilities: list[str],
        slots: int,
        overlay_dir: Path,
        poll_interval: float = 2.0,
        heartbeat_interval: float = 30.0,
    ):
        self.client = client
        self.engine = engine
        self.worker_id = worker_id
        self.capabilities = capabilities
        self.slots = max(1, slots)
        self.overlay_dir = overlay_dir.resolve()
        self.blobs_dir = self.overlay_dir / "blobs"
        self.snapshots_dir = self.overlay_dir / "snapshots"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval

        self._stop = threading.Event()
        self._busy_lock = threading.Lock()
        self._busy = 0
        self._sync_lock = threading.Lock()
        self._known_verified_sha = ""
        self._active_snapshot: Path = self.snapshots_dir / "empty"
        self._active_snapshot.mkdir(parents=True, exist_ok=True)

    def _busy_count(self) -> int:
        with self._busy_lock:
            return self._busy

    def sync_proof_overlay(self) -> Path:
        """Atomically pull & SHA-256-verify proofs into an immutable per-version snapshot directory.

        If ANY module fails to download or fails SHA-256 verification, `_known_verified_sha` is
        NOT advanced so the next call retries, and the previous complete snapshot remains active.
        """
        with self._sync_lock:
            try:
                res = self.client.call(
                    "GET",
                    "/api/v1/worker/proofs/sync",
                    params={"known_sha": self._known_verified_sha} if self._known_verified_sha else None,
                )
            except (OSError, HTTPError, URLError) as exc:
                print(f"[worker:{self.worker_id}] proof sync warning: {exc}", flush=True)
                return self._active_snapshot

            if res.get("up_to_date"):
                return self._active_snapshot

            remote_sha = str(res.get("sha256", "")).strip()
            remote_mods: dict[str, str] = res.get("modules") or {}
            if not remote_sha:
                return self._active_snapshot

            # Download any missing content-addressed blobs and strictly verify SHA-256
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
                        print(
                            f"[worker:{self.worker_id}] SHA-256 mismatch for {mod}: expected={expected_sha} actual={actual_sha}",
                            flush=True,
                        )
                        had_error = True
                        continue
                    tmp_fd, tmp_name = tempfile.mkstemp(dir=self.blobs_dir, prefix=".blob-")
                    try:
                        with os.fdopen(tmp_fd, "wb") as f:
                            f.write(raw)
                        os.replace(tmp_name, blob_path)
                    finally:
                        Path(tmp_name).unlink(missing_ok=True)
                    mod_relpaths[mod] = headers.get("X-Goldbach-File") or rel
                except Exception as exc:
                    print(f"[worker:{self.worker_id}] failed to fetch proof {mod}: {exc}", flush=True)
                    had_error = True

            if had_error:
                # Do NOT advance _known_verified_sha or publish a partial snapshot
                return self._active_snapshot

            # Materialize immutable snapshot directory for this exact remote_sha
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

            self._active_snapshot = snap_dir
            self._known_verified_sha = remote_sha
            # Prune old snapshots (keep 4 newest, excluding active)
            existing = sorted(
                (p for p in self.snapshots_dir.iterdir() if p.is_dir() and not p.name.startswith(".") and p != snap_dir and p.name != "empty"),
                key=lambda p: p.stat().st_mtime_ns,
                reverse=True,
            )
            for old in existing[4:]:
                shutil.rmtree(old, ignore_errors=True)
            return self._active_snapshot

    def send_heartbeat(self) -> None:
        try:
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
                    "base_revision": self.engine.base_revision(),
                    "meta": {"engine": self.engine.name, "host": socket.gethostname()},
                },
            )
        except Exception as exc:
            print(f"[worker:{self.worker_id}] heartbeat error: {exc}", flush=True)

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            self.send_heartbeat()
            self._stop.wait(self.heartbeat_interval)

    def _execute_job(self, job: dict[str, Any]) -> None:
        job_id = job["job_id"]
        kind = job["kind"]
        lease_token = job["lease_token"]
        done = threading.Event()

        def renew_loop() -> None:
            while not done.wait(40.0):
                try:
                    self.client.call(
                        "POST",
                        f"/api/v1/worker/jobs/{job_id}/renew",
                        body={"lease_token": lease_token, "stage": f"{self.engine.name}:{kind}", "lease_seconds": 180},
                    )
                except Exception as exc:
                    print(f"[worker:{self.worker_id}] renew failed for {job_id}: {exc}", flush=True)

        renewer = threading.Thread(target=renew_loop, daemon=True)
        renewer.start()
        try:
            print(f"[worker:{self.worker_id}] start job={job_id} kind={kind} target={job['target_id']}", flush=True)
            if kind == "check_statement":
                result = self.engine.run_check_statement(job, self.sync_proof_overlay)
            else:
                bundle = self.client.call(
                    "GET",
                    f"/api/v1/worker/jobs/{job_id}/payload",
                    extra_headers={"X-Goldbach-Lease": lease_token},
                )
                files = bundle.get("files") or {}
                if kind == "assembly":
                    result = self.engine.run_assembly(job, files, self.sync_proof_overlay)
                else:
                    result = self.engine.run_verify(job, files, self.sync_proof_overlay)

            self.client.call(
                "POST",
                f"/api/v1/worker/jobs/{job_id}/result",
                body={"lease_token": lease_token, **result},
            )
            print(
                f"[worker:{self.worker_id}] done  job={job_id} verdict={result.get('verdict')} "
                f"elapsed={result.get('elapsed_ms', 0)}ms",
                flush=True,
            )
        except Exception as exc:
            print(f"[worker:{self.worker_id}] job {job_id} crashed: {exc}", flush=True)
            try:
                self.client.call(
                    "POST",
                    f"/api/v1/worker/jobs/{job_id}/result",
                    body={"lease_token": lease_token, "verdict": "error", "diagnostic": str(exc)},
                )
            except Exception:
                pass
        finally:
            done.set()
            with self._busy_lock:
                self._busy = max(0, self._busy - 1)

    def run_once(self) -> bool:
        res = self.client.call(
            "POST",
            "/api/v1/worker/lease",
            body={"worker_id": self.worker_id, "capabilities": self.capabilities, "lease_seconds": 180},
        )
        job = res.get("job")
        if not job:
            return False
        with self._busy_lock:
            self._busy += 1
        self._execute_job(job)
        return True

    def serve_forever(self) -> None:
        hb = threading.Thread(target=self._heartbeat_loop, daemon=True)
        hb.start()
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.slots) as pool:
            while not self._stop.is_set():
                if self._busy_count() >= self.slots:
                    self._stop.wait(0.5)
                    continue
                try:
                    res = self.client.call(
                        "POST",
                        "/api/v1/worker/lease",
                        body={"worker_id": self.worker_id, "capabilities": self.capabilities, "lease_seconds": 180},
                    )
                    job = res.get("job")
                except Exception as exc:
                    print(f"[worker:{self.worker_id}] lease poll error: {exc}", flush=True)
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


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Goldbach v3 pull-mode verification worker")
    p.add_argument("--url", default=os.environ.get("GB_URL", "https://www.goldbach.tech"))
    p.add_argument("--token", default=os.environ.get("GB_WORKER_TOKEN", ""))
    p.add_argument("--name", default=os.environ.get("GB_WORKER_ID", socket.gethostname()))
    p.add_argument("--capabilities", default=os.environ.get("GB_WORKER_CAPABILITIES", "standard,statement"))
    p.add_argument("--slots", type=int, default=int(os.environ.get("GB_WORKER_SLOTS", "4")))
    p.add_argument("--engine", choices=["leck", "mock"], default=os.environ.get("GB_WORKER_ENGINE", "leck"))
    p.add_argument("--overlay-dir", default=os.environ.get("GB_OVERLAY_DIR", "/var/lib/gb-worker/proof-overlay"))
    p.add_argument("--poll-interval", type=float, default=2.0)
    p.add_argument("--proof-base", default=os.environ.get("GOLDBACH_TRUSTED_BASE", "/opt/goldbach-ci/proof-bases/current"))
    p.add_argument("--toolchain", default=os.environ.get("GB_TOOLCHAIN", "/opt/goldbach-ci/toolchains/lean-4.36.0"))
    p.add_argument("--controller-dir", default=os.environ.get("GB_CONTROLLER_DIR", "/opt/goldbach-ci/controller"))
    p.add_argument("--ownership-check", default=os.environ.get("GB_OWNERSHIP_CHECK", "/opt/goldbach-ci/controller/build-ownership.sh"))
    p.add_argument("--sandbox-image", default=os.environ.get("GB_SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE))
    p.add_argument("--guard-image", default=os.environ.get("GB_GUARD_IMAGE", DEFAULT_GUARD_IMAGE))
    args = p.parse_args(argv)

    if not args.token:
        raise SystemExit("--token or GB_WORKER_TOKEN is required")

    if args.engine == "mock":
        engine: VerificationEngine = MockEngine()
    else:
        engine = LeckEngine(
            proof_base=Path(args.proof_base),
            toolchain=Path(args.toolchain),
            controller_dir=Path(args.controller_dir),
            ownership_check=Path(args.ownership_check),
            sandbox_image=args.sandbox_image,
            guard_image=args.guard_image,
        )

    caps = [c.strip() for c in args.capabilities.split(",") if c.strip()]
    daemon = WorkerDaemon(
        client=WorkerHttpClient(args.url, args.token),
        engine=engine,
        worker_id=args.name,
        capabilities=caps,
        slots=args.slots,
        overlay_dir=Path(args.overlay_dir),
        poll_interval=args.poll_interval,
    )

    def _sig(_signum: int, _frame: Any) -> None:
        print(f"[worker:{args.name}] shutting down...", flush=True)
        daemon.stop()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    print(f"gb-worker '{args.name}' starting (url={args.url}, engine={engine.name}, slots={args.slots}, caps={caps})", flush=True)
    daemon.serve_forever()


if __name__ == "__main__":
    main()
