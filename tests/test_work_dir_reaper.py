"""Tests for Worker orphan `work/job-*` directory auto-reaper."""

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path

from goldbach_ci.worker.agent import _OWNER_META_FILE, reap_orphan_work_dirs


def test_reap_orphan_work_dirs_respects_live_siblings_and_cleans_dead(tmp_path: Path) -> None:
    host = socket.gethostname()
    now = time.time()

    # 1. Non-job dir (e.g. prewarm-v4) -> NEVER touched
    prewarm = tmp_path / "prewarm-v4"
    prewarm.mkdir()

    # 2. Active job dir of current worker -> NEVER touched
    active = tmp_path / "job-active123-aaaa"
    active.mkdir()
    (active / _OWNER_META_FILE).write_text(
        json.dumps({"worker_id": "grh-1", "hostname": host, "pid": os.getpid(), "job_id": "active123", "created_at": now}),
        encoding="utf-8",
    )

    # 3. Dead previous run of same worker_id (different dead PID) -> REAPED
    crashed_self = tmp_path / "job-oldself-bbbb"
    crashed_self.mkdir()
    (crashed_self / _OWNER_META_FILE).write_text(
        json.dumps({"worker_id": "grh-1", "hostname": host, "pid": 99999991, "job_id": "oldself", "created_at": now}),
        encoding="utf-8",
    )

    # 4. Dead sibling worker (non-existent PID) -> REAPED
    dead_sib = tmp_path / "job-deadsib-cccc"
    dead_sib.mkdir()
    (dead_sib / _OWNER_META_FILE).write_text(
        json.dumps({"worker_id": "grh-2", "hostname": host, "pid": 99999992, "job_id": "deadsib", "created_at": now}),
        encoding="utf-8",
    )

    # 5. Live sibling worker (use current PID to simulate live process) -> NEVER touched
    live_sib = tmp_path / "job-livesib-dddd"
    live_sib.mkdir()
    (live_sib / _OWNER_META_FILE).write_text(
        json.dumps({"worker_id": "grh-3", "hostname": host, "pid": os.getpid(), "job_id": "livesib", "created_at": now}),
        encoding="utf-8",
    )

    # 6. Legacy unowned dir younger than 24h -> preserved
    legacy_fresh = tmp_path / "job-legacyfresh-eeee"
    legacy_fresh.mkdir()

    # 7. Legacy unowned dir older than 24h -> REAPED
    legacy_old = tmp_path / "job-legacyold-ffff"
    legacy_old.mkdir()
    old_ts = now - 90000.0
    os.utime(legacy_old, (old_ts, old_ts))

    removed = reap_orphan_work_dirs(
        tmp_path,
        current_worker_id="grh-1",
        active_job_dir=active,
        unowned_max_age_s=86400.0,
        now_ts=now,
    )

    assert set(removed) == {"job-oldself-bbbb", "job-deadsib-cccc", "job-legacyold-ffff"}
    assert prewarm.is_dir()
    assert active.is_dir()
    assert live_sib.is_dir()
    assert legacy_fresh.is_dir()
    assert not crashed_self.exists()
    assert not dead_sib.exists()
    assert not legacy_old.exists()
