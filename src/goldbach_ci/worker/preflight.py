"""Worker fail-fast startup preflight check (goldbach-ci worker check)."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import httpx2
import jwt

from ..shared.config import WorkerConfig


@dataclass
class WorkerCheckItem:
    name: str
    ok: bool
    detail: str
    fatal: bool = True


async def run_worker_preflight(cfg: WorkerConfig, *, check_master: bool = True) -> list[WorkerCheckItem]:
    items: list[WorkerCheckItem] = []

    # 1. Master URL & JWT structural check
    if cfg.master_url.startswith(("http://", "https://")):
        items.append(CheckItem("CI_MASTER_URL", True, cfg.master_url))
    else:
        items.append(CheckItem("CI_MASTER_URL", False, f"invalid URL: {cfg.master_url!r}"))

    if not cfg.worker_jwt:
        items.append(CheckItem("CI_WORKER_JWT", False, "missing CI_WORKER_JWT"))
    else:
        try:
            claims = jwt.decode(cfg.worker_jwt, options={"verify_signature": False})
            items.append(
                CheckItem(
                    "CI_WORKER_JWT",
                    True,
                    f"worker_id={claims.get('sub')} tier={claims.get('tier')} trust={claims.get('trust')}",
                )
            )
        except Exception as exc:
            items.append(CheckItem("CI_WORKER_JWT", False, f"malformed JWT: {exc}"))

    # 2. Local directories writable + disk headroom
    for label, p in [
        ("work_dir", Path(cfg.work_dir)),
        ("cache_dir", Path(cfg.cache_dir)),
        ("base_dir", Path(cfg.base_dir)),
        ("goal_env_dir", Path(cfg.goal_env_dir)),
    ]:
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / ".preflight-probe"
            probe.write_text("ok", encoding="ascii")
            probe.unlink(missing_ok=True)
            free_gb = shutil.disk_usage(p).free / (1024**3)
            ok = free_gb >= cfg.min_free_disk_gb
            items.append(
                CheckItem(
                    label,
                    ok,
                    f"{p} (free={free_gb:.1f} GiB, min={cfg.min_free_disk_gb:.1f} GiB)",
                )
            )
        except OSError as exc:
            items.append(CheckItem(label, False, f"{p}: {exc}"))

    # 3. Lean 4.36.0 & leck binaries (skipped only when mock_executor=True)
    if cfg.mock_executor:
        items.append(CheckItem("executor", True, "mock_executor=true (Lean/leck checks skipped)", fatal=False))
    else:
        lean_ok, lean_msg = _check_lean_version(cfg.lean_bin, cfg.expected_lean_version)
        items.append(CheckItem("lean", lean_ok, lean_msg))
        leck_ok, leck_msg = _check_binary_version(cfg.leck_bin, ["--version"])
        items.append(CheckItem("leck", leck_ok, leck_msg))
        goal_ok, goal_msg = _check_binary_version(cfg.leck_bin, ["goal", "--help"])
        items.append(
            CheckItem(
                "leck-goal",
                goal_ok,
                "supported" if goal_ok else f"`leck goal` unavailable (requires leck >= 0.4.0): {goal_msg}",
            )
        )
        lw_path = shutil.which(cfg.leck_worker_bin) or (
            cfg.leck_worker_bin if os.path.isfile(cfg.leck_worker_bin) else None
        )
        items.append(
            CheckItem(
                "leck-worker",
                bool(lw_path),
                lw_path or f"{cfg.leck_worker_bin!r} not found in PATH",
            )
        )

    # 4. Sandbox capability check
    if cfg.sandbox == "systemd":
        if platform.system() != "Linux":
            items.append(
                CheckItem("sandbox", False, "sandbox=systemd requires Linux (use sandbox=subprocess for local dev)")
            )
        else:
            srun = shutil.which("systemd-run")
            cg2 = Path("/sys/fs/cgroup/cgroup.controllers").is_file()
            ok = bool(srun) and cg2
            items.append(CheckItem("sandbox", ok, f"systemd-run={bool(srun)} cgroup_v2={cg2}"))
    else:
        items.append(CheckItem("sandbox", True, "subprocess mode (dev/smoke)", fatal=False))

    # 5. Optional Master reachability & JWT acceptance probe
    if check_master and cfg.master_url.startswith(("http://", "https://")) and cfg.worker_jwt:
        try:
            async with httpx2.AsyncClient(timeout=6.0) as client:
                r = await client.get(f"{cfg.master_url.rstrip('/')}/healthz")
            if r.status_code == 200:
                items.append(CheckItem("master_healthz", True, f"reachable ({cfg.master_url})", fatal=False))
            else:
                items.append(CheckItem("master_healthz", False, f"HTTP {r.status_code}", fatal=False))
        except Exception as exc:
            # Reachability is soft/self-healing at boot
            items.append(CheckItem("master_healthz", False, f"unreachable now (will retry): {exc}", fatal=False))

    return items


# Alias for concise construction above
CheckItem = WorkerCheckItem


def _check_lean_version(lean_bin: str, expected: str) -> tuple[bool, str]:
    resolved = shutil.which(lean_bin) or (lean_bin if os.path.isfile(lean_bin) else None)
    if not resolved:
        return False, f"{lean_bin!r} not found in PATH"
    try:
        proc = subprocess.run([resolved, "--version"], capture_output=True, text=True, timeout=10, check=False)
        out = (proc.stdout or proc.stderr or "").strip().splitlines()[0]
        if proc.returncode != 0:
            return False, f"rc={proc.returncode}: {out}"
        if expected not in out:
            return False, f"version mismatch: got {out!r}, expected {expected!r}"
        return True, out
    except Exception as exc:
        return False, str(exc)


def _check_binary_version(binary: str, args: list[str]) -> tuple[bool, str]:
    resolved = shutil.which(binary) or (binary if os.path.isfile(binary) else None)
    if not resolved:
        return False, f"{binary!r} not found in PATH"
    try:
        proc = subprocess.run([resolved, *args], capture_output=True, text=True, timeout=10, check=False)
        out = (proc.stdout or proc.stderr or "").strip().splitlines()[0] if (proc.stdout or proc.stderr) else ""
        return proc.returncode == 0, out or resolved
    except Exception as exc:
        return False, str(exc)


def format_worker_preflight(items: list[WorkerCheckItem]) -> tuple[bool, str]:
    lines = ["Goldbach CI Worker Preflight Check:"]
    failed = False
    for it in items:
        badge = "OK  " if it.ok else ("WARN" if not it.fatal else "FAIL")
        if not it.ok and it.fatal:
            failed = True
        lines.append(f"  [{badge}] {it.name:<18} {it.detail}")
    return (not failed), "\n".join(lines)
