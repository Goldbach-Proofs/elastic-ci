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
    "RUST_MIN_STACK",
    "TMPDIR",
    "HOME",
)

# 128 MiB stack ceiling (lazily demand-paged on Linux: untouched pages cost 0 RSS)
DEFAULT_STACK_LIMIT_BYTES = 128 * 1024 * 1024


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


@dataclass
class _LiveSandboxStats:
    cpu_cores: float = 0.0
    cur_mem_bytes: int = 0
    peak_mem_bytes: int = 0


class SandboxRunner:
    """Runs lean / leck inside a per-command cgroup v2 transient service (systemd-run) or subprocess."""

    def __init__(
        self,
        *,
        mode: Literal["systemd", "subprocess"] = "systemd",
        sandbox_user: str = "goldbach-sandbox",
        sandbox_slice: str = "",
        sandbox_swap_mb: int = 0,
    ) -> None:
        self.mode = mode
        self.sandbox_user = sandbox_user
        self.sandbox_slice = sandbox_slice.strip()
        self.sandbox_swap_mb = max(0, int(sandbox_swap_mb))
        self._active_sandboxes: dict[str, _LiveSandboxStats] = {}

    def get_live_usage(self) -> tuple[float, float, float, int]:
        """Return (live_cpu_cores, live_mem_mb, peak_mem_mb, active_count) across all running sandboxes."""
        if not self._active_sandboxes:
            return 0.0, 0.0, 0.0, 0
        items = list(self._active_sandboxes.values())
        cpu_cores = round(sum(s.cpu_cores for s in items), 2)
        cur_mb = round(sum(s.cur_mem_bytes for s in items) / (1024 * 1024), 1)
        peak_mb = round(sum(s.peak_mem_bytes for s in items) / (1024 * 1024), 1)
        return cpu_cores, cur_mb, peak_mb, len(items)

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
        swap_prop = f"--property=MemorySwapMax={self.sandbox_swap_mb}M" if self.sandbox_swap_mb > 0 else "--property=MemorySwapMax=0"
        wrapped = [
            "systemd-run",
            f"--unit={unit}",
            "--pipe",
            "--wait",
            "--collect",
            "--quiet",
            f"--working-directory={cwd}",
            "--property=CPUAccounting=yes",
            "--property=MemoryAccounting=yes",
            f"--property=CPUQuota={cpu_quota}%",
            f"--property=MemoryMax={mem_mb}M",
            swap_prop,
            "--property=TasksMax=4096",
            f"--property=LimitFSIZE={fsize_bytes}",
            f"--property=LimitSTACK={DEFAULT_STACK_LIMIT_BYTES}",
            "--property=LimitCORE=0",
            "--property=PrivateNetwork=yes",
            "--property=PrivateTmp=yes",
            "--property=ProtectSystem=strict",
            "--property=NoNewPrivileges=yes",
        ]
        if self.sandbox_slice:
            wrapped.insert(2, f"--slice={self.sandbox_slice}")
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
        cgroup_dir = (_slice_cgroup_dir(self.sandbox_slice or "system.slice") / f"{unit}.service") if unit else None
        run_key = unit or f"proc-{proc.pid}-{uuid.uuid4().hex[:6]}"
        live_stats = _LiveSandboxStats()
        self._active_sandboxes[run_key] = live_stats

        async def monitor_proc() -> None:
            nonlocal peak_rss_bytes, oom_detected, timed_out, cancelled
            deadline = t0 + timeout_s
            prev_cpu_us: int | None = None
            prev_cpu_ts: float | None = None
            prev_proc_cpu_s: float | None = None
            while proc.returncode is None:
                now_mono = time.monotonic()
                if cgroup_dir is not None:
                    # Read exact kernel cgroup v2 memory & CPU accounting
                    cg_peak = _read_int(cgroup_dir / "memory.peak")
                    cg_cur = _read_int(cgroup_dir / "memory.current")
                    best = max(cg_peak, cg_cur)
                    if best > peak_rss_bytes:
                        peak_rss_bytes = best
                    live_stats.cur_mem_bytes = cg_cur
                    live_stats.peak_mem_bytes = peak_rss_bytes

                    usage_us = _read_cgroup_cpu_usec(cgroup_dir / "cpu.stat")
                    if usage_us is not None:
                        if prev_cpu_us is not None and prev_cpu_ts is not None:
                            dt = now_mono - prev_cpu_ts
                            if dt > 0.01:
                                live_stats.cpu_cores = max(0.0, (usage_us - prev_cpu_us) / (dt * 1_000_000.0))
                        prev_cpu_us = usage_us
                        prev_cpu_ts = now_mono

                    if _check_cgroup_oom(cgroup_dir / "memory.events"):
                        oom_detected = True
                else:
                    try:
                        p = psutil.Process(proc.pid)
                        rss = p.memory_info().rss
                        ct = p.cpu_times()
                        cpu_s = ct.user + ct.system
                        for child in p.children(recursive=True):
                            try:
                                rss += child.memory_info().rss
                                cct = child.cpu_times()
                                cpu_s += cct.user + cct.system
                            except psutil.Error:
                                pass
                        if rss > peak_rss_bytes:
                            peak_rss_bytes = rss
                        live_stats.cur_mem_bytes = rss
                        live_stats.peak_mem_bytes = peak_rss_bytes
                        if prev_proc_cpu_s is not None and prev_cpu_ts is not None:
                            dt = now_mono - prev_cpu_ts
                            if dt > 0.01:
                                live_stats.cpu_cores = max(0.0, (cpu_s - prev_proc_cpu_s) / dt)
                        prev_proc_cpu_s = cpu_s
                        prev_cpu_ts = now_mono
                    except psutil.Error:
                        pass

                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    _terminate(proc.pid, unit)
                    return
                if now_mono >= deadline:
                    timed_out = True
                    _terminate(proc.pid, unit)
                    return
                await asyncio.sleep(0.15)

        mon = asyncio.create_task(monitor_proc())
        try:
            out_b, err_b = await proc.communicate()
        finally:
            self._active_sandboxes.pop(run_key, None)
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


def _slice_cgroup_dir(slice_name: str) -> Path:
    """Resolve systemd dash-nested slice names (e.g. goldbach-ci-workers.slice) to cgroup v2 directory."""
    clean = slice_name.strip() or "system.slice"
    base = clean[:-6] if clean.endswith(".slice") else clean
    cur = Path("/sys/fs/cgroup")
    prefix: list[str] = []
    for part in base.split("-"):
        if not part:
            continue
        prefix.append(part)
        cur = cur / f"{'-'.join(prefix)}.slice"
    return cur


def _read_int(path: Path) -> int:
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return 0


def _read_cgroup_cpu_usec(path: Path) -> int | None:
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "usage_usec":
                return int(parts[1])
    except (OSError, ValueError):
        pass
    return None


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
