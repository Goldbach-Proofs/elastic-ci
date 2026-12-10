"""Tests for global maintenance / drain mode (dispatch freeze, optional 422 reject, autoscaler freeze)."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest

from goldbach_ci.autoscaler import AutoscalerConfig, AutoscalerEngine, ManagedWorkerState, SignalSample
from goldbach_ci.master.app import create_app
from goldbach_ci.master.git_repo import ProofRepoManager
from goldbach_ci.master.jwt_auth import issue_worker_jwt
from goldbach_ci.shared.config import MasterConfig, StorageConfig
from goldbach_ci.shared.hashing import sha256_bytes, sha256_text
from goldbach_ci.shared.protocol import TrustLevel


def _make_tar_gz(files: dict[str, str]) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, text in files.items():
            raw = text.encode("utf-8")
            ti = tarfile.TarInfo(name=path)
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))
    raw_tar = buf.getvalue()
    return raw_tar, sha256_bytes(raw_tar)


def _submit_payload(job_id: str, mod: str) -> tuple[dict[str, str], dict[str, tuple[str, bytes, str]]]:
    stmt = "1 + 1 = 2"
    src = f"import Mathlib\ntheorem {mod} : 1 + 1 = 2 := rfl\n"
    entry = f"lean/{mod.replace('.', '/')}.lean"
    archive, sha = _make_tar_gz({entry: src})
    meta = {
        "job_id": job_id,
        "task_id": f"L-goldbach-{job_id}",
        "kind": "verify_proof",
        "tier": "grh",
        "module": mod,
        "entry_file": entry,
        "frozen_statement": stmt,
        "statement_sha256": sha256_text(stmt),
        "bundle_sha256": sha,
        "submitter": "tester",
        "submitted_at": datetime.now(UTC).isoformat(),
    }
    return {"meta": json.dumps(meta)}, {"bundle": ("bundle.tar.gz", archive, "application/gzip")}


@pytest.mark.asyncio
async def test_maintenance_mode_freeze_reject_and_resume(tmp_path: Path) -> None:
    cfg = MasterConfig(
        public_url="http://testserver",
        db_path=str(tmp_path / "master.sqlite"),
        logs_dir=str(tmp_path / "logs"),
        jwt_secret="m" * 40,
        admin_token="admin-secret-token",
        web_token="web-secret-token-1234",
        storage=StorageConfig(backend="local", local_dir=str(tmp_path / "storage")),
    )
    cfg.ensure_runtime_secrets()
    repo = ProofRepoManager(cfg.github_sync)
    repo.set_static_snapshot("deadbeef", {})
    app = create_app(cfg, repo=repo, start_loops=False)

    worker_tok = issue_worker_jwt(
        secret=cfg.jwt_secret,
        worker_id="grh-1",
        tier="grh",
        trust=TrustLevel.TRUSTED,
        days=7,
        master_url=cfg.public_url,
    ).jwt
    admin_hdr = {"Authorization": f"Bearer {cfg.admin_token}"}
    web_hdr = {"Authorization": f"Bearer {cfg.web_token}"}
    worker_hdr = {"Authorization": f"Bearer {worker_tok}"}

    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Register worker via heartbeat
        hb = await client.post(
            "/api/worker/v1/heartbeat",
            headers=worker_hdr,
            json={"worker_id": "grh-1", "tier": "grh", "hostname": "ci-1", "active_jobs": []},
        )
        assert hb.status_code == 200

        # Default maintenance is OFF
        m0 = await client.get("/api/admin/v1/maintenance", headers=admin_hdr)
        assert m0.status_code == 200
        assert m0.json()["enabled"] is False
        assert m0.json()["safe_to_reboot"] is True

        # Enable maintenance (default: queue new jobs, freeze dispatch)
        m1 = await client.patch(
            "/api/admin/v1/maintenance",
            headers=admin_hdr,
            json={"enabled": True, "reason": "apt upgrade & kernel reboot"},
        )
        assert m1.status_code == 200
        b1 = m1.json()
        assert b1["enabled"] is True
        assert b1["reject_new_jobs"] is False
        assert b1["reason"] == "apt upgrade & kernel reboot"
        assert b1["safe_to_reboot"] is True

        # Public status exposes maintenance state
        pub = await client.get("/api/public/v1/status")
        assert pub.status_code == 200
        assert pub.json()["maintenance"]["enabled"] is True
        assert pub.json()["maintenance"]["reject_new_jobs"] is False

        # Submit a job during queue-only maintenance -> accepted into queued (202)
        data1, files1 = _submit_payload("job_maint_queued_1", "Conjectures.Test.MaintQ1")
        s1 = await client.post("/ci/v4/jobs", headers=web_hdr, data=data1, files=files1)
        assert s1.status_code == 202

        # Worker tries to lease -> MUST get no job while maintenance is ON
        lease1 = await client.post(
            "/api/worker/v1/jobs/lease",
            headers=worker_hdr,
            json={"wait_seconds": 0},
        )
        assert lease1.status_code == 204

        # Maintenance status reflects queued=1, running=0, safe_to_reboot=True
        m2 = await client.get("/api/admin/v1/maintenance", headers=admin_hdr)
        assert m2.json()["jobs_queued"] == 1
        assert m2.json()["jobs_running"] == 0
        assert m2.json()["safe_to_reboot"] is True

        # Enable reject_new_jobs -> new submission gets HTTP 422 maintenance_mode
        m3 = await client.patch(
            "/api/admin/v1/maintenance",
            headers=admin_hdr,
            json={"reject_new_jobs": True},
        )
        assert m3.status_code == 200
        assert m3.json()["reject_new_jobs"] is True

        data2, files2 = _submit_payload("job_maint_rejected_2", "Conjectures.Test.MaintR2")
        s2 = await client.post("/ci/v4/jobs", headers=web_hdr, data=data2, files=files2)
        assert s2.status_code == 422
        err_body = s2.json()
        assert err_body["code"] == "maintenance_mode"
        assert "apt upgrade" in err_body["message"]

        # Idempotent retry of ALREADY-queued job_maint_queued_1 still returns 200
        s1_dup = await client.post("/ci/v4/jobs", headers=web_hdr, data=data1, files=files1)
        assert s1_dup.status_code == 200

        # Disable maintenance -> auto-clears reject_new_jobs and worker immediately leases queued job
        m4 = await client.patch(
            "/api/admin/v1/maintenance",
            headers=admin_hdr,
            json={"enabled": False},
        )
        assert m4.status_code == 200
        assert m4.json()["enabled"] is False
        assert m4.json()["reject_new_jobs"] is False

        lease2 = await client.post(
            "/api/worker/v1/jobs/lease",
            headers=worker_hdr,
            json={"wait_seconds": 0},
        )
        assert lease2.status_code == 200
        assert lease2.json()["job_id"] == "job_maint_queued_1"

        # Turning maintenance back ON while 1 job is running shows safe_to_reboot=False
        m5 = await client.put(
            "/api/admin/v1/maintenance",
            headers=admin_hdr,
            json={"enabled": True},
        )
        assert m5.status_code == 200
        assert m5.json()["jobs_running"] == 1
        assert m5.json()["safe_to_reboot"] is False


def test_autoscaler_freezes_during_maintenance() -> None:
    cfg = AutoscalerConfig(
        min_workers=2,
        base_workers=4,
        max_workers=8,
        window_samples=1,
        scale_up_consecutive=1,
        pressure_consecutive=1,
        dry_run=False,
    )
    engine = AutoscalerEngine(cfg)
    workers = [
        ManagedWorkerState(
            worker_id=f"grh-{i}",
            index=i,
            status="online",
            drain_requested=False,
            active_job_id=f"job_{i}",
            active_stage="compiling",
        )
        for i in (1, 2, 3, 4)
    ]
    # Heavy queue + high RAM pressure, but maintenance_enabled=True -> MUST be noop
    sample = SignalSample(
        ts=1000.0,
        iso_time="2026-12-11T00:00:00Z",
        host_cpus=48,
        load1=45.0,
        cpu_busy_pct=95.0,
        mem_avail_gb=20.0,
        slice_ram_gb=230.0,
        slice_swap_gb=100.0,
        zram_data_gb=100.0,
        zram_phys_gb=50.0,
        zram_ratio=2.0,
        disk_swap_mb=0.0,
        jobs_queued=25,
        jobs_running=4,
        oldest_queue_wait_s=600.0,
        workers=workers,
        provisioned_indices=[1, 2, 3, 4, 5, 6, 7, 8],
        maintenance_enabled=True,
    )
    decision = engine.evaluate(sample)
    assert decision.action == "noop"
    assert decision.reason == "maintenance_mode_active"
    assert decision.targets == []
