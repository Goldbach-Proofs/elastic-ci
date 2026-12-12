"""Tests for WorkerConfig.oss_use_internal and OSS URL internal-endpoint rewriting."""

from __future__ import annotations

from pathlib import Path

import pytest

from goldbach_ci.shared.config import WorkerConfig
from goldbach_ci.worker.agent import WorkerAgent


def test_worker_oss_url_rewrite_enabled(tmp_path: Path) -> None:
    cfg = WorkerConfig(
        work_dir=str(tmp_path / "work"),
        cache_dir=str(tmp_path / "cache"),
        base_dir=str(tmp_path / "base"),
        oss_use_internal=True,
    )
    agent = WorkerAgent(cfg)

    pub = "https://ai4s-artifacts-hz-69e8sdcn.oss-cn-hangzhou.aliyuncs.com/maintenance/goldbach-main/ci-v4/cache/abc.olean?OSSAccessKeyId=x&Expires=123&Signature=sig"
    expected = "https://ai4s-artifacts-hz-69e8sdcn.oss-cn-hangzhou-internal.aliyuncs.com/maintenance/goldbach-main/ci-v4/cache/abc.olean?OSSAccessKeyId=x&Expires=123&Signature=sig"
    assert agent._rewrite_oss_url(pub) == expected
    # Already internal -> idempotent
    assert agent._rewrite_oss_url(expected) == expected
    # Non-OSS URL -> untouched
    assert agent._rewrite_oss_url("https://ci.goldbach.tech/api/worker/v1/storage/x") == (
        "https://ci.goldbach.tech/api/worker/v1/storage/x"
    )


def test_worker_oss_url_rewrite_disabled_by_default(tmp_path: Path) -> None:
    cfg = WorkerConfig(
        work_dir=str(tmp_path / "work"),
        cache_dir=str(tmp_path / "cache"),
        base_dir=str(tmp_path / "base"),
    )
    assert cfg.oss_use_internal is False
    agent = WorkerAgent(cfg)
    pub = "https://ai4s-artifacts-hz-69e8sdcn.oss-cn-hangzhou.aliyuncs.com/k?Signature=sig"
    assert agent._rewrite_oss_url(pub) == pub


def test_worker_config_env_override_oss_use_internal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    toml_path = tmp_path / "worker.toml"
    toml_path.write_text('master_url = "http://127.0.0.1:8780"\n', encoding="utf-8")
    monkeypatch.setenv("CI_WORKER_OSS_USE_INTERNAL", "true")
    cfg = WorkerConfig.load(toml_path)
    assert cfg.oss_use_internal is True
    monkeypatch.setenv("CI_WORKER_OSS_USE_INTERNAL", "0")
    cfg2 = WorkerConfig.load(toml_path)
    assert cfg2.oss_use_internal is False
