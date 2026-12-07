"""Host CPU, memory, and disk telemetry helpers."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

import psutil


@dataclass(frozen=True)
class HostTelemetry:
    cpu_cores: int
    cpu_pct: float
    mem_used_mb: int
    mem_total_mb: int
    disk_free_gb: float


def sample_host_telemetry(disk_path: Path) -> HostTelemetry:
    vm = psutil.virtual_memory()
    probe = disk_path if disk_path.exists() else disk_path.parent
    try:
        du = shutil.disk_usage(probe)
        free_gb = round(du.free / (1024**3), 2)
    except OSError:
        free_gb = 0.0
    return HostTelemetry(
        cpu_cores=os.cpu_count() or 1,
        cpu_pct=round(psutil.cpu_percent(interval=None), 1),
        mem_used_mb=int(vm.used // (1024 * 1024)),
        mem_total_mb=int(vm.total // (1024 * 1024)),
        disk_free_gb=free_gb,
    )
