"""Unit tests for the external load-aware GRH autoscaler watchdog."""

from __future__ import annotations

import json
from pathlib import Path

from goldbach_ci.autoscaler import (
    AutoscalerConfig,
    AutoscalerEngine,
    ManagedWorkerState,
    SignalSample,
    summarize_signal_log,
)


def _mk_workers(
    count: int,
    *,
    busy_indices: set[int] | None = None,
    stage: str = "compiling",
    draining_indices: set[int] | None = None,
) -> list[ManagedWorkerState]:
    busy = busy_indices or set()
    draining = draining_indices or set()
    out: list[ManagedWorkerState] = []
    for i in range(1, count + 1):
        is_busy = i in busy
        is_drain = i in draining
        out.append(
            ManagedWorkerState(
                worker_id=f"grh-{i}",
                index=i,
                status="draining" if is_drain else "online",
                drain_requested=is_drain,
                active_job_id=f"job-{i}" if is_busy else None,
                active_stage=stage if is_busy else "",
            )
        )
    return out


def _sample(
    ts: float,
    *,
    workers: list[ManagedWorkerState],
    queued: int = 0,
    oldest_wait: float = 0.0,
    load1: float = 5.0,
    cpu_pct: float = 15.0,
    slice_ram: float = 40.0,
    zram_phys: float = 5.0,
    disk_swap: float = 0.0,
    provisioned: list[int] | None = None,
) -> SignalSample:
    return SignalSample(
        ts=ts,
        iso_time=f"2026-12-10T00:00:{int(ts) % 60:02d}Z",
        host_cpus=48,
        load1=load1,
        cpu_busy_pct=cpu_pct,
        mem_avail_gb=251.0 - slice_ram,
        slice_ram_gb=slice_ram,
        slice_swap_gb=zram_phys * 2.5,
        zram_data_gb=zram_phys * 2.5,
        zram_phys_gb=zram_phys,
        zram_ratio=2.5 if zram_phys > 0 else None,
        disk_swap_mb=disk_swap,
        jobs_queued=queued,
        jobs_running=sum(1 for w in workers if w.active_job_id),
        oldest_queue_wait_s=oldest_wait,
        workers=workers,
        provisioned_indices=provisioned if provisioned is not None else list(range(1, 17)),
    )


def test_scale_up_normal_burst_and_cooldown() -> None:
    cfg = AutoscalerConfig(min_workers=6, base_workers=8, max_workers=16, dry_run=True)
    eng = AutoscalerEngine(cfg)
    w8 = _mk_workers(8, busy_indices={1, 2, 3, 4, 5, 6, 7}, stage="replaying")

    # Needs 3 sustained ticks (~45s) before firing
    d1 = eng.evaluate(_sample(1000, workers=w8, queued=10, load1=4.0, slice_ram=50.0))
    d2 = eng.evaluate(_sample(1015, workers=w8, queued=12, load1=4.2, slice_ram=52.0))
    assert d1.action == "noop"
    assert d2.action == "noop"

    # 3rd tick fires normal +2 scale_up (grh-9, grh-10)
    d3 = eng.evaluate(_sample(1030, workers=w8, queued=14, load1=4.5, slice_ram=55.0))
    assert d3.action == "scale_up"
    assert d3.targets == ["grh-9", "grh-10"]

    # During 90s cooldown, even a huge burst cannot re-trigger immediately
    w10 = _mk_workers(10, busy_indices=set(range(1, 10)), stage="replaying")
    for t in (1045, 1060, 1075, 1090):
        dc = eng.evaluate(_sample(t, workers=w10, queued=80, load1=6.0, slice_ram=60.0))
        assert dc.action == "noop"

    # Once cooldown passes (>= 1030 + 90 = 1120) and sustained, burst (+4) fires!
    assert eng.evaluate(_sample(1125, workers=w10, queued=80, load1=6.0, slice_ram=60.0)).action == "scale_up"


