"""Tests for systemd-run signal inspection, SIGXFSZ diagnostics, and unit cleanup."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from goldbach_ci.shared.protocol import ResourceLimits
from goldbach_ci.worker.compiler import DagCompiler, _extract_lean_error_diag
from goldbach_ci.worker.sandbox import (
    SIG_KILL,
    SIG_XFSZ,
    ExecResult,
    SandboxRunner,
    _inspect_and_cleanup_systemd_unit,
    _parse_systemd_show_props,
    format_exec_failure,
    signal_name,
)


def test_parse_systemd_show_props() -> None:
    res, sig = _parse_systemd_show_props("Result=signal\nExecMainCode=2\nExecMainStatus=25\n")
    assert res == "signal"
    assert sig == SIG_XFSZ
    assert signal_name(sig) == "SIGXFSZ"

    res2, sig2 = _parse_systemd_show_props("Result=core-dump\nExecMainCode=3\nExecMainStatus=11\n")
    assert res2 == "core-dump"
    assert sig2 == 11
    assert signal_name(sig2) == "SIGSEGV"

    res3, sig3 = _parse_systemd_show_props("Result=oom-kill\nExecMainCode=2\nExecMainStatus=9\n")
    assert res3 == "oom-kill"
    assert sig3 == SIG_KILL

    # Normal exit code (ExecMainCode=1 = CLD_EXITED) must NOT be treated as a signal
    res4, sig4 = _parse_systemd_show_props("Result=exit-code\nExecMainCode=1\nExecMainStatus=1\n")
    assert res4 == "exit-code"
    assert sig4 is None


def test_format_exec_failure_messages() -> None:
    xfsz = ExecResult(
        returncode=255,
        stdout="",
        stderr="",
        wall_s=503.6,
        peak_mem_mb=32000.0,
        killed_signal=SIG_XFSZ,
        killed_signal_name="SIGXFSZ",
        systemd_result="signal",
        fsize_limit_mb=1024,
    )
    msg = format_exec_failure(xfsz, "lean")
    assert "SIGXFSZ" in msg
    assert "LimitFSIZE=1024 MiB" in msg
    assert ".olean" in msg

    segv = ExecResult(
        returncode=255,
        stdout="",
        stderr="",
        wall_s=10.0,
        peak_mem_mb=1000.0,
        killed_signal=11,
        killed_signal_name="SIGSEGV",
        systemd_result="signal",
    )
    assert "SIGSEGV" in format_exec_failure(segv, "lean")
    assert "LimitSTACK=" in format_exec_failure(segv, "lean")

    abrt = ExecResult(
        returncode=255,
        stdout="",
        stderr="",
        wall_s=5.0,
        peak_mem_mb=500.0,
        killed_signal=6,
        killed_signal_name="SIGABRT",
        systemd_result="signal",
    )
    assert "SIGABRT" in format_exec_failure(abrt, "leck")

    plain = ExecResult(returncode=1, stdout="", stderr="", wall_s=1.0, peak_mem_mb=100.0)
    assert format_exec_failure(plain, "lean") == "lean exited 1"


def test_extract_lean_error_diag_preserves_signal_with_warnings() -> None:
    res = ExecResult(
        returncode=255,
        stdout="Orb40.lean:12:4: warning: unused variable `x`",
        stderr="",
        wall_s=503.6,
        peak_mem_mb=32000.0,
        killed_signal=SIG_XFSZ,
        killed_signal_name="SIGXFSZ",
        systemd_result="signal",
        fsize_limit_mb=1024,
    )
    diag = _extract_lean_error_diag(res.stdout, res.returncode, limit=2000, res=res)
    assert "SIGXFSZ" in diag
    assert "LimitFSIZE=1024 MiB" in diag
    assert "unused variable" in diag


def test_inspect_and_cleanup_always_resets_failed_unit() -> None:
    calls: list[list[str]] = []

    class FakeProc:
        def __init__(self, rc: int, out: str = "") -> None:
            self.returncode = rc
            self.stdout = out

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["systemctl", "show"]:
            return FakeProc(0, "Result=signal\nExecMainCode=2\nExecMainStatus=25\n")
        return FakeProc(0)

    with patch("goldbach_ci.worker.sandbox.subprocess.run", side_effect=fake_run):
        res, sig = _inspect_and_cleanup_systemd_unit("gbci-job-abc123")

    assert res == "signal"
    assert sig == SIG_XFSZ
    assert calls[0][:3] == ["systemctl", "show", "gbci-job-abc123.service"]
    assert calls[1] == ["systemctl", "reset-failed", "gbci-job-abc123.service"]

    # Even if `systemctl show` raises, `reset-failed` must still execute
    calls.clear()

    def failing_show(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["systemctl", "show"]:
            raise RuntimeError("dbus hiccup")
        return FakeProc(0)

    with patch("goldbach_ci.worker.sandbox.subprocess.run", side_effect=failing_show):
        res2, sig2 = _inspect_and_cleanup_systemd_unit("gbci-job-def456")

    assert res2 == ""
    assert sig2 is None
    assert len(calls) == 2
    assert calls[1] == ["systemctl", "reset-failed", "gbci-job-def456.service"]


def test_build_command_omits_collect_on_linux(tmp_path: Path) -> None:
    runner = SandboxRunner(mode="systemd", sandbox_user="goldbach-sandbox", worker_id="grh-2")
    with patch("goldbach_ci.worker.sandbox.platform.system", return_value="Linux"):
        cmd, unit = runner.build_command(
            ["lean", "Foo.lean"],
            cwd=tmp_path,
            env={},
            limits=ResourceLimits(
                cpus=16,
                memory_mb=49152,
                fsize_mb=1024,
                compile_timeout_s=3600,
                replay_timeout_s=3600,
            ),
            readonly_paths=[],
            readwrite_paths=[tmp_path],
            unit_name="gbci-job-test1",
        )
    assert unit == "gbci-job-test1"
    assert "--collect" not in cmd
    assert "--wait" in cmd
    assert "--quiet" in cmd
    assert "--property=LimitFSIZE=1073741824" in cmd


@pytest.mark.asyncio
async def test_dag_compiler_reports_sigxfsz_as_fsize_limit_exceeded(tmp_path: Path) -> None:
    src = tmp_path / "src"
    out = tmp_path / "out"
    src.mkdir()
    out.mkdir()
    (src / "Orb40.lean").write_text("theorem t : True := trivial\n", encoding="utf-8")

    class FakeSandbox:
        async def run(self, cmd, **kwargs) -> ExecResult:
            return ExecResult(
                returncode=255,
                stdout="",
                stderr="",
                wall_s=503.63,
                peak_mem_mb=32798.7,
                peak_ram_mb=25466.9,
                peak_swap_mb=10035.2,
                timed_out=False,
                oom_killed=False,
                cancelled=False,
                killed_signal=SIG_XFSZ,
                killed_signal_name="SIGXFSZ",
                systemd_result="signal",
                fsize_limit_mb=1024,
            )

    compiler = DagCompiler(sandbox=FakeSandbox(), lean_bin="lean", max_parallel=4)  # type: ignore[arg-type]
    logs: list[str] = []
    res = await compiler.compile_dag(
        dag={"Orb40": []},
        src_root=src,
        out_root=out,
        base_olean_dirs=[out],
        limits=ResourceLimits(
            cpus=16,
            memory_mb=49152,
            fsize_mb=1024,
            compile_timeout_s=3600,
            replay_timeout_s=3600,
        ),
        log_fn=logs.append,
    )
    assert not res.ok
    assert res.error_code == "fsize_limit_exceeded"
    assert "SIGXFSZ" in res.diagnostic
    assert "LimitFSIZE=1024 MiB" in res.diagnostic
    assert any("sig=SIGXFSZ" in line for line in logs)
    assert res.backoff_steps == 0
