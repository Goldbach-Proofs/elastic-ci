"""Tests for resilient post-verdict cache uploads and concurrent Master HEAD verification."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from goldbach_ci.master.routes_worker import build_worker_router
from goldbach_ci.shared.config import MasterConfig, WorkerConfig
from goldbach_ci.shared.protocol import (
    ArtifactKind,
    CacheUploadedRequest,
    JobKind,
    JobMetrics,
    JobResultRequest,
    JobResultResponse,
    ResourceLimits,
    UploadedItem,
    PresignedGrant,
    Verdict,
    WorkerJwtClaims,
    WorkerLeaseResponse,
)
from goldbach_ci.worker.agent import WorkerAgent


class _FakeMasterStorage:
    def __init__(self, *, fail_keys: set[str] | None = None, delay_s: float = 0.02) -> None:
        self.fail_keys = fail_keys or set()
        self.delay_s = delay_s
        self.inflight = 0
        self.max_inflight = 0

    async def head(self, storage_key: str) -> tuple[bool, int]:
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            await asyncio.sleep(self.delay_s)
            if any(k in storage_key for k in self.fail_keys):
                raise RuntimeError("simulated OSS HEAD error")
            return True, 123
        finally:
            self.inflight -= 1


class _FakeMasterStore:
    def __init__(self) -> None:
        self.registered: list[dict[str, Any]] = []

    def get_job_row(self, job_id: str) -> dict[str, Any]:
        return {
            "job_id": job_id,
            "lease_token": "tok-1",
            "worker_id": "grh-1",
            "module": "Conjectures.Test",
            "kind": JobKind.VERIFY_PROOF.value,
        }

    def get_kv(self, key: str) -> str | None:
        return "snap-1" if key == "target_base_snapshot_id" else None

    def register_cache_object(self, **kwargs: Any) -> None:
        self.registered.append(kwargs)


@pytest.mark.asyncio
async def test_master_cache_uploaded_verifies_concurrently_and_isolates_head_errors() -> None:
    store = _FakeMasterStore()
    storage = _FakeMasterStorage(fail_keys={"k03"}, delay_s=0.03)
    runtime = SimpleNamespace(
        cache_storage_key=lambda kind, key, mod="": f"artifacts/{mod}/{key}.{kind.value}",
    )
    ctx = SimpleNamespace(
        cfg=MasterConfig(),
        store=store,
        storage=storage,
        repo=SimpleNamespace(),
        runtime=runtime,
        scheduler=SimpleNamespace(),
        require_worker=lambda: None,
        attach_worker_points=lambda *a, **kw: None,
        attach_job_points=lambda *a, **kw: None,
        attach_detail_points=lambda *a, **kw: None,
        apply_timeout_boost=lambda *a, **kw: None,
        list_jobs_filtered=lambda *a, **kw: None,
    )
    router = build_worker_router(ctx)  # type: ignore[arg-type]
    endpoint = next(r.endpoint for r in router.routes if getattr(r, "path", "") == "/api/worker/v1/jobs/{job_id}/cache-uploaded")

    items = [
        UploadedItem(
            cache_key=f"k{i:02d}",
            kind=ArtifactKind.OLEAN,
            module=f"Conjectures.M{i:02d}",
            size_bytes=123,
            sha256="a" * 64,
        )
        for i in range(24)
    ]
    req = CacheUploadedRequest(lease_token="tok-1", uploaded=items)
    claims = WorkerJwtClaims(sub="grh-1", tier="grh", jti="j1", iat=1, exp=9_999_999_999)

    resp = await endpoint("job_1", req, claims)
    assert resp.registered == 23
    assert resp.failed == ["k03"]
    assert len(store.registered) == 23
    # Must verify concurrently (capped at 16) rather than sequentially
    assert storage.max_inflight > 1
    assert storage.max_inflight <= 16


@pytest.mark.asyncio
async def test_worker_upload_cache_grants_chunks_and_isolates_put_errors(tmp_path: Path) -> None:
    cfg = WorkerConfig(
        work_dir=str(tmp_path / "work"),
        cache_dir=str(tmp_path / "cache"),
        base_dir=str(tmp_path / "base"),
        goal_env_dir=str(tmp_path / "goal"),
        worker_jwt="eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJncmgtMSIsInRpZXIiOiJncmgiLCJleHAiOjk5OTk5OTk5OTl9.sig",
    )
    agent = WorkerAgent(cfg)

    grants: list[PresignedGrant] = []
    paths: dict[tuple[str, ArtifactKind], Path] = {}
    for i in range(70):
        key = f"k{i:03d}"
        p = tmp_path / f"{key}.olean"
        p.write_bytes(b"abc")
        paths[(key, ArtifactKind.OLEAN)] = p
        grants.append(
            PresignedGrant(
                cache_key=key,
                kind=ArtifactKind.OLEAN,
                method="PUT",
                url=f"https://oss.example/{key}",
                headers={},
                expires_at=9_999_999_999,
            )
        )

    class _FakeExtClient:
        async def __aenter__(self) -> _FakeExtClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def put(self, url: str, **kwargs: Any) -> Any:
            if url.endswith("/k005"):
                raise RuntimeError("transient OSS PUT failure")
            return SimpleNamespace(status_code=200)

    posted_batches: list[tuple[int, float | None]] = []

    async def _fake_post(path: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float | None = None) -> Any:
        posted_batches.append((len(json["uploaded"]), timeout))
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None)

    agent._make_external_http_client = lambda timeout_s=600.0: _FakeExtClient()  # type: ignore[method-assign]
    agent._client = SimpleNamespace(post=_fake_post)  # type: ignore[assignment]

    await agent._upload_cache_grants("job_1", "tok-1", grants, paths)
    # 69 succeeded (k005 failed and was isolated), split into 64 + 5 with 180s timeout
    assert posted_batches == [(64, 180.0), (5, 180.0)]


@pytest.mark.asyncio
async def test_worker_post_verdict_cache_upload_failure_does_not_overwrite_verdict_and_still_prunes(
    tmp_path: Path,
) -> None:
    cfg = WorkerConfig(
        work_dir=str(tmp_path / "work"),
        cache_dir=str(tmp_path / "cache"),
        base_dir=str(tmp_path / "base"),
        goal_env_dir=str(tmp_path / "goal"),
        worker_jwt="eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJncmgtMSIsInRpZXIiOiJncmgiLCJleHAiOjk5OTk5OTk5OTl9.sig",
    )
    agent = WorkerAgent(cfg)

    result_posts: list[dict[str, Any]] = []

    async def _fake_post(path: str, *, json: dict[str, Any], headers: dict[str, str], **kwargs: Any) -> Any:
        if path.endswith("/result"):
            result_posts.append(json)
            resp_body = JobResultResponse(
                recorded=True,
                upload_grants=[
                    PresignedGrant(
                        cache_key="k1",
                        kind=ArtifactKind.OLEAN,
                        method="PUT",
                        url="https://oss.example/k1",
                        expires_at=9_999_999_999,
                    )
                ],
            ).model_dump(mode="json")
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: resp_body)
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"accepted_offset": 0})

    agent._client = SimpleNamespace(post=_fake_post)  # type: ignore[assignment]
    agent._run_proof_job = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            JobResultRequest(
                lease_token="tok-1",
                verdict=Verdict.ACCEPTED,
                metrics=JobMetrics(),
            ),
            {},
        )
    )
    agent._upload_cache_grants = AsyncMock(side_effect=TimeoutError("simulated cache-uploaded timeout"))  # type: ignore[method-assign]

    prune_calls = 0

    def _fake_prune() -> int:
        nonlocal prune_calls
        prune_calls += 1
        return 0

    agent.cache.prune_lru = _fake_prune  # type: ignore[method-assign]

    lease = WorkerLeaseResponse(
        job_id="job_test_post_verdict",
        lease_token="tok-1",
        attempt=1,
        kind=JobKind.VERIFY_PROOF,
        tier="grh",
        task_id="L-test",
        module="Conjectures.Test",
        lease_expires_at="2099-01-01T00:00:00+00:00",
        resource_limits=ResourceLimits(
            cpus=4,
            memory_mb=8192,
            compile_timeout_s=600,
            replay_timeout_s=600,
        ),
    )

    await agent._execute_leased_job(lease)

    # Exactly ONE /result POST (ACCEPTED) — never followed by a bogus worker_exception!
    assert len(result_posts) == 1
    assert result_posts[0]["verdict"] == "accepted"
    # LRU prune MUST still execute in finally!
    assert prune_calls == 1
