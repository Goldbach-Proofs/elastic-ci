"""Host and per-worker CPU, memory, and disk/storage telemetry helpers."""

from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import psutil

from .sandbox import _slice_cgroup_dir

_GIB = 1024**3
_LARGE_CACHE_THRESHOLD_BYTES = 50 * 1024 * 1024
_STORAGE_TELEMETRY_TTL_S = 60.0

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
    disk_total_gb: float = 0.0
    disk_used_gb: float = 0.0
    disk_min_free_gb: float = 0.0
    cache_total_gb: float = 0.0
    cache_max_gb: float = 0.0
    cache_low_gb: float = 0.0
    cache_small_gb: float = 0.0
    cache_small_files: int = 0
    cache_large_gb: float = 0.0
    cache_large_files: int = 0
    cache_ephemeral_gb: float = 0.0
    work_used_gb: float = 0.0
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
    """Read cgroup v2 Working Set memory (memory.current - inactive_file) and memory.max."""
    if not sandbox_slice.strip():
        return 0.0, 0.0
    cg = _slice_cgroup_dir(sandbox_slice)
    if not cg.is_dir():
        return 0.0, 0.0
    cur_mb = 0.0
    max_mb = 0.0
    try:
        cur_bytes = int((cg / "memory.current").read_text(encoding="ascii").strip())
        inactive_file = 0
        try:
            for line in (cg / "memory.stat").read_text(encoding="ascii").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "inactive_file" and parts[1].isdigit():
                    inactive_file = int(parts[1])
                    break
        except OSError:
            pass
        cur_mb = round(max(0, cur_bytes - inactive_file) / (1024 * 1024), 1)
    except (OSError, ValueError):
        pass
    try:
        raw_max = (cg / "memory.max").read_text(encoding="ascii").strip()
        if raw_max.isdigit():
            max_mb = round(int(raw_max) / (1024 * 1024), 1)
    except (OSError, ValueError):
        pass
    return cur_mb, max_mb


