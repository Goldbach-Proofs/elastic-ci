"""Unit tests for DagCompiler adaptive OOM concurrency backoff (4j4t -> 2j4t -> 2j2t -> 1j2t -> 1j1t)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from goldbach_ci.shared.protocol import ResourceLimits
from goldbach_ci.worker.compiler import DagCompiler, build_effective_ladder
from goldbach_ci.worker.sandbox import ExecResult


class FakeSandbox:
    """Controllable sandbox double that records (cmd, env, cpus, mem) and simulates OOM/errors."""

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
        olean_path = Path(cmd[cmd.index("-o") + 1])
        src_path = Path(cmd[-1])
        threads = int(env.get("LEAN_NUM_THREADS", "1"))
        rec = {
            "src": src_path.stem,
            "olean": olean_path,
            "threads": threads,
            "j_flag": [a for a in cmd if a.startswith("-j")][0],
            "cpus_override": cpus_override,
            "memory_mb_override": memory_mb_override,
        }
        self.calls.append(rec)
        return await self.handler(rec, cancel_event)


def _setup_sources(tmp_path: Path, modules: list[str]) -> tuple[Path, Path]:
    src_root = tmp_path / "src"
    out_root = tmp_path / "out"
    for mod in modules:
        p = src_root / Path(*mod.split(".")).with_suffix(".lean")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"-- {mod}\n", encoding="utf-8")
    out_root.mkdir(parents=True, exist_ok=True)
    return src_root, out_root


def test_build_effective_ladder_clamps_and_deduplicates() -> None:
    assert build_effective_ladder(max_parallel=4, max_cpus=4.0) == [
        (4, 4),
        (2, 4),
        (2, 2),
        (1, 2),
        (1, 1),
    ]
    assert build_effective_ladder(max_parallel=4, max_cpus=12.0) == [
        (4, 4),
        (2, 4),
        (2, 2),
        (1, 2),
        (1, 1),
    ]
    assert build_effective_ladder(max_parallel=4, max_cpus=2.0) == [
        (2, 2),
        (1, 2),
        (1, 1),
    ]
    assert build_effective_ladder(max_parallel=1, max_cpus=1.0) == [(1, 1)]


@pytest.mark.asyncio
async def test_adaptive_oom_backoff_preserves_progress_across_all_rungs(tmp_path: Path) -> None:
    # 4 independent helpers + 1 root module => exercises full 4j4t -> 2j4t -> 2j2t -> 1j2t -> 1j1t ladder!
    dag = {
        "Conjectures.Test.M1": [],
        "Conjectures.Test.M2": [],
        "Conjectures.Test.M3": [],
        "Conjectures.Test.M4": [],
        "Conjectures.Test.Root": [
            "Conjectures.Test.M1",
            "Conjectures.Test.M2",
            "Conjectures.Test.M3",
            "Conjectures.Test.M4",
        ],
    }
    src_root, out_root = _setup_sources(tmp_path, list(dag.keys()))
    limits = ResourceLimits(cpus=4.0, memory_mb=16384, compile_timeout_s=300, replay_timeout_s=300)
    logs: list[str] = []
    compile_counts: dict[str, int] = {}

    async def handler(rec: dict[str, Any], cancel_event: asyncio.Event | None) -> ExecResult:
        name = rec["src"]
        threads = rec["threads"]
        mem = rec["memory_mb_override"]
        compile_counts[name] = compile_counts.get(name, 0) + 1

        # M1 succeeds immediately on 4j 4t (mem=4096, threads=4) -> MUST NEVER be recompiled!
        if name == "M1":
            rec["olean"].write_bytes(b"olean-M1")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=1024.0)

        # M2 needs >4096 MiB -> OOMs on 4j 4t (mem=4096), succeeds on 2j 4t (mem=8192, threads=4)
        if name == "M2":
            if mem < 8192:
                await asyncio.sleep(0.02)
                rec["olean"].write_bytes(b"corrupt-partial")
                return ExecResult(returncode=137, stdout="", stderr="", wall_s=0.02, peak_mem_mb=4096.0, oom_killed=True)
            rec["olean"].write_bytes(b"olean-M2")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=6000.0)

        # M3 OOMs at threads=4 on 2j 4t (mem=8192), succeeds on 2j 2t (threads=2, mem=8192)
        if name == "M3":
            if threads >= 4:
                await asyncio.sleep(0.02)
                return ExecResult(returncode=137, stdout="", stderr="", wall_s=0.02, peak_mem_mb=8192.0, oom_killed=True)
            rec["olean"].write_bytes(b"olean-M3")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=6000.0)

        # M4 needs >8192 MiB -> OOMs on 2j 2t (mem=8192), succeeds on 1j 2t (mem=16384)
        if name == "M4":
            if mem < 16384:
                await asyncio.sleep(0.02)
                return ExecResult(returncode=137, stdout="", stderr="", wall_s=0.02, peak_mem_mb=8192.0, oom_killed=True)
            rec["olean"].write_bytes(b"olean-M4")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=10000.0)

        # Root needs 1j 1t -> OOMs on 1j 2t (threads=2), succeeds on 1j 1t (threads=1, mem=16384)
        if name == "Root":
            if threads > 1:
                return ExecResult(returncode=137, stdout="", stderr="", wall_s=0.02, peak_mem_mb=16384.0, oom_killed=True)
            rec["olean"].write_bytes(b"olean-Root")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=12000.0)

        raise AssertionError(f"Unexpected module {name}")

    sandbox = FakeSandbox(handler)
    compiler = DagCompiler(sandbox=sandbox, lean_bin="lean", max_parallel=4)  # type: ignore[arg-type]
    res = await compiler.compile_dag(
        dag=dag,
        src_root=src_root,
        out_root=out_root,
        base_olean_dirs=[],
        limits=limits,
        log_fn=logs.append,
    )

    assert res.ok is True
    assert set(res.compiled.keys()) == set(dag.keys())
    # M1 compiled once on 4j 4t and NEVER recompiled across 4 backoff steps!
    assert compile_counts["M1"] == 1
    assert res.backoff_steps == 4
    assert res.final_profile == (1, 1)
    assert any("[OOM-BACKOFF]" in line for line in logs)
    assert all(c["j_flag"] == f"-j{c['threads']}" for c in sandbox.calls)


@pytest.mark.asyncio
async def test_oom_at_final_1j1t_rejects_with_oom_killed(tmp_path: Path) -> None:
    dag = {
        "Conjectures.Test.Ok": [],
        "Conjectures.Test.Huge": ["Conjectures.Test.Ok"],
    }
    src_root, out_root = _setup_sources(tmp_path, list(dag.keys()))
    limits = ResourceLimits(cpus=4.0, memory_mb=16384, compile_timeout_s=300, replay_timeout_s=300)
    logs: list[str] = []

    async def handler(rec: dict[str, Any], cancel_event: asyncio.Event | None) -> ExecResult:
        if rec["src"] == "Ok":
            rec["olean"].write_bytes(b"ok")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=500.0)
        return ExecResult(returncode=137, stdout="", stderr="", wall_s=0.01, peak_mem_mb=16384.0, oom_killed=True)

    sandbox = FakeSandbox(handler)
    compiler = DagCompiler(sandbox=sandbox, lean_bin="lean", max_parallel=4)  # type: ignore[arg-type]
    res = await compiler.compile_dag(
        dag=dag,
        src_root=src_root,
        out_root=out_root,
        base_olean_dirs=[],
        limits=limits,
        log_fn=logs.append,
    )

    assert res.ok is False
    assert res.error_code == "oom_killed"
    assert "1j 1t" in res.diagnostic
    # Already-compiled Ok module is preserved in result!
    assert "Conjectures.Test.Ok" in res.compiled
    assert "Conjectures.Test.Huge" not in res.compiled
    # Huge is single remaining module => shouldn't waste retries on duplicate (1, 2) rungs!
    huge_calls = [(c["threads"], c["memory_mb_override"]) for c in sandbox.calls if c["src"] == "Huge"]
    assert huge_calls == [(4, 16384), (2, 16384), (1, 16384)]


@pytest.mark.asyncio
async def test_compile_error_fails_fast_without_oom_backoff(tmp_path: Path) -> None:
    dag = {"Conjectures.Test.Broken": []}
    src_root, out_root = _setup_sources(tmp_path, list(dag.keys()))
    limits = ResourceLimits(cpus=4.0, memory_mb=16384, compile_timeout_s=300, replay_timeout_s=300)

    async def handler(rec: dict[str, Any], cancel_event: asyncio.Event | None) -> ExecResult:
        return ExecResult(returncode=1, stdout="", stderr="type mismatch", wall_s=0.01, peak_mem_mb=400.0)

    sandbox = FakeSandbox(handler)
    compiler = DagCompiler(sandbox=sandbox, lean_bin="lean", max_parallel=4)  # type: ignore[arg-type]
    res = await compiler.compile_dag(
        dag=dag,
        src_root=src_root,
        out_root=out_root,
        base_olean_dirs=[],
        limits=limits,
        log_fn=lambda _: None,
    )

    assert res.ok is False
    assert res.error_code == "compile_error"
    assert res.backoff_steps == 0
    assert len(sandbox.calls) == 1


@pytest.mark.asyncio
async def test_adaptive_oom_stepup_recovers_concurrency_after_heavy_module(tmp_path: Path) -> None:
    """After a heavy module forces OOM backoff to 1j/2t, subsequent light modules step back up to 4j/4t."""
    dag = {
        "Conjectures.Test.Heavy": [],
        "Conjectures.Test.L1": ["Conjectures.Test.Heavy"],
        "Conjectures.Test.L2": ["Conjectures.Test.Heavy"],
        "Conjectures.Test.L3": ["Conjectures.Test.L1"],
        "Conjectures.Test.L4": ["Conjectures.Test.L1"],
        "Conjectures.Test.L5": ["Conjectures.Test.L2"],
        "Conjectures.Test.L6": ["Conjectures.Test.L2"],
        "Conjectures.Test.T1": ["Conjectures.Test.L3", "Conjectures.Test.L4", "Conjectures.Test.L5", "Conjectures.Test.L6"],
        "Conjectures.Test.T2": ["Conjectures.Test.L3", "Conjectures.Test.L4", "Conjectures.Test.L5", "Conjectures.Test.L6"],
        "Conjectures.Test.T3": ["Conjectures.Test.L3", "Conjectures.Test.L4", "Conjectures.Test.L5", "Conjectures.Test.L6"],
        "Conjectures.Test.T4": ["Conjectures.Test.L3", "Conjectures.Test.L4", "Conjectures.Test.L5", "Conjectures.Test.L6"],
    }
    src_root, out_root = _setup_sources(tmp_path, list(dag.keys()))
    limits = ResourceLimits(cpus=16.0, memory_mb=49152, compile_timeout_s=300, replay_timeout_s=300)
    logs: list[str] = []

    async def handler(rec: dict[str, Any], cancel_event: asyncio.Event | None) -> ExecResult:
        name = rec["src"]
        mem = rec["memory_mb_override"]
        if name == "Heavy":
            # Needs > 24576 MiB, so it OOMs at 4j/4t (12G), 2j/4t (24G), 2j/2t (24G), succeeds at 1j/2t (48G)
            if mem < 40000:
                return ExecResult(returncode=137, stdout="", stderr="", wall_s=0.01, peak_mem_mb=float(mem), oom_killed=True)
            rec["olean"].write_bytes(b"olean-heavy")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=26000.0)
        # All subsequent light modules succeed cleanly at any rung with low RAM
        rec["olean"].write_bytes(f"olean-{name}".encode())
        return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=800.0)

    sandbox = FakeSandbox(handler)
    compiler = DagCompiler(sandbox=sandbox, lean_bin="lean", max_parallel=4)  # type: ignore[arg-type]
    res = await compiler.compile_dag(
        dag=dag,
        src_root=src_root,
        out_root=out_root,
        base_olean_dirs=[],
        limits=limits,
        log_fn=logs.append,
    )

    assert res.ok is True
    assert set(res.compiled.keys()) == set(dag.keys())
    assert res.backoff_steps >= 1
    assert res.stepup_steps >= 2
    assert res.final_profile == (4, 4)
    assert any("[OOM-STEPUP]" in line for line in logs)
    # Final 4-module wave T1..T4 must all compile at full 4j/4t (threads=4, mem=12288)
    tail_calls = [c for c in sandbox.calls if c["src"] in ("T1", "T2", "T3", "T4")]
    assert len(tail_calls) == 4
    assert all(c["threads"] == 4 and c["memory_mb_override"] == 12288 for c in tail_calls)


def test_streaming_leck_bundle_export_and_combined_hash(tmp_path: Path) -> None:
    import hashlib
    import json

    from goldbach_ci.shared.hashing import md5_b64_file, sha256_and_md5_b64_file, sha256_file
    from goldbach_ci.worker.leck_runner import export_module_leck_bundle_to_file, install_leck_bundle

    store = tmp_path / "store"
    (store / "records").mkdir(parents=True)
    (store / "objects").mkdir(parents=True)
    obj_data = b"leck-object-payload-" * 5000
    obj_sha = hashlib.sha256(obj_data).hexdigest()
    (store / "objects" / obj_sha).write_bytes(obj_data)
    rec_key = hashlib.sha256(b"rec-1").hexdigest()
    (store / "records" / f"{rec_key}.leck").write_text(
        json.dumps({"module": "Conjectures.Test.Big", "object": obj_sha}),
        encoding="utf-8",
    )

    dst = tmp_path / "out" / "big.leck.tar.gz"
    size = export_module_leck_bundle_to_file(store, "Conjectures.Test.Big", dst, compresslevel=1)
    assert size is not None and size > 0 and dst.stat().st_size == size

    sha_both, md5_both = sha256_and_md5_b64_file(dst)
    assert sha_both == sha256_file(dst)
    assert md5_both == md5_b64_file(dst)

    target_store = tmp_path / "target_store"
    assert install_leck_bundle(target_store, dst.read_bytes()) is True
    assert (target_store / "objects" / obj_sha).read_bytes() == obj_data
    assert (target_store / "records" / f"{rec_key}.leck").is_file()


@pytest.mark.asyncio
async def test_128m_stack_limits_in_sandbox_and_compiler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sandbox must raise LimitSTACK to 128 MiB (avoiding 8 MiB systemd default) and Lean uses --tstack=131072."""
    from goldbach_ci.worker import sandbox as sandbox_mod

    monkeypatch.setattr(sandbox_mod.platform, "system", lambda: "Linux")
    runner = sandbox_mod.SandboxRunner(mode="systemd", sandbox_user="goldbach-sandbox")
    limits = ResourceLimits(cpus=16.0, memory_mb=49152, compile_timeout_s=300, replay_timeout_s=300)
    cmd, _ = runner.build_command(
        ["lean", "--tstack=131072", "Foo.lean"],
        cwd=tmp_path,
        env={"RUST_MIN_STACK": "134217728"},
        limits=limits,
        readonly_paths=[],
        readwrite_paths=[tmp_path],
    )
    assert f"--property=LimitSTACK={128 * 1024 * 1024}" in cmd
    assert "--property=TasksMax=4096" in cmd
    assert "--property=LimitCORE=0" in cmd
    assert "--setenv=RUST_MIN_STACK=134217728" in cmd

    captured_cmds: list[list[str]] = []

    class CaptureSandbox:
        async def run(self, cmd: list[str], **kwargs: Any) -> ExecResult:
            captured_cmds.append(list(cmd))
            olean = Path(cmd[cmd.index("-o") + 1])
            olean.write_bytes(b"ok")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=100.0)

    dag = {"Conjectures.Test.StackOk": []}
    src_root, out_root = _setup_sources(tmp_path, list(dag.keys()))
    compiler = DagCompiler(sandbox=CaptureSandbox(), lean_bin="lean", max_parallel=1)  # type: ignore[arg-type]
    res = await compiler.compile_dag(
        dag=dag,
        src_root=src_root,
        out_root=out_root,
        base_olean_dirs=[],
        limits=limits,
        log_fn=lambda _: None,
    )
    assert res.ok is True
    assert captured_cmds and "--tstack=131072" in captured_cmds[0]


