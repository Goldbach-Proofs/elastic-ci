"""Host and per-worker CPU, memory, and disk telemetry helpers."""

from __future__ import annotations

import os
import shutil
import socket
from dataclasses import dataclass
from pathlib import Path

import psutil

from .sandbox import _slice_cgroup_dir

_SELF_PROC = psutil.Process(os.getpid())
# Prime psutil CPU counter so the first real heartbeat doesn't always return 0.0
try:
    _SELF_PROC.cpu_percent(interval=None)
except psutil.Error:
    pass


@dataclass(frozen=True)
class HostTelemetry:
    hostname: str
    cpu_cores: int
    cpu_pct: float
    mem_used_mb: int
    mem_total_mb: int
    disk_free_gb: float
    zram_used_mb: float = 0.0
    zram_total_mb: float = 0.0
    zram_phys_mb: float = 0.0
    zram_compr_ratio: float | None = None
    slice_mem_used_mb: float = 0.0
    slice_mem_max_mb: float = 0.0


@dataclass(frozen=True)
class ProcessTelemetry:
    cpu_cores: float
    mem_mb: float


def _sample_zram_sysfs() -> tuple[float, float, float, float | None]:
    """Read active Linux ZRAM block devices from /sys/block/zram* with zero subprocess overhead.

    Returns `(orig_used_mb, disk_total_mb, phys_mem_used_mb, compr_ratio)` where `phys_mem_used_mb`
    is `mm_stat` field 3 (`mem_used_total`: real physical RAM allocated by zram, matching `zramctl TOTAL`).
    """
    sys_block = Path("/sys/block")
    if not sys_block.is_dir():
        return 0.0, 0.0, 0.0, None
    total_disk_bytes = 0
    total_orig_bytes = 0
    total_compr_bytes = 0
    total_phys_bytes = 0
    try:
        entries = sorted(sys_block.glob("zram*"))
    except OSError:
        return 0.0, 0.0, 0.0, None
    for dev in entries:
        try:
            disksize = int((dev / "disksize").read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            continue
        if disksize <= 0:
            continue
        total_disk_bytes += disksize
        try:
            parts = (dev / "mm_stat").read_text(encoding="ascii").split()
            if len(parts) >= 2:
                total_orig_bytes += int(parts[0])
                total_compr_bytes += int(parts[1])
                total_phys_bytes += int(parts[2]) if len(parts) >= 3 else int(parts[1])
        except (OSError, ValueError):
            pass
    if total_disk_bytes <= 0:
        return 0.0, 0.0, 0.0, None
    used_mb = round(total_orig_bytes / (1024 * 1024), 1)
    total_mb = round(total_disk_bytes / (1024 * 1024), 1)
    phys_mb = round(total_phys_bytes / (1024 * 1024), 1)
    ratio = round(total_orig_bytes / total_compr_bytes, 2) if (total_orig_bytes >= 1048576 and total_compr_bytes > 0) else None
    return used_mb, total_mb, phys_mb, ratio


def _sample_slice_memory(sandbox_slice: str) -> tuple[float, float]:
    """Read cgroup v2 memory.current and memory.max for the configured worker guardrail slice."""
    if not sandbox_slice.strip():
        return 0.0, 0.0
    cg = _slice_cgroup_dir(sandbox_slice)
    if not cg.is_dir():
        return 0.0, 0.0
    cur_mb = 0.0
    max_mb = 0.0
    try:
        cur_bytes = int((cg / "memory.current").read_text(encoding="ascii").strip())
        cur_mb = round(cur_bytes / (1024 * 1024), 1)
    except (OSError, ValueError):
        pass
    try:
        raw_max = (cg / "memory.max").read_text(encoding="ascii").strip()
        if raw_max.isdigit():
            max_mb = round(int(raw_max) / (1024 * 1024), 1)
    except (OSError, ValueError):
        pass
    return cur_mb, max_mb


def sample_host_telemetry(disk_path: Path, *, sandbox_slice: str = "") -> HostTelemetry:
    vm = psutil.virtual_memory()
    probe = disk_path if disk_path.exists() else disk_path.parent
    try:
        du = shutil.disk_usage(probe)
        free_gb = round(du.free / (1024**3), 2)
    except OSError:
        free_gb = 0.0
    zram_used_mb, zram_total_mb, zram_phys_mb, zram_compr_ratio = _sample_zram_sysfs()
    slice_mem_used_mb, slice_mem_max_mb = _sample_slice_memory(sandbox_slice)
    return HostTelemetry(
        hostname=socket.gethostname().split(".")[0] or "unknown",
        cpu_cores=os.cpu_count() or 1,
        cpu_pct=round(psutil.cpu_percent(interval=None), 1),
        mem_used_mb=int(vm.used // (1024 * 1024)),
        mem_total_mb=int(vm.total // (1024 * 1024)),
        disk_free_gb=free_gb,
        zram_used_mb=zram_used_mb,
        zram_total_mb=zram_total_mb,
        zram_phys_mb=zram_phys_mb,
        zram_compr_ratio=zram_compr_ratio,
        slice_mem_used_mb=slice_mem_used_mb,
        slice_mem_max_mb=slice_mem_max_mb,
    )


def sample_self_process_telemetry() -> ProcessTelemetry:
    """Measure only this Worker daemon process (excluding ephemeral sandboxes)."""
    try:
        cpu_pct = _SELF_PROC.cpu_percent(interval=None)
        rss_bytes = _SELF_PROC.memory_info().rss
    except psutil.Error:
        return ProcessTelemetry(cpu_cores=0.0, mem_mb=0.0)
    return ProcessTelemetry(
        cpu_cores=round(max(0.0, cpu_pct / 100.0), 2),
        mem_mb=round(rss_bytes / (1024 * 1024), 1),
    )
