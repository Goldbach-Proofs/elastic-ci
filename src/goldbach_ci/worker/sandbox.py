"""Single-job sandbox execution via Linux systemd-run transient service (cgroup v2) or dev subprocess."""

from __future__ import annotations

import asyncio
import os
import platform
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import psutil

from ..shared.protocol import ResourceLimits

FORWARDED_ENV_KEYS = (
    "PATH",
    "ELAN_HOME",
    "LEAN_PATH",
    "LEAN_NUM_THREADS",
    "LECK_WORKER",
    "TMPDIR",
    "HOME",
)


@dataclass
class ExecResult:
    returncode: int
    stdout: str
    stderr: str
    wall_s: float
    peak_mem_mb: float
    timed_out: bool = False
    oom_killed: bool = False
    cancelled: bool = False


class SandboxRunner:
    """Runs lean / leck inside a per-command cgroup v2 transient service (systemd-run) or subprocess."""

    def __init__(
        self,
        *,
        mode: Literal["systemd", "subprocess"] = "systemd",
        sandbox_user: str = "goldbach-sandbox",
    ) -> None:
        self.mode = mode
        self.sandbox_user = sandbox_user

    def build_command(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        limits: ResourceLimits,
        readonly_paths: list[Path],
        readwrite_paths: list[Path],
        unit_name: str | None = None,
        cpus_override: float | None = None,
        memory_mb_override: int | None = None,
    ) -> tuple[list[str], str | None]:
        if self.mode != "systemd" or platform.system() != "Linux":
            return cmd, None
        unit = unit_name or f"gbci-job-{uuid.uuid4().hex[:12]}"
        cpus = cpus_override if cpus_override is not None else limits.cpus
        mem_mb = max(256, int(memory_mb_override)) if memory_mb_override is not None else limits.memory_mb
        cpu_quota = max(25, int(cpus * 100))
        fsize_bytes = limits.fsize_mb * 1024 * 1024
        wrapped = [
            "systemd-run",
            f"--unit={unit}",
            "--pipe",
            "--wait",
            "--collect",
            "--quiet",
            f"--working-directory={cwd}",
            "--property=MemoryAccounting=yes",
            f"--property=CPUQuota={cpu_quota}%",
            f"--property=MemoryMax={mem_mb}M",
            "--property=MemorySwapMax=0",
            "--property=TasksMax=256",
            f"--property=LimitFSIZE={fsize_bytes}",
            "--property=PrivateNetwork=yes",
            "--property=PrivateTmp=yes",
            "--property=ProtectSystem=strict",
            "--property=NoNewPrivileges=yes",
        ]
        if self.sandbox_user:
            wrapped.append(f"--uid={self.sandbox_user}")
        for key in FORWARDED_ENV_KEYS:
            val = env.get(key)
            if val:
                wrapped.append(f"--setenv={key}={val}")
        seen_ro: set[str] = set()
        for ro in readonly_paths:
            s = str(ro)
            if ro.exists() and s not in seen_ro:
                seen_ro.add(s)
                wrapped.append(f"--property=ReadOnlyPaths={s}")
        seen_rw: set[str] = set()
        for rw in readwrite_paths:
            s = str(rw)
            if s not in seen_rw:
                seen_rw.add(s)
                wrapped.append(f"--property=ReadWritePaths={s}")
        wrapped.append("--")
        wrapped.extend(cmd)
        return wrapped, unit

    async def run(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        limits: ResourceLimits,
        timeout_s: float,
        readonly_paths: list[Path] | None = None,
        readwrite_paths: list[Path] | None = None,
        cancel_event: asyncio.Event | None = None,
        cpus_override: float | None = None,
        memory_mb_override: int | None = None,
    ) -> ExecResult:
        full_cmd, unit = self.build_command(
            cmd,
            cwd=cwd,
            env=env,
            limits=limits,
            readonly_paths=readonly_paths or [],
            readwrite_paths=readwrite_paths or [cwd],
            cpus_override=cpus_override,
            memory_mb_override=memory_mb_override,
        )
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *full_cmd,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        peak_rss_bytes = 0
        oom_detected = False
        timed_out = False
        cancelled = False
        cgroup_dir = Path(f"/sys/fs/cgroup/system.slice/{unit}.service") if unit else None

        async def monitor_proc() -> None:
            nonlocal peak_rss_bytes, oom_detected, timed_out, cancelled
            deadline = t0 + timeout_s
            while proc.returncode is None:
                if cgroup_dir is not None:
                    # Read exact kernel cgroup v2 peak memory & OOM event counter
                    cg_peak = _read_int(cgroup_dir / "memory.peak")
                    cg_cur = _read_int(cgroup_dir / "memory.current")
                    best = max(cg_peak, cg_cur)
                    if best > peak_rss_bytes:
                        peak_rss_bytes = best
                    if _check_cgroup_oom(cgroup_dir / "memory.events"):
                        oom_detected = True
                else:
                    try:
                        p = psutil.Process(proc.pid)
                        rss = p.memory_info().rss
                        for child in p.children(recursive=True):
                            try:
                                rss += child.memory_info().rss
                            except psutil.Error:
                                pass
                        if rss > peak_rss_bytes:
                            peak_rss_bytes = rss
                    except psutil.Error:
                        pass

                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    _terminate(proc.pid, unit)
                    return
                if time.monotonic() >= deadline:
                    timed_out = True
                    _terminate(proc.pid, unit)
                    return
                await asyncio.sleep(0.15)

        mon = asyncio.create_task(monitor_proc())
        try:
            out_b, err_b = await proc.communicate()
        finally:
            mon.cancel()
            try:
                await mon
            except asyncio.CancelledError:
                pass

        rc = proc.returncode if proc.returncode is not None else -1
        wall_s = round(time.monotonic() - t0, 3)
        oom = (oom_detected or rc in (137, -9)) and not timed_out and not cancelled
        return ExecResult(
            returncode=rc,
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=err_b.decode("utf-8", errors="replace"),
            wall_s=wall_s,
            peak_mem_mb=round(peak_rss_bytes / (1024 * 1024), 2),
            timed_out=timed_out,
            oom_killed=oom,
            cancelled=cancelled,
        )


def _read_int(path: Path) -> int:
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return 0


def _check_cgroup_oom(path: Path) -> bool:
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in ("oom_kill", "oom_group_kill") and int(parts[1]) > 0:
                return True
    except (OSError, ValueError):
        pass
    return False


def _terminate(pid: int, unit: str | None) -> None:
    if unit:
        try:
            subprocess.run(
                ["systemctl", "kill", "-s", "SIGKILL", f"{unit}.service"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            pass
    try:
        parent = psutil.Process(pid)
        children = parent.children(recursive=True)
        for ch in children:
            try:
                ch.kill()
            except psutil.Error:
                pass
        parent.kill()
    except psutil.Error:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
