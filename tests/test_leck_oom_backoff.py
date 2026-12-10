"""Unit tests for LeckRunner module-parallel replay and OOM backoff ladder."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from goldbach_ci.shared.protocol import ResourceLimits, Verdict
from goldbach_ci.worker.leck_runner import LeckRunner, build_leck_ladder
from goldbach_ci.worker.sandbox import ExecResult


class FakeLeckSandbox:
    """Controllable sandbox double for `leck match` invocations."""

    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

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
        j_flag = [a for a in cmd if a.startswith("-j")][0]
        t_flag = [a for a in cmd if a.startswith("-t")][0]
        rec = {
            "cmd": list(cmd),
            "j": int(j_flag[2:]),
            "t": int(t_flag[2:]),
            "lean_num_threads": int(env.get("LEAN_NUM_THREADS", "1")),
            "timeout_s": timeout_s,
        }
        self.calls.append(rec)
        return await self.handler(rec)


def _setup_fake_submission(tmp_path: Path, modules: list[str]) -> tuple[Path, Path, Path, Path, Path]:
    work_dir = tmp_path / "work"
    out_root = tmp_path / "out"
    base_dir = tmp_path / "base"
    store_dir = tmp_path / "leck_store"
    for d in (work_dir, out_root, base_dir, store_dir):
        d.mkdir(parents=True, exist_ok=True)
    for mod in modules:
        olean = out_root / Path(*mod.split(".")).with_suffix(".olean")
        olean.parent.mkdir(parents=True, exist_ok=True)
        olean.write_bytes(b"fake-olean")
    entry = work_dir / Path(*modules[-1].split(".")).with_suffix(".lean")
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("import Mathlib\ntheorem T : True := trivial\n", encoding="utf-8")
    return work_dir, out_root, base_dir, store_dir, entry


def test_build_leck_ladder_clamps_and_adapts_to_compile_pressure() -> None:
    # Balanced 63-module tree with moderate compile peak -> full 4j1t -> 2j1t -> 1j1t
    assert build_leck_ladder(module_count=63, max_cpus=16.0, memory_mb=65536, compile_peak_mem_mb=20000.0) == [
        (4, 1),
        (2, 1),
        (1, 1),
    ]
    # Single-module proof -> never spawns idle workers
    assert build_leck_ladder(module_count=1, max_cpus=16.0, memory_mb=65536) == [(1, 1)]
    # Two-module proof -> starts at 2j1t
    assert build_leck_ladder(module_count=2, max_cpus=16.0, memory_mb=65536) == [(2, 1), (1, 1)]
    # Heavy compile peak (>= 55% RAM, e.g. 40 GiB / 64 GiB) -> skips 4j1t, starts at 2j1t
    assert build_leck_ladder(module_count=63, max_cpus=16.0, memory_mb=65536, compile_peak_mem_mb=41000.0) == [
        (2, 1),
        (1, 1),
    ]
    # Compilation already had OOM backoffs -> skips top rung
    assert build_leck_ladder(module_count=63, max_cpus=16.0, memory_mb=65536, compile_backoff_steps=1) == [
        (2, 1),
        (1, 1),
    ]
    # Extreme compile peak (>= 80% RAM) -> directly 1j1t
    assert build_leck_ladder(module_count=63, max_cpus=16.0, memory_mb=65536, compile_peak_mem_mb=55000.0) == [
        (1, 1),
    ]


def test_leck_runner_backs_off_on_oom_and_succeeds(tmp_path: Path) -> None:
    mods = [f"Conjectures.Cuts.TaskDemo.Part{i}" for i in range(1, 6)] + ["Conjectures.Cuts.TaskDemo"]
    work_dir, out_root, base_dir, store_dir, entry = _setup_fake_submission(tmp_path, mods)

    async def handler(rec: dict[str, Any]) -> ExecResult:
        if rec["j"] == 4:
            return ExecResult(
                returncode=137,
                stdout="",
                stderr="killed",
                wall_s=12.5,
                peak_mem_mb=64000.0,
                peak_ram_mb=48000.0,
                peak_swap_mb=16000.0,
                oom_killed=True,
            )
        if rec["j"] == 2:
            # Simulate Lean allocator OOM diagnostic even when cgroup oom_killed=False
            return ExecResult(
                returncode=2,
                stdout="",
                stderr="terminate called after throwing an instance of 'std::bad_alloc'",
                wall_s=8.0,
                peak_mem_mb=61000.0,
                oom_killed=False,
            )
        return ExecResult(
            returncode=0,
            stdout=json.dumps({
                "module_outcome": "verified",
                "matches_goal": True,
                "code": "matched",
                "axioms": ["propext", "Classical.choice", "Quot.sound"],
                "rests_on": [],
            }),
            stderr="",
            wall_s=5.0,
            peak_mem_mb=32000.0,
        )

    sb = FakeLeckSandbox(handler)
    runner = LeckRunner(sandbox=sb, lean_bin="lean", leck_bin="leck", leck_worker_bin="leck-worker")  # type: ignore[arg-type]
    logs: list[str] = []
    stages: list[str] = []

    out = asyncio.run(
        runner.verify_submission(
            kind="verify_proof",
            module=mods[-1],
            entry_file=entry,
            statement_text="True",
            work_dir=work_dir,
            out_root=out_root,
            base_dir=base_dir,
            leck_store_dir=store_dir,
            files_sha256={f"lean/{mods[-1].replace('.', '/')}.lean": "a" * 64},
            limits=ResourceLimits(cpus=16.0, memory_mb=65536, compile_timeout_s=600, replay_timeout_s=600),
            log_fn=logs.append,
            compiled_modules=mods,
            submission_module_count=len(mods),
            stage_fn=stages.append,
        )
    )

    assert out.verdict == Verdict.ACCEPTED
    assert out.backoff_steps == 2
    assert out.final_profile == (1, 1)
    assert out.peak_mem_mb == 64000.0
    assert [(c["j"], c["t"], c["lean_num_threads"]) for c in sb.calls] == [(4, 1, 1), (2, 1, 1), (1, 1, 1)]
    assert stages == [
        "leck kernel replay (4j/1t)",
        "leck kernel replay (2j/1t, backoff #1)",
        "leck kernel replay (1j/1t, backoff #2)",
    ]


def test_leck_runner_rejects_oom_on_final_rung(tmp_path: Path) -> None:
    mods = ["Conjectures.Cuts.TaskSingle"]
    work_dir, out_root, base_dir, store_dir, entry = _setup_fake_submission(tmp_path, mods)

    async def handler(_rec: dict[str, Any]) -> ExecResult:
        return ExecResult(returncode=137, stdout="", stderr="", wall_s=3.0, peak_mem_mb=65000.0, oom_killed=True)

    sb = FakeLeckSandbox(handler)
    runner = LeckRunner(sandbox=sb, lean_bin="lean", leck_bin="leck", leck_worker_bin="leck-worker")  # type: ignore[arg-type]
    out = asyncio.run(
        runner.verify_submission(
            kind="verify_proof",
            module=mods[0],
            entry_file=entry,
            statement_text="True",
            work_dir=work_dir,
            out_root=out_root,
            base_dir=base_dir,
            leck_store_dir=store_dir,
            files_sha256={"lean/Conjectures/Cuts/TaskSingle.lean": "b" * 64},
            limits=ResourceLimits(cpus=16.0, memory_mb=65536, compile_timeout_s=600, replay_timeout_s=600),
            log_fn=lambda _: None,
            compiled_modules=mods,
            submission_module_count=1,
        )
    )
    assert out.verdict == Verdict.REJECTED
    assert out.error_code == "oom_killed"
    assert out.backoff_steps == 0
    assert len(sb.calls) == 1


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("Failed to start transient service unit: Unit gbci-job-1.service already exists.", Verdict.ERROR),
        ("leck: replay failed", Verdict.REJECTED),
    ],
)
def test_leck_runner_launch_failure_is_error(tmp_path: Path, stderr: str, expected: Verdict) -> None:
    mods = ["Conjectures.Cuts.TaskSingle"]
    work_dir, out_root, base_dir, store_dir, entry = _setup_fake_submission(tmp_path, mods)

    async def handler(_rec: dict[str, Any]) -> ExecResult:
        return ExecResult(returncode=1, stdout="", stderr=stderr, wall_s=0.1, peak_mem_mb=100.0)

    runner = LeckRunner(sandbox=FakeLeckSandbox(handler), lean_bin="lean", leck_bin="leck", leck_worker_bin="leck-worker")  # type: ignore[arg-type]
    out = asyncio.run(
        runner.verify_submission(
            kind="verify_proof",
            module=mods[0],
            entry_file=entry,
            statement_text="True",
            work_dir=work_dir,
            out_root=out_root,
            base_dir=base_dir,
            leck_store_dir=store_dir,
            files_sha256={"lean/Conjectures/Cuts/TaskSingle.lean": "b" * 64},
            limits=ResourceLimits(cpus=16.0, memory_mb=65536, compile_timeout_s=600, replay_timeout_s=600),
            log_fn=lambda _: None,
            compiled_modules=mods,
            submission_module_count=1,
        )
    )
    assert out.verdict == expected