def _dir_size_bytes(root: Path, *, exclude_hardlinks: bool = False) -> int:
    """Fast recursive directory size scan using `os.scandir` (tolerates concurrent deletes)."""
    if not root.is_dir():
        return 0
    total = 0
    stack = [str(root)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            # On Windows, DirEntry.stat() uses FindNextFile metadata with st_nlink=0;
                            # call os.lstat() when we need true hardlink counts on nt.
                            st = (
                                os.lstat(entry.path)
                                if (exclude_hardlinks and os.name == "nt")
                                else entry.stat(follow_symlinks=False)
                            )
                            if exclude_hardlinks and st.st_nlink > 1:
                                continue
                            total += st.st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def sample_storage_breakdown(
    cache_dir: Path | None,
    work_dir: Path,
    *,
    ttl_s: float = _STORAGE_TELEMETRY_TTL_S,
) -> dict[str, float | int]:
    """Compute host-local cache (<50MB vs >=50MB + ephemeral) and net `work/` usage with 60s shared cache.

    Persists a tiny JSON snapshot at `cache_dir/.storage_telemetry.json` so multiple co-located
    workers share a single `scandir` pass per minute instead of scanning concurrently.
    """
    now = time.time()
    snap_path = (cache_dir / ".storage_telemetry.json") if (cache_dir is not None and cache_dir.is_dir()) else None
    if snap_path is not None and ttl_s > 0:
        try:
            st = snap_path.stat()
            if (now - st.st_mtime) < ttl_s:
                cached = json.loads(snap_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and "cache_total_gb" in cached:
                    return cached
        except (OSError, ValueError):
            pass

    small_bytes = 0
    small_files = 0
    large_bytes = 0
    large_files = 0
    ephemeral_bytes = 0

    if cache_dir is not None and cache_dir.is_dir():
        for d in (cache_dir / "olean", cache_dir / "leck" / "objects", cache_dir / "leck" / "records"):
            if not d.is_dir():
                continue
            try:
                with os.scandir(d) as it:
                    for entry in it:
                        if entry.name.startswith("."):
                            continue
                        try:
                            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                                continue
                            sz = entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
                        if sz >= _LARGE_CACHE_THRESHOLD_BYTES:
                            large_bytes += sz
                            large_files += 1
                        else:
                            small_bytes += sz
                            small_files += 1
            except OSError:
                continue

        for ed in (
            cache_dir / "leck" / "queries",
            cache_dir / "leck" / "staging",
            cache_dir / "leck" / "locks",
            cache_dir / "leck" / "installed",
        ):
            ephemeral_bytes += _dir_size_bytes(ed)

    # Exclude hardlinked files (st_nlink > 1) in work_dir since they are already counted in cache/olean
    work_bytes = _dir_size_bytes(work_dir, exclude_hardlinks=True)
    cache_total_bytes = small_bytes + large_bytes + ephemeral_bytes

    result: dict[str, float | int] = {
        "cache_total_gb": round(cache_total_bytes / _GIB, 2),
        "cache_small_gb": round(small_bytes / _GIB, 2),
        "cache_small_files": small_files,
        "cache_large_gb": round(large_bytes / _GIB, 2),
        "cache_large_files": large_files,
        "cache_ephemeral_gb": round(ephemeral_bytes / _GIB, 2),
        "work_used_gb": round(work_bytes / _GIB, 2),
    }

    if snap_path is not None:
        try:
            fd, tmp_name = tempfile.mkstemp(dir=snap_path.parent, prefix=".storage-telem-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(result, fh, separators=(",", ":"))
                if os.name == "posix":
                    os.chmod(tmp_name, 0o644)
                os.replace(tmp_name, snap_path)
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
        except OSError:
            pass

    return result


def sample_host_telemetry(
    disk_path: Path,
    *,
    sandbox_slice: str = "",
    cache_dir: Path | None = None,
    cache_max_gb: float = 0.0,
    cache_low_ratio: float = 0.85,
    disk_min_free_gb: float = 0.0,
) -> HostTelemetry:
    vm = psutil.virtual_memory()
    probe = disk_path if disk_path.exists() else disk_path.parent
    try:
        du = shutil.disk_usage(probe)
        total_gb = round(du.total / _GIB, 2)
        used_gb = round(du.used / _GIB, 2)
        free_gb = round(du.free / _GIB, 2)
    except OSError:
        total_gb = 0.0
        used_gb = 0.0
        free_gb = 0.0
    storage = sample_storage_breakdown(cache_dir, disk_path) if cache_dir is not None else {}
    zram_used_mb, zram_total_mb, zram_phys_mb, zram_compr_ratio = _sample_zram_sysfs()
    slice_mem_used_mb, slice_mem_max_mb = _sample_slice_memory(sandbox_slice)
    c_max = round(max(0.0, float(cache_max_gb)), 1)
    c_low = round(c_max * min(0.98, max(0.5, float(cache_low_ratio))), 1) if c_max > 0 else 0.0
    return HostTelemetry(
        hostname=socket.gethostname().split(".")[0] or "unknown",
        cpu_cores=os.cpu_count() or 1,
        cpu_pct=round(psutil.cpu_percent(interval=None), 1),
        mem_used_mb=int(vm.used // (1024 * 1024)),
        mem_total_mb=int(vm.total // (1024 * 1024)),
        disk_free_gb=free_gb,
        disk_total_gb=total_gb,
        disk_used_gb=used_gb,
        disk_min_free_gb=round(max(0.0, float(disk_min_free_gb)), 1),
        cache_total_gb=float(storage.get("cache_total_gb", 0.0)),
        cache_max_gb=c_max,
        cache_low_gb=c_low,
        cache_small_gb=float(storage.get("cache_small_gb", 0.0)),
        cache_small_files=int(storage.get("cache_small_files", 0)),
        cache_large_gb=float(storage.get("cache_large_gb", 0.0)),
        cache_large_files=int(storage.get("cache_large_files", 0)),
        cache_ephemeral_gb=float(storage.get("cache_ephemeral_gb", 0.0)),
        work_used_gb=float(storage.get("work_used_gb", 0.0)),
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
