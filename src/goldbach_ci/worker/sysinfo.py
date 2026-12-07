"""Host and per-worker CPU, memory, and disk telemetry helpers."""

from __future__ import annotations

import os
import shutil
import socket
from dataclasses import dataclass
from pathlib import Path

import psutil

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


@dataclass(frozen=True)
class ProcessTelemetry:
    cpu_cores: float
    mem_mb: float


def sample_host_telemetry(disk_path: Path) -> HostTelemetry:
    vm = psutil.virtual_memory()
    probe = disk_path if disk_path.exists() else disk_path.parent
    try:
        du = shutil.disk_usage(probe)
        free_gb = round(du.free / (1024**3), 2)
    except OSError:
        free_gb = 0.0
    return HostTelemetry(
        hostname=socket.gethostname().split(".")[0] or "unknown",
        cpu_cores=os.cpu_count() or 1,
        cpu_pct=round(psutil.cpu_percent(interval=None), 1),
        mem_used_mb=int(vm.used // (1024 * 1024)),
        mem_total_mb=int(vm.total // (1024 * 1024)),
        disk_free_gb=free_gb,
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
