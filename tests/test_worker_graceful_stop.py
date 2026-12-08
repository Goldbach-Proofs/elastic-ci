from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from goldbach_ci.shared.config import WorkerConfig
from goldbach_ci.shared.protocol import WorkerHeartbeatResponse
from goldbach_ci.worker.agent import WorkerAgent


@pytest.mark.asyncio
async def test_graceful_stop_keeps_heartbeating_until_active_job_finishes(tmp_path: Path) -> None:
    """SIGTERM during an in-flight job must NOT terminate _heartbeat_loop prematurely."""
    cfg = WorkerConfig(
        master_url="http://127.0.0.1:8780",
        worker_jwt="dummy.jwt.token",
        work_dir=str(tmp_path / "work"),
        base_dir=str(tmp_path / "base"),
        cache_dir=str(tmp_path / "cache"),
        sandbox="subprocess",
        heartbeat_interval_s=0.02,
    )
    agent = WorkerAgent(cfg)

    heartbeats_after_stop = 0
    job_started = asyncio.Event()
    release_job = asyncio.Event()

    async def fake_heartbeat() -> WorkerHeartbeatResponse:
        nonlocal heartbeats_after_stop
        if agent._stop.is_set():
            heartbeats_after_stop += 1
            if heartbeats_after_stop >= 3:
                release_job.set()
        return WorkerHeartbeatResponse(ok=True, drain=False)

    async def fake_run_one_job(*, wait_s: int = 20) -> bool:
        job_started.set()
        await asyncio.wait_for(release_job.wait(), timeout=2.0)
        return True

    agent.send_heartbeat_once = AsyncMock(side_effect=fake_heartbeat)  # type: ignore[method-assign]
    agent.run_one_job = AsyncMock(side_effect=fake_run_one_job)  # type: ignore[method-assign]

    runner = asyncio.create_task(agent.run_forever())
    await asyncio.wait_for(job_started.wait(), timeout=1.0)

    # Simulate systemd SIGTERM while a job is actively running
    agent.request_graceful_stop()

    await asyncio.wait_for(runner, timeout=2.0)
    assert heartbeats_after_stop >= 3
    # Only the in-flight job ran; no new job was claimed after SIGTERM
    assert agent.run_one_job.await_count == 1
