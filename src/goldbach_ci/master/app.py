"""FastAPI application for Goldbach CI v4 Master: Web, Worker, LocalStorage, Admin API & Vue SPA."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..shared.config import MasterConfig
from ..shared.hashing import sha256_bytes, sha256_text, sign_local_storage_url, verify_local_storage_sig
from ..shared.policy import (
    MAX_BUNDLE_ARCHIVE_BYTES,
    is_grh_import,
    resolve_statement_imports,
    validate_bundle,
    validate_statement_text,
)
from ..shared.protocol import (
    AdminOverviewResponse,
    ArtifactKind,
    BaseSnapshotRefreshRequest,
    CacheGetRequest,
    CacheGetResponse,
    CacheUploadedRequest,
    CacheUploadedResponse,
    ErrorResponse,
    IssueTokenRequest,
    IssueTokenResponse,
    JobCancelRequest,
    JobCancelResponse,
    JobDetailResponse,
    JobKind,
    JobListResponse,
    JobLogAppendRequest,
    JobLogAppendResponse,
    JobLogReadResponse,
    JobMetrics,
    JobPhase,
    JobPhaseUpdateRequest,
    JobPhaseUpdateResponse,
    JobResultRequest,
    JobResultResponse,
    JobStatus,
    JobSubmitMeta,
    JobSubmitResponse,
    JobTimeoutBoostRequest,
    JobTimeoutBoostResponse,
    PublicStatusResponse,
    SourceGrant,
    TierTimeoutUpdateRequest,
    TimeoutBoostPolicyResponse,
    TimeoutBoostPolicyUpdateRequest,
    TrustLevel,
    Verdict,
    WorkerDrainRequest,
    WorkerHeartbeatRequest,
    WorkerHeartbeatResponse,
    WorkerJwtClaims,
    WorkerLeaseRequest,
    WorkerLeaseResponse,
    WorkerView,
    normalize_compile_profile,
)
from .db import MasterStore, parse_dt, utc_now
from .git_repo import ProofRepoManager
from .jwt_auth import JwtAuthError, issue_worker_jwt, verify_worker_jwt
from .scheduler import PROM_JOBS_FINISHED, PROM_JOBS_SUBMITTED, MasterRuntime
from .storage import LocalStorage, StorageBackend, build_storage

LOG = logging.getLogger("goldbach_ci.master")

_URL_QUERY_RE = re.compile(r"(https?://[^\s'\"<>?]+)\?[^\s'\"<>]+")


def _redact_log_urls(text: str) -> str:
    return _URL_QUERY_RE.sub(r"\1?<redacted>", text) if text else ""


def _extract_bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401, detail={"code": "missing_bearer", "message": "Authorization: Bearer required"}
        )
    return authorization[7:].strip()


def _err(status_code: int, code: str, message: str, details: Any = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=ErrorResponse(code=code, message=message, details=details).model_dump(mode="json"),
    )


def create_app(
    cfg: MasterConfig,
    *,
    store: MasterStore | None = None,
    storage: StorageBackend | None = None,
    repo: ProofRepoManager | None = None,
    start_loops: bool = True,
) -> FastAPI:
    master_store = store or MasterStore(Path(cfg.db_path), Path(cfg.logs_dir))
    master_storage = storage or build_storage(cfg)
    master_repo = repo or ProofRepoManager(cfg.github_sync)
    runtime = MasterRuntime(cfg, master_store, master_storage, master_repo)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_loops:
            await runtime.start_background_loops()
        try:
            yield
        finally:
            if start_loops:
                await runtime.stop_background_loops()
            if store is None:
                master_store.close()

    app = FastAPI(title="Goldbach CI v4 Master", version=__version__, lifespan=lifespan)
    app.state.cfg = cfg
    app.state.store = master_store
    app.state.storage = master_storage
    app.state.repo = master_repo
    app.state.runtime = runtime

    # ── Auth dependencies ─────────────────────────────────────────────

    def require_web(authorization: str | None = Header(default=None)) -> None:
        tok = _extract_bearer(authorization)
        if not cfg.web_ingest_token or not hmac.compare_digest(tok, cfg.web_ingest_token):
            raise HTTPException(status_code=401, detail={"code": "invalid_web_token", "message": "Invalid Web token"})

    def require_admin(authorization: str | None = Header(default=None)) -> None:
        tok = _extract_bearer(authorization)
        if not cfg.admin_token or not hmac.compare_digest(tok, cfg.admin_token):
            raise HTTPException(
                status_code=401, detail={"code": "invalid_admin_token", "message": "Invalid Admin token"}
            )

    def require_worker(authorization: str | None = Header(default=None)) -> WorkerJwtClaims:
        tok = _extract_bearer(authorization)
        try:
            return verify_worker_jwt(tok, cfg.jwt_secret)
        except JwtAuthError as exc:
            raise HTTPException(status_code=401, detail={"code": "invalid_worker_jwt", "message": str(exc)}) from exc

    # ── Health & Public Status ────────────────────────────────────────

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "service": "goldbach-ci-master", "time": utc_now().isoformat()}

    @app.get("/api/public/v1/status", response_model=PublicStatusResponse)
    async def public_status() -> PublicStatusResponse:
        return master_store.build_status(list(cfg.tiers.keys()), admin=False)

    async def _attach_worker_points(views: list[WorkerView]) -> list[WorkerView]:
        tids = [v.active_job_task_id for v in views if v.active_job_task_id]
        if not tids:
            return views
        pts_map = await runtime.resolve_task_points(tids)
        return [
            v.model_copy(update={"active_job_points": pts_map.get(v.active_job_task_id)})
            if v.active_job_task_id and v.active_job_task_id in pts_map
            else v
            for v in views
        ]

    async def _attach_job_points(resp: JobListResponse) -> JobListResponse:
        tids = [j.task_id for j in resp.items if j.task_id]
        if not tids:
            return resp
        pts_map = await runtime.resolve_task_points(tids)
        return resp.model_copy(
            update={
                "items": [
                    j.model_copy(update={"task_points": pts_map.get(j.task_id)}) if j.task_id in pts_map else j
                    for j in resp.items
                ]
            }
        )

    async def _attach_detail_points(detail: JobDetailResponse) -> JobDetailResponse:
        limits = runtime.effective_limits(
            detail.tier,
            None,
            None,
            submitter=detail.submitter,
            extra_compile_timeout_s=detail.extra_compile_timeout_s,
            extra_replay_timeout_s=detail.extra_replay_timeout_s,
        )
        upd: dict[str, Any] = {
            "effective_compile_timeout_s": limits.compile_timeout_s,
            "effective_replay_timeout_s": limits.replay_timeout_s,
            "effective_job_timeout_s": limits.effective_job_timeout_s(),
        }
        if detail.task_id:
            pts_map = await runtime.resolve_task_points([detail.task_id])
            if detail.task_id in pts_map:
                upd["task_points"] = pts_map[detail.task_id]
        return detail.model_copy(update=upd)

    def _apply_timeout_boost_common(
        job_id: str,
        req: JobTimeoutBoostRequest,
        *,
        source: str,
        actor: str,
    ) -> JobTimeoutBoostResponse:
        if req.extra_compile_timeout_s is not None and req.add_compile_timeout_s > 0:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_timeout_boost",
                    "message": "specify either add_compile_timeout_s or extra_compile_timeout_s, not both",
                },
            )
        if req.extra_replay_timeout_s is not None and req.add_replay_timeout_s > 0:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_timeout_boost",
                    "message": "specify either add_replay_timeout_s or extra_replay_timeout_s, not both",
                },
            )
        pol = runtime.get_timeout_boost_config()
        if source != "admin" and not pol.enabled:
            raise HTTPException(
                status_code=422,
                detail={"code": "timeout_boost_disabled", "message": "timeout boost is currently disabled by CI policy"},
            )
        existing = master_store.get_job_row(job_id)
        if existing is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})

        tier = str(existing["tier"])
        max_ec, max_er = runtime.tier_timeout_boost_bounds(tier, pol)
        row, applied, idem_replay, err_code, err_msg = master_store.apply_job_timeout_boost(
            job_id=job_id,
            source=source,
            actor=actor,
            add_compile_timeout_s=req.add_compile_timeout_s,
            add_replay_timeout_s=req.add_replay_timeout_s,
            extra_compile_timeout_s=req.extra_compile_timeout_s,
            extra_replay_timeout_s=req.extra_replay_timeout_s,
            reason=req.reason,
            idempotency_key=req.idempotency_key,
            max_extra_compile_s=max_ec,
            max_extra_replay_s=max_er,
        )
        if err_code is not None or row is None:
            status_code = 404 if err_code == "job_not_found" else 409 if err_code in (
                "job_already_terminal",
                "compile_phase_already_passed",
            ) else 422
            raise HTTPException(status_code=status_code, detail={"code": err_code, "message": err_msg})

        limits = runtime.effective_limits(
            row["tier"],
            None,
            None,
            submitter=str(row.get("submitter") or ""),
            extra_compile_timeout_s=int(row.get("extra_compile_timeout_s") or 0),
            extra_replay_timeout_s=int(row.get("extra_replay_timeout_s") or 0),
        )
        return JobTimeoutBoostResponse(
            job_id=row["job_id"],
            status=JobStatus(row["status"]),
            phase=JobPhase(row.get("phase") or JobPhase.QUEUED.value),
            applied=applied,
            idempotent_replay=idem_replay,
            extra_compile_timeout_s=int(row.get("extra_compile_timeout_s") or 0),
            extra_replay_timeout_s=int(row.get("extra_replay_timeout_s") or 0),
            effective_compile_timeout_s=limits.compile_timeout_s,
            effective_replay_timeout_s=limits.replay_timeout_s,
            effective_job_timeout_s=limits.effective_job_timeout_s(),
            timeout_boost_reason=str(row.get("timeout_boost_reason") or ""),
        )

    @app.get("/api/public/v1/policy/timeout-boost", response_model=TimeoutBoostPolicyResponse)
    async def public_timeout_boost_policy() -> TimeoutBoostPolicyResponse:
        return runtime.build_timeout_boost_policy_response()

    @app.get("/api/public/v1/workers", response_model=list[WorkerView])
    async def public_workers() -> list[WorkerView]:
        views = await _attach_worker_points(master_store.list_workers(cfg.tiers))
        return [v.model_copy(update={"jti": ""}) for v in views]

    _VALID_JOB_SORTS = {"created_desc", "created_asc", "points_desc", "points_asc"}

    def _normalize_iso_utc(raw: str | None) -> str | None:
        if not raw or not raw.strip():
            return None
        s = raw.strip()
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        else:
            dt = dt.astimezone(UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    async def _list_jobs_filtered(
        *,
        status: str | None,
        kind: str | None,
        tier: str | None,
        worker_id: str | None,
        submitter: str | None,
        task_id: str | None,
        q: str | None,
        since_hours: float | None,
        created_after: str | None,
        created_before: str | None,
        sort: str,
        page: int | None,
        page_size: int | None,
        limit: int,
        offset: int,
    ) -> JobListResponse:
        eff_limit = page_size if page_size is not None else limit
        eff_offset = ((page - 1) * eff_limit) if page is not None else offset
        eff_sort = sort if sort in _VALID_JOB_SORTS else "created_desc"
        eff_after = _normalize_iso_utc(created_after)
        if eff_after is None and since_hours is not None and since_hours > 0:
            eff_after = (utc_now() - timedelta(hours=since_hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        eff_before = _normalize_iso_utc(created_before)
        pts_lookup: dict[str, int] | None = None
        if eff_sort in ("points_desc", "points_asc"):
            pts_lookup = await runtime.get_known_task_points()
        res = master_store.list_jobs(
            status=status,
            kind=kind,
            tier=tier,
            worker_id=worker_id,
            submitter=submitter,
            task_id=task_id,
            q=q,
            created_after=eff_after,
            created_before=eff_before,
            sort=eff_sort,
            points_lookup=pts_lookup,
            limit=eff_limit,
            offset=eff_offset,
        )
        return await _attach_job_points(res)

    @app.get("/api/public/v1/jobs", response_model=JobListResponse)
    async def public_list_jobs(
        status: str | None = None,
        kind: str | None = None,
        tier: str | None = None,
        worker_id: str | None = None,
        submitter: str | None = None,
        task_id: str | None = None,
        q: str | None = None,
        since_hours: float | None = Query(default=None, gt=0, le=720),
        created_after: str | None = None,
        created_before: str | None = None,
        sort: str = Query(default="created_desc"),
        page: int | None = Query(default=None, ge=1),
        page_size: int | None = Query(default=None, ge=1, le=200),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> JobListResponse:
        return await _list_jobs_filtered(
            status=status,
            kind=kind,
            tier=tier,
            worker_id=worker_id,
            submitter=submitter,
            task_id=task_id,
            q=q,
            since_hours=since_hours,
            created_after=created_after,
            created_before=created_before,
            sort=sort,
            page=page,
            page_size=page_size,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/public/v1/jobs/{job_id}", response_model=JobDetailResponse)
    async def public_get_job(job_id: str) -> JobDetailResponse:
        detail = master_store.get_job_detail(job_id)
        if detail is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        detail = await _attach_detail_points(detail)
        return detail.model_copy(
            update={
                "diagnostic": _redact_log_urls(detail.diagnostic),
                "archive_error": None,
                "submission_dag": {},
                "external_dag": {},
            }
        )

    @app.get("/api/public/v1/jobs/{job_id}/log", response_model=JobLogReadResponse)
    async def public_get_job_log(
        job_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=131_072, ge=1, le=524_288),
    ) -> JobLogReadResponse:
        res = master_store.read_job_log(job_id, offset=offset, limit=limit)
        if res is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        content, next_offset, total_bytes, finished = res
        return JobLogReadResponse(
            job_id=job_id,
            offset=offset,
            next_offset=next_offset,
            total_bytes=total_bytes,
            content=_redact_log_urls(content),
            finished=finished,
        )

    @app.get("/metrics")
    async def prometheus_metrics() -> Response:
        return PlainTextResponse(runtime.export_prometheus_metrics(), media_type="text/plain; version=0.0.4")

    # ── Pathway 1: Web <-> Master (/ci/v4/*) ─────────────────────────

    @app.post("/ci/v4/jobs", dependencies=[Depends(require_web)])
    async def submit_job(
        meta: str = Form(...),
        bundle: UploadFile | None = File(default=None),
    ) -> Response:
        t0 = time.monotonic()
        try:
            parsed = JobSubmitMeta.model_validate_json(meta)
        except Exception as exc:
            return _err(422, "invalid_meta_json", f"meta must be valid JobSubmitMeta JSON: {exc}")

        if parsed.tier not in cfg.tiers:
            if not (cfg.route_all_to_grh and parsed.tier == "standard" and cfg.grh_tier in cfg.tiers):
                return _err(422, "tier_not_found", f"unknown tier {parsed.tier!r}; configured: {sorted(cfg.tiers)}")
        try:
            norm_compile_profile = normalize_compile_profile(parsed.compile_profile)
        except ValueError as exc:
            return _err(422, "invalid_compile_profile", str(exc))

        # Idempotent check before unpacking
        existing = master_store.get_job_row(parsed.job_id)
        if existing is not None:
            ex_ec = int(existing.get("extra_compile_timeout_s") or 0)
            ex_er = int(existing.get("extra_replay_timeout_s") or 0)
            ex_lim = runtime.effective_limits(
                existing["tier"],
                None,
                None,
                submitter=str(existing.get("submitter") or ""),
                extra_compile_timeout_s=ex_ec,
                extra_replay_timeout_s=ex_er,
            )
            resp = JobSubmitResponse(
                job_id=existing["job_id"],
                status=JobStatus(existing["status"]),
                phase=JobPhase(existing.get("phase") or JobPhase.QUEUED.value),
                tier=existing["tier"],
                bundle_sha256=existing["bundle_sha256"],
                file_count=int(existing["file_count"]),
                external_imports=sorted(json.loads(existing["external_dag_json"] or "{}").keys()),
                extra_compile_timeout_s=ex_ec,
                extra_replay_timeout_s=ex_er,
                effective_compile_timeout_s=ex_lim.compile_timeout_s,
                effective_replay_timeout_s=ex_lim.replay_timeout_s,
                effective_job_timeout_s=ex_lim.effective_job_timeout_s(),
                guard_ms=0,
                queued_at=parse_dt(existing["created_at"]) or utc_now(),
            )
            return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))

        # Verify statement integrity & static guardrails
        if sha256_text(parsed.frozen_statement) != parsed.statement_sha256.lower():
            return _err(422, "statement_sha256_mismatch", "frozen_statement SHA-256 does not match statement_sha256")
        stmt_viols = validate_statement_text(parsed.frozen_statement)
        if stmt_viols:
            return _err(422, "static_guard_failed", "statement failed static guard", [v.to_dict() for v in stmt_viols])

        bundle_key: str | None = None
        bundle_sha: str | None = None
        file_count = 0
        submission_dag: dict[str, list[str]] = {}
        external_dag: dict[str, list[str]] = {}
        ext_hashes: dict[str, str] = {}
        uses_grh = any(is_grh_import(imp) for imp in parsed.statement_imports)
        has_community_deps = False
        snap = master_repo.snapshot
        target_main_sha = snap.main_sha

        if parsed.kind == "check_statement":
            stmt_res = resolve_statement_imports(parsed.statement_imports, snap.community_graph)
            if not stmt_res.ok:
                if snap.main_sha is None and all(v.code == "unknown_external_import" for v in stmt_res.violations):
                    return _err(
                        503,
                        "repo_unavailable",
                        "proof repository snapshot is not yet ready; retry shortly",
                        [v.to_dict() for v in stmt_res.violations],
                    )
                return _err(
                    422,
                    "static_guard_failed",
                    f"statement_imports failed static guard ({len(stmt_res.violations)} violation(s))",
                    [v.to_dict() for v in stmt_res.violations],
                )
            external_dag = stmt_res.external_dag
            ext_hashes = {mod: snap.module_sha256[mod] for mod in external_dag if mod in snap.module_sha256}
            uses_grh = stmt_res.uses_grh
            has_community_deps = stmt_res.has_community_deps
        elif parsed.kind in ("verify_proof", "refute"):
            if bundle is None:
                return _err(422, "missing_bundle", f"kind={parsed.kind} requires a .tar.gz bundle file")
            raw_archive = await bundle.read(MAX_BUNDLE_ARCHIVE_BYTES + 1)
            if len(raw_archive) > MAX_BUNDLE_ARCHIVE_BYTES:
                return _err(413, "archive_too_large", f"bundle exceeds {MAX_BUNDLE_ARCHIVE_BYTES} bytes")
            actual_sha = sha256_bytes(raw_archive)
            if parsed.bundle_sha256 and actual_sha != parsed.bundle_sha256.lower():
                return _err(422, "bundle_sha256_mismatch", f"expected {parsed.bundle_sha256}, got {actual_sha}")

            guard = validate_bundle(
                raw_archive,
                expected_module=parsed.module,
                expected_entry_file=parsed.entry_file,
                main_community_graph=snap.community_graph,
            )
            if not guard.ok:
                if snap.main_sha is None and all(v.code == "unknown_external_import" for v in guard.violations):
                    return _err(
                        503,
                        "repo_unavailable",
                        "proof repository snapshot is not yet ready; retry shortly",
                        [v.to_dict() for v in guard.violations],
                    )
                return _err(
                    422,
                    "static_guard_failed",
                    f"bundle failed static guard ({len(guard.violations)} violation(s))",
                    [v.to_dict() for v in guard.violations],
                )
            bundle_sha = actual_sha
            bundle_key = f"bundles/{parsed.job_id}/{actual_sha}.tar.gz"
            await master_storage.put_bytes(bundle_key, raw_archive)
            file_count = len(guard.files or {})
            submission_dag = guard.submission_dag or {}
            external_dag = dict(guard.external_dag or {})
            uses_grh = uses_grh or guard.uses_grh
            if parsed.statement_imports:
                stmt_res = resolve_statement_imports(parsed.statement_imports, snap.community_graph)
                if not stmt_res.ok:
                    if snap.main_sha is None and all(v.code == "unknown_external_import" for v in stmt_res.violations):
                        return _err(
                            503,
                            "repo_unavailable",
                            "proof repository snapshot is not yet ready; retry shortly",
                            [v.to_dict() for v in stmt_res.violations],
                        )
                    return _err(
                        422,
                        "static_guard_failed",
                        f"statement_imports failed static guard ({len(stmt_res.violations)} violation(s))",
                        [v.to_dict() for v in stmt_res.violations],
                    )
                for mod_k, deps_v in stmt_res.external_dag.items():
                    if mod_k not in external_dag:
                        external_dag[mod_k] = list(deps_v)
                    else:
                        external_dag[mod_k] = list(dict.fromkeys([*external_dag[mod_k], *deps_v]))
                uses_grh = uses_grh or stmt_res.uses_grh
            ext_hashes = {mod: snap.module_sha256[mod] for mod in external_dag if mod in snap.module_sha256}
            has_community_deps = bool(external_dag)

        # Tier routing for check_statement (by actual transitive dependencies):
        # - Direct or transitive GRH imports (Main/Statements/Lib.*/New.*) -> grh
        # - Non-GRH community Conjectures.* imports -> grh when route_all_to_grh=True (avoid stranding
        #   in an unmanned/removed standard queue), otherwise standard (needs full dep compile budget)
        # - Pure base imports -> dedicated `statement` tier if configured & online; otherwise fall back
        #   to grh (when route_all_to_grh=True) or standard
        # For verify_proof/refute: when route_all_to_grh or uses_grh is True, route directly to grh_tier.
        effective_tier = parsed.tier
        if parsed.kind == "check_statement":
            if uses_grh and cfg.grh_tier in cfg.tiers:
                effective_tier = cfg.grh_tier
            elif has_community_deps:
                if cfg.route_all_to_grh and cfg.grh_tier in cfg.tiers:
                    effective_tier = cfg.grh_tier
                elif "standard" in cfg.tiers:
                    effective_tier = "standard"
                elif cfg.grh_tier in cfg.tiers:
                    effective_tier = cfg.grh_tier
                else:
                    effective_tier = parsed.tier
            elif cfg.statement_tier in cfg.tiers and master_store.has_online_worker(cfg.statement_tier):
                effective_tier = cfg.statement_tier
            elif cfg.route_all_to_grh and cfg.grh_tier in cfg.tiers:
                effective_tier = cfg.grh_tier
            elif parsed.tier == cfg.statement_tier and "standard" in cfg.tiers:
                effective_tier = "standard"
            else:
                effective_tier = parsed.tier
        elif (cfg.route_all_to_grh or uses_grh) and cfg.grh_tier in cfg.tiers:
            effective_tier = cfg.grh_tier

        boost_err = runtime.validate_submit_timeout_boost(
            kind=parsed.kind,
            tier=effective_tier,
            extra_compile_timeout_s=parsed.extra_compile_timeout_s,
            extra_replay_timeout_s=parsed.extra_replay_timeout_s,
        )
        if boost_err is not None:
            b_code, b_msg, b_details = boost_err
            return _err(422, b_code, b_msg, b_details or None)

        if target_main_sha:
            await asyncio.to_thread(master_repo.pin_commit, target_main_sha)

        guard_ms = int((time.monotonic() - t0) * 1000)
        row, created = master_store.create_job(
            job_id=parsed.job_id,
            task_id=parsed.task_id,
            kind=JobKind(parsed.kind),
            tier=effective_tier,
            module=parsed.module,
            entry_file=parsed.entry_file,
            frozen_statement=parsed.frozen_statement,
            statement_sha256=parsed.statement_sha256.lower(),
            statement_imports=parsed.statement_imports,
            submission_dag=submission_dag,
            external_dag=external_dag,
            external_sources_sha256=ext_hashes,
            submitter=parsed.submitter,
            submitter_github_id=parsed.submitter_github_id,
            submitted_at=parsed.submitted_at,
            model=parsed.model,
            harness=parsed.harness,
            harness_version=parsed.harness_version,
            callback_url=parsed.callback_url,
            bundle_key=bundle_key,
            bundle_sha256=bundle_sha,
            file_count=file_count,
            max_attempts=cfg.max_attempts,
            compile_profile=norm_compile_profile,
            extra_compile_timeout_s=parsed.extra_compile_timeout_s,
            extra_replay_timeout_s=parsed.extra_replay_timeout_s,
            timeout_boost_reason=parsed.timeout_boost_reason,
            target_main_sha=target_main_sha,
        )
        if created:
            PROM_JOBS_SUBMITTED.labels(tier=effective_tier, kind=parsed.kind).inc()
            if parsed.kind in (JobKind.VERIFY_PROOF.value, JobKind.REFUTE.value) and parsed.task_id:
                superseded_rows = master_store.cancel_superseded_jobs_for_submitter(
                    job_id=parsed.job_id,
                    task_id=parsed.task_id,
                    kind=JobKind(parsed.kind),
                    submitter=parsed.submitter,
                    submitter_github_id=parsed.submitter_github_id,
                    reason=f"superseded_by_new_submission:{parsed.job_id}",
                )
                for srow in superseded_rows:
                    runtime.enqueue_job_event(srow, "cancelled")
            runtime.notify_tier(effective_tier)

        eff_ec = int(row.get("extra_compile_timeout_s") or 0)
        eff_er = int(row.get("extra_replay_timeout_s") or 0)
        eff_lim = runtime.effective_limits(
            row["tier"],
            None,
            None,
            submitter=str(row.get("submitter") or ""),
            extra_compile_timeout_s=eff_ec,
            extra_replay_timeout_s=eff_er,
        )
        resp = JobSubmitResponse(
            job_id=row["job_id"],
            status=JobStatus(row["status"]),
            phase=JobPhase(row.get("phase") or JobPhase.QUEUED.value),
            tier=row["tier"],
            uses_grh=uses_grh,
            bundle_sha256=row["bundle_sha256"],
            file_count=int(row["file_count"]),
            external_imports=sorted(external_dag.keys()),
            extra_compile_timeout_s=eff_ec,
            extra_replay_timeout_s=eff_er,
            effective_compile_timeout_s=eff_lim.compile_timeout_s,
            effective_replay_timeout_s=eff_lim.replay_timeout_s,
            effective_job_timeout_s=eff_lim.effective_job_timeout_s(),
            guard_ms=guard_ms,
            queued_at=parse_dt(row["created_at"]) or utc_now(),
        )
        return JSONResponse(status_code=202 if created else 200, content=resp.model_dump(mode="json"))

    @app.get("/ci/v4/policy/timeout-boost", dependencies=[Depends(require_web)], response_model=TimeoutBoostPolicyResponse)
    async def web_timeout_boost_policy() -> TimeoutBoostPolicyResponse:
        return runtime.build_timeout_boost_policy_response()

    @app.get("/ci/v4/jobs/{job_id}", dependencies=[Depends(require_web)], response_model=JobDetailResponse)
    async def web_get_job(job_id: str) -> JobDetailResponse:
        detail = master_store.get_job_detail(job_id)
        if detail is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        limits = runtime.effective_limits(
            detail.tier,
            None,
            None,
            submitter=detail.submitter,
            extra_compile_timeout_s=detail.extra_compile_timeout_s,
            extra_replay_timeout_s=detail.extra_replay_timeout_s,
        )
        return detail.model_copy(
            update={
                "effective_compile_timeout_s": limits.compile_timeout_s,
                "effective_replay_timeout_s": limits.replay_timeout_s,
                "effective_job_timeout_s": limits.effective_job_timeout_s(),
            }
        )

    @app.post(
        "/ci/v4/jobs/{job_id}/timeout-boost",
        dependencies=[Depends(require_web)],
        response_model=JobTimeoutBoostResponse,
    )
    async def web_timeout_boost_job(job_id: str, req: JobTimeoutBoostRequest) -> JobTimeoutBoostResponse:
        return _apply_timeout_boost_common(job_id, req, source="web", actor="goldbach-web")

    @app.get("/ci/v4/jobs/{job_id}/log", dependencies=[Depends(require_web)], response_model=JobLogReadResponse)
    async def web_get_job_log(
        job_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=131_072, ge=1, le=524_288),
    ) -> JobLogReadResponse:
        res = master_store.read_job_log(job_id, offset=offset, limit=limit)
        if res is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        content, next_offset, total_bytes, finished = res
        return JobLogReadResponse(
            job_id=job_id,
            offset=offset,
            next_offset=next_offset,
            total_bytes=total_bytes,
            content=content,
            finished=finished,
        )

    @app.post("/ci/v4/jobs/{job_id}/cancel", dependencies=[Depends(require_web)], response_model=JobCancelResponse)
    async def web_cancel_job(job_id: str, req: JobCancelRequest) -> JobCancelResponse:
        row, cancelled = master_store.cancel_job(job_id, req.reason)
        if row is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        if cancelled:
            runtime.enqueue_job_event(row, "cancelled")
            if int(row.get("extra_compile_timeout_s") or 0) > 0 or int(row.get("extra_replay_timeout_s") or 0) > 0:
                runtime.notify_all_tiers()
        return JobCancelResponse(
            job_id=job_id,
            status=JobStatus(row["status"]),
            phase=JobPhase(row.get("phase") or JobPhase.CANCELLED.value),
            cancelled=cancelled,
        )

    # ── Pathway 2: Worker <-> Master (/api/worker/v1/*) ───────────────

    @app.post("/api/worker/v1/heartbeat", response_model=WorkerHeartbeatResponse)
    async def worker_heartbeat(
        req: WorkerHeartbeatRequest,
        claims: WorkerJwtClaims = Depends(require_worker),
    ) -> WorkerHeartbeatResponse:
        cancel_jobs, drain = master_store.record_heartbeat(claims, req, lease_timeout_s=cfg.lease_timeout_s)
        active_job_limits: dict[str, Any] = {}
        for aj in req.active_jobs:
            if aj.job_id in cancel_jobs:
                continue
            jrow = master_store.get_job_row(aj.job_id)
            if jrow is None or jrow.get("lease_token") != aj.lease_token or jrow.get("worker_id") != claims.sub:
                continue
            ec = int(jrow.get("extra_compile_timeout_s") or 0)
            er = int(jrow.get("extra_replay_timeout_s") or 0)
            if ec > 0 or er > 0:
                active_job_limits[aj.job_id] = runtime.effective_limits(
                    claims.tier,
                    req.worker_cpu_limit,
                    req.worker_mem_limit_mb,
                    submitter=str(jrow.get("submitter") or ""),
                    extra_compile_timeout_s=ec,
                    extra_replay_timeout_s=er,
                )
        target_snap = master_store.get_target_base_snapshot()
        if target_snap is not None and req.base_snapshot_id != target_snap.snapshot_id:
            snap_key = f"snapshots/base/{target_snap.snapshot_id}.tar.zst"
            grant = master_storage.presign_get(
                snap_key,
                cache_key=target_snap.snapshot_id,
                kind=ArtifactKind.BASE_SNAPSHOT,
                size_bytes=target_snap.size_bytes,
                sha256=target_snap.sha256,
                ttl_s=cfg.storage.presign_ttl_seconds,
            )
            target_snap = target_snap.model_copy(update={"get_url": grant.url})
        return WorkerHeartbeatResponse(
            server_time=utc_now(),
            lease_extended_s=cfg.lease_timeout_s,
            cancel_jobs=cancel_jobs,
            active_job_limits=active_job_limits,
            drain=drain,
            target_base_snapshot=target_snap,
            master_version=__version__,
        )

    @app.post("/api/worker/v1/jobs/lease")
    async def worker_lease(
        req: WorkerLeaseRequest,
        wait: int = Query(default=20, ge=0, le=30),
        claims: WorkerJwtClaims = Depends(require_worker),
    ) -> Response:
        row = await runtime.wait_for_lease(
            worker_id=claims.sub,
            tier=claims.tier,
            base_snapshot_id=req.base_snapshot_id,
            wait_seconds=wait,
        )
        if row is None:
            return Response(status_code=204)

        bundle_url: str | None = None
        if row.get("bundle_key"):
            grant = master_storage.presign_get(
                row["bundle_key"],
                cache_key=row["bundle_sha256"] or row["job_id"],
                sha256=row["bundle_sha256"],
                ttl_s=cfg.storage.presign_ttl_seconds,
            )
            bundle_url = grant.url

        limits = runtime.effective_limits(
            claims.tier,
            req.max_cpus,
            req.max_memory_mb,
            submitter=str(row.get("submitter") or ""),
            extra_compile_timeout_s=int(row.get("extra_compile_timeout_s") or 0),
            extra_replay_timeout_s=int(row.get("extra_replay_timeout_s") or 0),
        )
        lease_exp = datetime.fromtimestamp(float(row["lease_expires_at"]), tz=UTC)
        resp = WorkerLeaseResponse(
            job_id=row["job_id"],
            attempt=int(row["attempt"]),
            kind=JobKind(row["kind"]),
            task_id=row["task_id"],
            tier=row["tier"],
            compile_profile=row.get("compile_profile"),
            lease_token=row["lease_token"],
            lease_expires_at=lease_exp,
            module=row["module"],
            entry_file=row["entry_file"],
            frozen_statement=row["frozen_statement"],
            statement_sha256=row["statement_sha256"],
            statement_imports=json.loads(row["statement_imports_json"] or "[]"),
            submission_dag=json.loads(row["submission_dag_json"] or "{}"),
            external_dag=json.loads(row["external_dag_json"] or "{}"),
            external_sources_sha256=json.loads(row["external_sources_sha256_json"] or "{}"),
            bundle_get_url=bundle_url,
            bundle_sha256=row["bundle_sha256"],
            target_main_sha=row["target_main_sha"],
            resource_limits=limits,
            remote_cache_enabled=cfg.cache.remote_sync,
        )
        return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))

    @app.post("/api/worker/v1/jobs/{job_id}/cache-get", response_model=CacheGetResponse)
    async def worker_cache_get(
        job_id: str,
        req: CacheGetRequest,
        claims: WorkerJwtClaims = Depends(require_worker),
    ) -> CacheGetResponse:
        row = master_store.get_job_row(job_id)
        if row is None or row["lease_token"] != req.lease_token or row["worker_id"] != claims.sub:
            raise HTTPException(
                status_code=403, detail={"code": "invalid_lease", "message": "Invalid or expired lease"}
            )

        grants = []
        missing_modules: list[str] = []
        seen_missing: set[str] = set()
        for item in req.items:
            if item.kind in (ArtifactKind.LECK_RECORD, ArtifactKind.LECK_OBJECT) and claims.trust != TrustLevel.TRUSTED:
                continue
            if cfg.cache.remote_sync:
                cached = master_store.lookup_cache_object(item.cache_key, item.kind)
            else:
                cached = None
            if cached is not None:
                grants.append(
                    master_storage.presign_get(
                        cached["storage_key"],
                        cache_key=item.cache_key,
                        kind=item.kind,
                        size_bytes=int(cached["size_bytes"]),
                        sha256=cached["sha256"],
                        ttl_s=cfg.storage.presign_ttl_seconds,
                    )
                )
                # Opportunistically attach paired Leck replay bundle right next to .olean for trusted workers
                if (
                    item.kind == ArtifactKind.OLEAN
                    and cfg.cache.remote_sync
                    and claims.trust == TrustLevel.TRUSTED
                ):
                    leck_cached = master_store.lookup_cache_object(item.cache_key, ArtifactKind.LECK_RECORD)
                    if leck_cached is not None:
                        grants.append(
                            master_storage.presign_get(
                                leck_cached["storage_key"],
                                cache_key=item.cache_key,
                                kind=ArtifactKind.LECK_RECORD,
                                size_bytes=int(leck_cached["size_bytes"]),
                                sha256=leck_cached["sha256"],
                                ttl_s=cfg.storage.presign_ttl_seconds,
                            )
                        )
            elif item.kind == ArtifactKind.OLEAN and item.module not in seen_missing:
                seen_missing.add(item.module)
                missing_modules.append(item.module)

        job_sha = (row.get("target_main_sha") or "").strip() or None
        expected_hashes: dict[str, str] = json.loads(row.get("external_sources_sha256_json") or "{}")
        missing_sources: list[SourceGrant] = []
        exp = int(time.time()) + cfg.storage.presign_ttl_seconds
        for mod in missing_modules:
            src = master_repo.read_module_source(mod, commit_sha=job_sha)
            if src is None:
                LOG.warning("Pinned source unavailable for job %s module %s at commit %s", job_id, mod, job_sha)
                continue
            rel, raw, digest = src
            expected_sha = expected_hashes.get(mod)
            if expected_sha and digest != expected_sha:
                LOG.warning(
                    "Pinned source digest mismatch for job %s module %s at commit %s: expected=%s actual=%s",
                    job_id,
                    mod,
                    job_sha,
                    expected_sha,
                    digest,
                )
                continue
            # Sign an on-demand read URL directly served by Master from proof-repo.git at exact pinned commit
            src_key = f"__repo_source__/{job_sha}/{mod}" if job_sha else f"__repo_source__/{mod}"
            url = sign_local_storage_url(
                cfg.public_url,
                cfg.jwt_secret or "dev-local-storage-secret",
                method="GET",
                storage_key=src_key,
                expires_at_ts=exp,
            )
            missing_sources.append(
                SourceGrant(
                    module=mod,
                    relpath=rel,
                    sha256=digest,
                    size_bytes=len(raw),
                    url=url,
                    expires_at=datetime.fromtimestamp(exp, tz=UTC),
                )
            )
        return CacheGetResponse(grants=grants, missing_sources=missing_sources)

    @app.post("/api/worker/v1/jobs/{job_id}/phase", response_model=JobPhaseUpdateResponse)
    async def worker_update_phase(
        job_id: str,
        req: JobPhaseUpdateRequest,
        claims: WorkerJwtClaims = Depends(require_worker),
    ) -> JobPhaseUpdateResponse:
        row, err = master_store.update_job_phase(
            job_id=job_id,
            worker_id=claims.sub,
            lease_token=req.lease_token,
            phase=req.phase,
            detail=req.detail,
            lease_timeout_s=cfg.lease_timeout_s,
        )
        if err or row is None:
            raise HTTPException(status_code=403, detail={"code": err or "invalid_lease", "message": err or "invalid lease"})

        # Emit a lightweight milestone webhook when Lean compilation succeeds (before Leck replay)
        if req.phase == JobPhase.COMPILED:
            partial = JobMetrics(
                cache_fetch_ms=req.cache_fetch_ms or 0,
                dep_compile_ms=req.dep_compile_ms or 0,
                compile_ms=req.compile_ms or 0,
                peak_mem_mb=req.peak_mem_mb or 0.0,
                file_count=int(row["file_count"]),
            )
            runtime.enqueue_job_event(row, "phase", partial_metrics=partial)

        return JobPhaseUpdateResponse(
            accepted=True,
            phase=req.phase,
            lease_extended_s=cfg.lease_timeout_s,
        )

    @app.post("/api/worker/v1/jobs/{job_id}/logs", response_model=JobLogAppendResponse)
    async def worker_append_log(
        job_id: str,
        req: JobLogAppendRequest,
        claims: WorkerJwtClaims = Depends(require_worker),
    ) -> JobLogAppendResponse:
        accepted_offset, truncated, err = master_store.append_job_log(
            job_id=job_id,
            worker_id=claims.sub,
            lease_token=req.lease_token,
            offset=req.offset,
            chunk=req.chunk,
            max_bytes=cfg.max_job_log_bytes,
        )
        if err:
            raise HTTPException(status_code=403, detail={"code": err, "message": err})
        return JobLogAppendResponse(accepted_offset=accepted_offset, truncated=truncated)

    @app.post("/api/worker/v1/jobs/{job_id}/result", response_model=JobResultResponse)
    async def worker_result(
        job_id: str,
        req: JobResultRequest,
        claims: WorkerJwtClaims = Depends(require_worker),
    ) -> JobResultResponse:
        row, err, transitioned = master_store.record_job_result(
            job_id=job_id,
            worker_id=claims.sub,
            lease_token=req.lease_token,
            verdict=req.verdict,
            error_code=req.error_code,
            diagnostic=req.diagnostic,
            manifest=req.manifest,
            metrics=req.metrics,
        )
        if err or row is None:
            raise HTTPException(
                status_code=403, detail={"code": err or "invalid_lease", "message": err or "invalid lease"}
            )
        if not transitioned:
            return JobResultResponse(recorded=False, upload_grants=[])

        PROM_JOBS_FINISHED.labels(tier=row["tier"], verdict=req.verdict.value).inc()
        if (
            req.new_base_snapshot is not None
            and row["kind"] == JobKind.BUILD_BASE_SNAPSHOT.value
            and req.verdict == Verdict.ACCEPTED
        ):
            master_store.set_kv(f"pending_base_snap:{job_id}", req.new_base_snapshot.model_dump_json())

        grants = runtime.issue_upload_grants_for_result(
            job_row=row,
            verdict=req.verdict,
            artifacts=req.new_artifacts,
            trust=claims.trust,
        )
        runtime.enqueue_job_event(row, "completed")
        if int(row.get("extra_compile_timeout_s") or 0) > 0 or int(row.get("extra_replay_timeout_s") or 0) > 0:
            runtime.notify_all_tiers()
        # NOTE: Do NOT cancel competing submitters' queued/running jobs on ACCEPTED!
        # Goldbach Desk runs a 1-hour shared reward pool window after the first ACCEPTED proof;
        # other submitters who are already queued/compiling/replaying must finish and receive shared points.
        return JobResultResponse(recorded=True, upload_grants=grants)

    @app.post("/api/worker/v1/jobs/{job_id}/cache-uploaded", response_model=CacheUploadedResponse)
    async def worker_cache_uploaded(
        job_id: str,
        req: CacheUploadedRequest,
        claims: WorkerJwtClaims = Depends(require_worker),
    ) -> CacheUploadedResponse:
        row = master_store.get_job_row(job_id)
        if row is None or row["lease_token"] != req.lease_token or row["worker_id"] != claims.sub:
            raise HTTPException(status_code=403, detail={"code": "invalid_lease", "message": "Invalid lease"})

        snap_id = master_store.get_kv("target_base_snapshot_id") or ""
        registered = 0
        failed: list[str] = []
        for item in req.uploaded:
            mod_name = item.module or row["module"]
            skey = runtime.cache_storage_key(item.kind, item.cache_key, item.module)
            exists, size = await master_storage.head(skey)
            if not exists or size != item.size_bytes:
                failed.append(item.cache_key)
                continue
            master_store.register_cache_object(
                cache_key=item.cache_key,
                kind=item.kind,
                module=mod_name,
                base_snapshot_id=snap_id,
                storage_key=skey,
                size_bytes=item.size_bytes,
                sha256=item.sha256,
            )
            registered += 1

        if req.activated_base_snapshot_id and row["kind"] == JobKind.BUILD_BASE_SNAPSHOT.value:
            raw_snap = master_store.get_kv(f"pending_base_snap:{job_id}")
            if raw_snap:
                from ..shared.protocol import BaseSnapshotRef

                ref = BaseSnapshotRef.model_validate_json(raw_snap)
                if ref.snapshot_id == req.activated_base_snapshot_id:
                    master_store.set_target_base_snapshot(ref)
        return CacheUploadedResponse(registered=registered, failed=failed)

    # ── Pathway 3: Local Storage & On-Demand Repo Source (/api/storage/v1/obj/*) ──

    @app.get("/api/storage/v1/obj/{key:path}")
    async def local_storage_get(key: str, exp: int = Query(...), sig: str = Query(...)) -> Response:
        secret = cfg.jwt_secret or "dev-local-storage-secret"
        if not verify_local_storage_sig(secret, method="GET", storage_key=key, exp=exp, sig=sig):
            raise HTTPException(
                status_code=403, detail={"code": "invalid_signature", "message": "Invalid or expired URL"}
            )
        if key.startswith("__repo_source__/"):
            rest = key.removeprefix("__repo_source__/")
            if "/" in rest:
                commit_sha, mod = rest.split("/", 1)
                src = master_repo.read_module_source(mod, commit_sha=commit_sha)
            else:
                mod = rest
                src = master_repo.read_module_source(mod)
            if src is None:
                raise HTTPException(status_code=404, detail={"code": "source_not_found", "message": f"missing {rest}"})
            return Response(content=src[1], media_type="text/plain; charset=utf-8")
        if not isinstance(master_storage, LocalStorage):
            raise HTTPException(
                status_code=404, detail={"code": "not_local_storage", "message": "Local storage disabled"}
            )
        try:
            data = await master_storage.get_bytes(key)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail={"code": "object_not_found", "message": f"missing {key}"})
        return Response(content=data, media_type="application/octet-stream")

    @app.put("/api/storage/v1/obj/{key:path}")
    async def local_storage_put(
        key: str,
        request: Request,
        exp: int = Query(...),
        size: int = Query(...),
        sig: str = Query(...),
    ) -> dict[str, Any]:
        if not isinstance(master_storage, LocalStorage):
            raise HTTPException(
                status_code=404, detail={"code": "not_local_storage", "message": "Local storage disabled"}
            )
        if not master_storage.verify_request("PUT", key, exp, sig, size):
            raise HTTPException(
                status_code=403, detail={"code": "invalid_signature", "message": "Invalid or expired PUT URL"}
            )
        body = await request.body()
        if len(body) != size:
            raise HTTPException(
                status_code=400, detail={"code": "size_mismatch", "message": f"expected {size}, got {len(body)}"}
            )
        await master_storage.put_bytes(key, body)
        return {"stored": True, "size_bytes": len(body)}

    # ── Pathway 4: Admin UI API (/api/admin/v1/*) ─────────────────────

    @app.get("/api/admin/v1/overview", dependencies=[Depends(require_admin)], response_model=AdminOverviewResponse)
    async def admin_overview() -> AdminOverviewResponse:
        return master_store.build_status(list(cfg.tiers.keys()), admin=True)

    @app.get("/api/admin/v1/workers", dependencies=[Depends(require_admin)], response_model=list[WorkerView])
    async def admin_workers() -> list[WorkerView]:
        return await _attach_worker_points(master_store.list_workers(cfg.tiers))

    @app.post("/api/admin/v1/workers/{worker_id}/drain", dependencies=[Depends(require_admin)])
    async def admin_drain_worker(worker_id: str, req: WorkerDrainRequest) -> dict[str, Any]:
        ok = master_store.set_worker_drain(worker_id, req.drain)
        if not ok:
            raise HTTPException(
                status_code=404, detail={"code": "worker_not_found", "message": f"unknown worker {worker_id}"}
            )
        return {"worker_id": worker_id, "drain_requested": req.drain}

    @app.delete("/api/admin/v1/workers/{worker_id}", dependencies=[Depends(require_admin)])
    async def admin_delete_worker(worker_id: str) -> dict[str, Any]:
        outcome = master_store.delete_offline_worker(worker_id)
        if outcome == "not_found":
            raise HTTPException(
                status_code=404, detail={"code": "worker_not_found", "message": f"unknown worker {worker_id}"}
            )
        if outcome == "not_offline":
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "worker_not_offline",
                    "message": f"worker {worker_id} must be offline and idle before deletion",
                },
            )
        return {"worker_id": worker_id, "deleted": True}

    @app.post("/api/admin/v1/tokens/issue", dependencies=[Depends(require_admin)], response_model=IssueTokenResponse)
    async def admin_issue_token(req: IssueTokenRequest) -> IssueTokenResponse:
        if req.tier not in cfg.tiers:
            raise HTTPException(
                status_code=422, detail={"code": "tier_not_found", "message": f"unknown tier {req.tier!r}"}
            )
        return issue_worker_jwt(
            secret=cfg.jwt_secret,
            worker_id=req.worker_id,
            tier=req.tier,
            trust=req.trust,
            days=req.days,
            master_url=cfg.public_url,
        )

    @app.get("/api/admin/v1/jobs", dependencies=[Depends(require_admin)], response_model=JobListResponse)
    async def admin_list_jobs(
        status: str | None = None,
        kind: str | None = None,
        tier: str | None = None,
        worker_id: str | None = None,
        submitter: str | None = None,
        task_id: str | None = None,
        q: str | None = None,
        since_hours: float | None = Query(default=None, gt=0, le=720),
        created_after: str | None = None,
        created_before: str | None = None,
        sort: str = Query(default="created_desc"),
        page: int | None = Query(default=None, ge=1),
        page_size: int | None = Query(default=None, ge=1, le=200),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> JobListResponse:
        return await _list_jobs_filtered(
            status=status,
            kind=kind,
            tier=tier,
            worker_id=worker_id,
            submitter=submitter,
            task_id=task_id,
            q=q,
            since_hours=since_hours,
            created_after=created_after,
            created_before=created_before,
            sort=sort,
            page=page,
            page_size=page_size,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/admin/v1/jobs/{job_id}", dependencies=[Depends(require_admin)], response_model=JobDetailResponse)
    async def admin_get_job(job_id: str) -> JobDetailResponse:
        detail = master_store.get_job_detail(job_id)
        if detail is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        return await _attach_detail_points(detail)

    @app.get(
        "/api/admin/v1/jobs/{job_id}/log", dependencies=[Depends(require_admin)], response_model=JobLogReadResponse
    )
    async def admin_get_job_log(
        job_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=131_072, ge=1, le=524_288),
    ) -> JobLogReadResponse:
        res = master_store.read_job_log(job_id, offset=offset, limit=limit)
        if res is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        content, next_offset, total_bytes, finished = res
        return JobLogReadResponse(
            job_id=job_id,
            offset=offset,
            next_offset=next_offset,
            total_bytes=total_bytes,
            content=content,
            finished=finished,
        )

    @app.post(
        "/api/admin/v1/jobs/{job_id}/cancel", dependencies=[Depends(require_admin)], response_model=JobCancelResponse
    )
    async def admin_cancel_job(job_id: str, req: JobCancelRequest) -> JobCancelResponse:
        row, cancelled = master_store.cancel_job(job_id, req.reason)
        if row is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        if cancelled:
            runtime.enqueue_job_event(row, "cancelled")
            if int(row.get("extra_compile_timeout_s") or 0) > 0 or int(row.get("extra_replay_timeout_s") or 0) > 0:
                runtime.notify_all_tiers()
        return JobCancelResponse(
            job_id=job_id,
            status=JobStatus(row["status"]),
            phase=JobPhase(row.get("phase") or JobPhase.CANCELLED.value),
            cancelled=cancelled,
        )

    @app.post(
        "/api/admin/v1/jobs/{job_id}/timeout-boost",
        dependencies=[Depends(require_admin)],
        response_model=JobTimeoutBoostResponse,
    )
    async def admin_timeout_boost_job(job_id: str, req: JobTimeoutBoostRequest) -> JobTimeoutBoostResponse:
        return _apply_timeout_boost_common(job_id, req, source="admin", actor="admin")

    @app.get(
        "/api/admin/v1/policy/timeout-boost",
        dependencies=[Depends(require_admin)],
        response_model=TimeoutBoostPolicyResponse,
    )
    async def admin_get_timeout_boost_policy() -> TimeoutBoostPolicyResponse:
        return runtime.build_timeout_boost_policy_response()

    @app.patch(
        "/api/admin/v1/policy/timeout-boost",
        dependencies=[Depends(require_admin)],
        response_model=TimeoutBoostPolicyResponse,
    )
    async def admin_update_timeout_boost_policy(req: TimeoutBoostPolicyUpdateRequest) -> TimeoutBoostPolicyResponse:
        runtime.update_timeout_boost_config(req)
        return runtime.build_timeout_boost_policy_response()

    @app.post("/api/admin/v1/base-snapshot/refresh", dependencies=[Depends(require_admin)])
    async def admin_refresh_base(req: BaseSnapshotRefreshRequest) -> dict[str, Any]:
        row = runtime.trigger_base_snapshot_build(req.reason)
        return {"job_id": row["job_id"], "status": row["status"], "tier": row["tier"]}

    @app.get("/api/admin/v1/tiers", dependencies=[Depends(require_admin)])
    async def admin_tiers() -> dict[str, Any]:
        return {k: v.model_dump(mode="json") for k, v in runtime.get_all_effective_tiers().items()}

    @app.patch(
        "/api/admin/v1/tiers/{tier}/timeouts",
        dependencies=[Depends(require_admin)],
        response_model=TimeoutBoostPolicyResponse,
    )
    async def admin_update_tier_timeouts(tier: str, req: TierTimeoutUpdateRequest) -> TimeoutBoostPolicyResponse:
        if tier not in cfg.tiers:
            raise HTTPException(
                status_code=404, detail={"code": "tier_not_found", "message": f"unknown tier {tier!r}"}
            )
        runtime.update_tier_timeouts(tier, req)
        return runtime.build_timeout_boost_policy_response()

    @app.delete(
        "/api/admin/v1/tiers/{tier}/timeouts",
        dependencies=[Depends(require_admin)],
        response_model=TimeoutBoostPolicyResponse,
    )
    async def admin_reset_tier_timeouts(tier: str) -> TimeoutBoostPolicyResponse:
        if tier not in cfg.tiers:
            raise HTTPException(
                status_code=404, detail={"code": "tier_not_found", "message": f"unknown tier {tier!r}"}
            )
        runtime.reset_tier_timeouts(tier)
        return runtime.build_timeout_boost_policy_response()

    # ── Vue 3 SPA Static Hosting + History Fallback ───────────────────

    static_dir = Path(__file__).resolve().parent / "static"
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="ui-assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str) -> Response:
        if full_path.startswith(("api/", "ci/")):
            return _err(404, "not_found", f"unknown endpoint /{full_path}")
        candidate = static_dir / full_path
        if full_path and candidate.is_file() and candidate.resolve().is_relative_to(static_dir.resolve()):
            return FileResponse(candidate)
        index_html = static_dir / "index.html"
        if index_html.is_file():
            return FileResponse(index_html)
        return PlainTextResponse(
            f"Goldbach CI v4 Master ({__version__}) is running. Build frontend UI (`cd ui && npm run build`) to enable /admin panel.",
            status_code=200,
        )

    return app