def test_scale_up_blocked_when_host_has_no_headroom() -> None:
    cfg = AutoscalerConfig(min_workers=6, base_workers=8, max_workers=16, dry_run=True)
    eng = AutoscalerEngine(cfg)
    w8 = _mk_workers(8, busy_indices={1, 2, 3, 4, 5, 6, 7, 8}, stage="compiling")

    # Queue is huge (40), but host slice_ram is already 170G >= 155G -> MUST NOT scale up
    for t in (1000, 1015, 1030, 1045, 1060):
        d = eng.evaluate(_sample(t, workers=w8, queued=40, load1=35.0, cpu_pct=82.0, slice_ram=170.0))
        assert d.action == "noop"
        assert "blocked by headroom" in d.reason


def test_pressure_scale_down_respects_hard_floor_of_6() -> None:
    cfg = AutoscalerConfig(min_workers=6, base_workers=8, max_workers=16, dry_run=True)
    eng = AutoscalerEngine(cfg)

    # 8 workers active under severe RAM pressure (195G >= 185G for 4 ticks) -> shed grh-8
    w8 = _mk_workers(8, busy_indices={1, 2, 3, 4, 5, 6, 7}, stage="compiling")  # grh-8 is idle
    for t in (1000, 1015, 1030):
        assert eng.evaluate(_sample(t, workers=w8, slice_ram=195.0)).action == "noop"
    d = eng.evaluate(_sample(1045, workers=w8, slice_ram=195.0))
    assert d.action == "pressure_scale_down"
    assert d.targets == ["grh-8"]

    # When already at min_workers=6, NEVER scale down below 6 even under pressure
    w6 = _mk_workers(6, busy_indices={1, 2, 3, 4, 5}, stage="compiling")
    for t in (1300, 1315, 1330, 1345, 1360):
        d6 = eng.evaluate(_sample(t, workers=w6, slice_ram=200.0, zram_phys=70.0))
        assert d6.action == "noop"


def test_idle_scale_down_returns_smoothly_to_base_8_and_never_kills_busy() -> None:
    cfg = AutoscalerConfig(min_workers=6, base_workers=8, max_workers=16, dry_run=True)
    eng = AutoscalerEngine(cfg)

    # 10 workers online, grh-10 busy, grh-9 & grh-8 idle, queue empty for >= 300s
    w10 = _mk_workers(10, busy_indices={1, 2, 3, 4, 5, 6, 7, 10}, stage="replaying")
    assert eng.evaluate(_sample(2000, workers=w10, queued=0)).action == "noop"
    assert eng.evaluate(_sample(2150, workers=w10, queued=0)).action == "noop"
    # At 2305 (305s >= 300s), should pick highest-numbered IDLE worker (grh-9), NOT busy grh-10!
    d = eng.evaluate(_sample(2305, workers=w10, queued=0))
    assert d.action == "idle_scale_down"
    assert d.targets == ["grh-9"]

    # At base_workers=8, idle scale-down NEVER triggers even when all 8 are idle
    w8_idle = _mk_workers(8)
    for t in (3000, 3200, 3500, 3800):
        assert eng.evaluate(_sample(t, workers=w8_idle, queued=0)).action == "noop"


def test_summarize_signal_log(tmp_path: Path) -> None:
    log_p = tmp_path / "signals.jsonl"
    rows = [
        {
            "time": "2026-12-10T01:00:00Z",
            "action": "noop",
            "targets": [],
            "reason": "steady",
            "queued": 0,
            "load1": 3.0,
            "cpu_pct": 10.0,
            "slice_ram_gb": 40.0,
            "zram_phys_gb": 5.0,
        },
        {
            "time": "2026-12-10T01:05:00Z",
            "action": "scale_up",
            "targets": ["grh-9", "grh-10"],
            "reason": "normal queue demand",
            "queued": 12,
            "load1": 8.5,
            "cpu_pct": 22.0,
            "slice_ram_gb": 65.0,
            "zram_phys_gb": 9.0,
        },
    ]
    log_p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    report = summarize_signal_log(log_p)
    assert "Samples : 2" in report
    assert "scale_up=1" in report
    assert "grh-9" in report
