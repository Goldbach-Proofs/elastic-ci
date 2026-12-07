"""Tests for CI v4 branding/versioning, /ci/v4/* routes, and server-side paginated Admin job history."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from goldbach_ci import __version__
from goldbach_ci.master.app import create_app
from goldbach_ci.master.git_repo import ProofRepoManager
from goldbach_ci.shared.config import MasterConfig, StorageConfig
from goldbach_ci.shared.hashing import sha256_text


def _make_tar_gz(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, content in sorted(files.items()):
            raw = content.encode("utf-8")
            ti = tarfile.TarInfo(name=rel)
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_v4_version_routes_and_paginated_jobs(tmp_path: Path) -> None:
    cfg = MasterConfig(
        public_url="http://testserver",
        db_path=str(tmp_path / "master.sqlite"),
        logs_dir=str(tmp_path / "logs"),
        jwt_secret="j" * 40,
        admin_token="admin-secret-token",
        web_token="web-secret-token-1234",
        storage=StorageConfig(backend="local", local_dir=str(tmp_path / "storage")),
    )
    cfg.ensure_runtime_secrets()
    repo = ProofRepoManager(cfg.github_sync)
    repo.set_static_snapshot("abc12345", {})
    app = create_app(cfg, repo=repo, start_loops=False)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Version aligned to 4.0.0-beta.1 & public status includes high-signal analytics
        st = await client.get("/api/public/v1/status")
        assert st.status_code == 200
        body = st.json()
        assert body["service_version"] == "4.0.0-beta.1"
        assert __version__ == "4.0.0-beta.1"
        assert len(body["hourly_24h"]) == 24
        assert body["error_breakdown_24h"] == []
        assert body["cache_pool_objects"] == 0
        assert "compile_p50_ms" in body["stage_latency_24h"]

        # 2. Submit 5 jobs via /ci/v4/jobs
        stmt = "1 + 1 = 2"
        for i in range(5):
            mod = f"Conjectures.Goldbach.PageTest{i}"
            entry = f"lean/Conjectures/Goldbach/PageTest{i}.lean"
            bundle = _make_tar_gz({entry: f"import Mathlib\ntheorem {mod} : 1 + 1 = 2 := rfl\n"})
            meta = {
                "job_id": f"v4-page-{i}",
                "task_id": f"L-goldbach-page-{i}",
                "kind": "verify_proof",
                "tier": "standard",
                "module": mod,
                "entry_file": entry,
                "frozen_statement": stmt,
                "statement_sha256": sha256_text(stmt),
                "submitter": "alice" if i < 3 else "bob",
                "submitted_at": datetime.now(UTC).isoformat(),
            }
            r = await client.post(
                "/ci/v4/jobs",
                data={"meta": json.dumps(meta)},
                files={"bundle": ("bundle.tar.gz", bundle, "application/gzip")},
                headers={"Authorization": f"Bearer {cfg.web_ingest_token}"},
            )
            assert r.status_code == 202, r.text

        # 3. Verify server-side pagination & search on /api/admin/v1/jobs
        adm = {"Authorization": f"Bearer {cfg.admin_token}"}
        p1 = (await client.get("/api/admin/v1/jobs?page=1&page_size=2", headers=adm)).json()
        assert p1["total"] == 5
        assert p1["page"] == 1
        assert p1["page_size"] == 2
        assert p1["total_pages"] == 3
        assert len(p1["items"]) == 2

        p3 = (await client.get("/api/admin/v1/jobs?page=3&page_size=2", headers=adm)).json()
        assert p3["page"] == 3
        assert len(p3["items"]) == 1

        q_bob = (await client.get("/api/admin/v1/jobs?page=1&page_size=10&q=bob", headers=adm)).json()
        assert q_bob["total"] == 2
        assert all(item["submitter"] == "bob" for item in q_bob["items"])

        # 4. Verify /ci/v4/jobs/{job_id} & /log
        d = await client.get("/ci/v4/jobs/v4-page-0", headers={"Authorization": f"Bearer {cfg.web_ingest_token}"})
        assert d.status_code == 200
        assert d.json()["job_id"] == "v4-page-0"