def test_sandbox_slice_and_swap_cushion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Optional sandbox_slice and sandbox_swap_mb wire systemd-run into host guardrail slice."""
    from goldbach_ci.worker import sandbox as sandbox_mod

    monkeypatch.setattr(sandbox_mod.platform, "system", lambda: "Linux")
    runner = sandbox_mod.SandboxRunner(
        mode="systemd",
        sandbox_user="goldbach-sandbox",
        sandbox_slice="goldbach-ci-workers.slice",
        sandbox_swap_mb=4096,
    )
    limits = ResourceLimits(cpus=16.0, memory_mb=49152, compile_timeout_s=300, replay_timeout_s=300)
    cmd, _ = runner.build_command(
        ["lean", "Foo.lean"],
        cwd=tmp_path,
        env={},
        limits=limits,
        readonly_paths=[],
        readwrite_paths=[tmp_path],
    )
    assert "--slice=goldbach-ci-workers.slice" in cmd
    assert "--property=MemorySwapMax=4096M" in cmd
    assert sandbox_mod._slice_cgroup_dir("goldbach-ci-workers.slice") == Path(
        "/sys/fs/cgroup/goldbach.slice/goldbach-ci.slice/goldbach-ci-workers.slice"
    )
    assert sandbox_mod._slice_cgroup_dir("system.slice") == Path("/sys/fs/cgroup/system.slice")
