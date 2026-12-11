"""Worker heartbeat, telemetry history, drain, and status queries for MasterStore."""

from __future__ import annotations

import time
from collections import deque
from datetime import UTC, datetime

from ..shared.protocol import (
    HostHistoryPoint,
    JobStatus,
    ResourceLimits,
    TrustLevel,
    WorkerHeartbeatRequest,
    WorkerJwtClaims,
    WorkerStatus,
    WorkerView,
)
from .db_schema import (
    parse_dt,
    utc_iso,
)


class WorkersMixin:
    def is_worker_draining(self, worker_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT drain_requested FROM workers WHERE worker_id = ?", (worker_id,)
            ).fetchone()
            return bool(row and row["drain_requested"])

    # ── workers & heartbeat ───────────────────────────────────────────

    def record_heartbeat(
        self,
        claims: WorkerJwtClaims,
        req: WorkerHeartbeatRequest,
        *,
        lease_timeout_s: int,
    ) -> tuple[list[str], bool]:
        """Upsert worker telemetry, renew active job leases, return (cancel_jobs, drain)."""
        now_ts = time.time()
        cancel_jobs: list[str] = []
        active_job_id = req.active_jobs[0].job_id if req.active_jobs else None
        active_stage = req.active_jobs[0].stage if req.active_jobs else ""
        active_progress = req.active_jobs[0].progress if req.active_jobs else ""
        with self._lock:
            existing = self._conn.execute(
                "SELECT drain_requested FROM workers WHERE worker_id = ?", (claims.sub,)
            ).fetchone()
            drain = bool(existing["drain_requested"]) if existing else False
            status = WorkerStatus.DRAINING.value if drain else WorkerStatus.ONLINE.value
            self._conn.execute(
                """
                INSERT INTO workers (
                    worker_id, hostname, trust, tier, jti, status, drain_requested,
                    lean_version, leck_version, worker_version,
                    zram_used_mb, zram_total_mb, zram_phys_mb, zram_compr_ratio,
                    slice_mem_used_mb, slice_mem_max_mb,
                    base_snapshot_id,
                    cpu_cores, cpu_pct, mem_used_mb, mem_total_mb, disk_free_gb,
                    disk_total_gb, disk_used_gb, disk_min_free_gb,
                    cache_total_gb, cache_max_gb, cache_low_gb,
                    cache_small_gb, cache_small_files, cache_large_gb, cache_large_files,
                    cache_ephemeral_gb, work_used_gb,
                    worker_cpu_cores, worker_mem_mb, worker_ram_mb, worker_swap_mb, worker_peak_mem_mb, active_sandboxes,
                    worker_cpu_limit, worker_mem_limit_mb, worker_swap_limit_mb,
                    active_job_id, active_stage, active_progress, last_heartbeat_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    hostname = excluded.hostname,
                    trust = excluded.trust,
                    tier = excluded.tier,
                    jti = excluded.jti,
                    status = excluded.status,
                    lean_version = excluded.lean_version,
                    leck_version = excluded.leck_version,
                    worker_version = excluded.worker_version,
                    zram_used_mb = excluded.zram_used_mb,
                    zram_total_mb = excluded.zram_total_mb,
                    zram_phys_mb = excluded.zram_phys_mb,
                    zram_compr_ratio = excluded.zram_compr_ratio,
                    slice_mem_used_mb = excluded.slice_mem_used_mb,
                    slice_mem_max_mb = excluded.slice_mem_max_mb,
                    base_snapshot_id = excluded.base_snapshot_id,
                    cpu_cores = excluded.cpu_cores,
                    cpu_pct = excluded.cpu_pct,
                    mem_used_mb = excluded.mem_used_mb,
                    mem_total_mb = excluded.mem_total_mb,
                    disk_free_gb = excluded.disk_free_gb,
                    disk_total_gb = excluded.disk_total_gb,
                    disk_used_gb = excluded.disk_used_gb,
                    disk_min_free_gb = excluded.disk_min_free_gb,
                    cache_total_gb = excluded.cache_total_gb,
                    cache_max_gb = excluded.cache_max_gb,
                    cache_low_gb = excluded.cache_low_gb,
                    cache_small_gb = excluded.cache_small_gb,
                    cache_small_files = excluded.cache_small_files,
                    cache_large_gb = excluded.cache_large_gb,
                    cache_large_files = excluded.cache_large_files,
                    cache_ephemeral_gb = excluded.cache_ephemeral_gb,
                    work_used_gb = excluded.work_used_gb,
                    worker_cpu_cores = excluded.worker_cpu_cores,
                    worker_mem_mb = excluded.worker_mem_mb,
                    worker_ram_mb = excluded.worker_ram_mb,
                    worker_swap_mb = excluded.worker_swap_mb,
                    worker_peak_mem_mb = excluded.worker_peak_mem_mb,
                    active_sandboxes = excluded.active_sandboxes,
                    worker_cpu_limit = excluded.worker_cpu_limit,
                    worker_mem_limit_mb = excluded.worker_mem_limit_mb,
                    worker_swap_limit_mb = excluded.worker_swap_limit_mb,
                    active_job_id = excluded.active_job_id,
                    active_stage = excluded.active_stage,
                    active_progress = excluded.active_progress,
                    last_heartbeat_at = excluded.last_heartbeat_at
                """,
                (
                    claims.sub,
                    req.hostname,
                    claims.trust.value,
                    claims.tier,
                    claims.jti,
                    status,
                    int(drain),
                    req.lean_version,
                    req.leck_version,
                    req.worker_version,
                    req.zram_used_mb,
                    req.zram_total_mb,
                    req.zram_phys_mb,
                    req.zram_compr_ratio,
                    req.slice_mem_used_mb,
                    req.slice_mem_max_mb,
                    req.base_snapshot_id,
                    req.cpu_cores,
                    req.cpu_pct,
                    req.mem_used_mb,
                    req.mem_total_mb,
                    req.disk_free_gb,
                    req.disk_total_gb,
                    req.disk_used_gb,
                    req.disk_min_free_gb,
                    req.cache_total_gb,
                    req.cache_max_gb,
                    req.cache_low_gb,
                    req.cache_small_gb,
                    int(req.cache_small_files or 0),
                    req.cache_large_gb,
                    int(req.cache_large_files or 0),
                    req.cache_ephemeral_gb,
                    req.work_used_gb,
                    req.worker_cpu_cores,
                    req.worker_mem_mb,
                    req.worker_ram_mb,
                    req.worker_swap_mb,
                    req.worker_peak_mem_mb,
                    req.active_sandboxes,
                    req.worker_cpu_limit,
                    req.worker_mem_limit_mb,
                    int(req.worker_swap_limit_mb or 0),
                    active_job_id,
                    active_stage,
                    active_progress,
                    now_ts,
                ),
            )
            # Record in-memory 6-hour host telemetry ring buffer (at most once per 30s per host)
            hkey = (req.hostname or "").strip() or claims.sub
            last_rec = self._host_history_last_ts.get(hkey, 0.0)
            if now_ts - last_rec >= 30.0:
                self._host_history_last_ts[hkey] = now_ts
                buf = self._host_history.setdefault(hkey, deque(maxlen=720))
                prev = buf[-1] if buf else None
                is_legacy_hb = (not req.worker_version) and req.zram_total_mb <= 0 and req.slice_mem_max_mb <= 0
                zram_used = prev.zram_used_mb if (is_legacy_hb and prev is not None) else round(float(req.zram_used_mb), 1)
                slice_used = (
                    prev.slice_mem_used_mb
                    if (is_legacy_hb and prev is not None)
                    else round(float(req.slice_mem_used_mb), 1)
                )
                has_storage = req.disk_total_gb > 0
                disk_used = round(float(req.disk_used_gb), 1) if has_storage else (prev.disk_used_gb if prev else 0.0)
                disk_total = round(float(req.disk_total_gb), 1) if has_storage else (prev.disk_total_gb if prev else 0.0)
                cache_total = round(float(req.cache_total_gb), 1) if has_storage else (prev.cache_total_gb if prev else 0.0)
                work_used = round(float(req.work_used_gb), 1) if has_storage else (prev.work_used_gb if prev else 0.0)
                buf.append(
                    HostHistoryPoint(
                        sampled_at=datetime.fromtimestamp(now_ts, tz=UTC),
                        cpu_pct=round(float(req.cpu_pct), 1),
                        mem_used_mb=int(req.mem_used_mb),
                        mem_total_mb=int(req.mem_total_mb),
                        zram_used_mb=zram_used,
                        slice_mem_used_mb=slice_used,
                        disk_used_gb=disk_used,
                        disk_total_gb=disk_total,
                        cache_total_gb=cache_total,
                        work_used_gb=work_used,
                    )
                )
            elif req.disk_total_gb > 0:
                buf = self._host_history.get(hkey)
                if buf and buf[-1].disk_total_gb <= 0:
                    prev = buf[-1]
                    buf[-1] = prev.model_copy(
                        update={
                            "disk_used_gb": round(float(req.disk_used_gb), 1),
                            "disk_total_gb": round(float(req.disk_total_gb), 1),
                            "cache_total_gb": round(float(req.cache_total_gb), 1),
                            "work_used_gb": round(float(req.work_used_gb), 1),
                        }
                    )
            for active in req.active_jobs:
                jrow = self._conn.execute(
                    "SELECT status, lease_token, worker_id FROM jobs WHERE job_id = ?", (active.job_id,)
                ).fetchone()
                if jrow is None or jrow["status"] == JobStatus.CANCELLED.value:
                    cancel_jobs.append(active.job_id)
                elif (
                    jrow["status"] == JobStatus.RUNNING.value
                    and jrow["lease_token"] == active.lease_token
                    and jrow["worker_id"] == claims.sub
                ):
                    if active.progress:
                        self._conn.execute(
                            "UPDATE jobs SET lease_expires_at = ?, phase_detail = ?, phase_updated_at = ? WHERE job_id = ?",
                            (now_ts + lease_timeout_s, active.progress[:512], utc_iso(), active.job_id),
                        )
                    else:
                        self._conn.execute(
                            "UPDATE jobs SET lease_expires_at = ? WHERE job_id = ?",
                            (now_ts + lease_timeout_s, active.job_id),
                        )
                else:
                    # Stale lease after reaper reassigned job
                    cancel_jobs.append(active.job_id)
            self._conn.commit()
        return cancel_jobs, drain

    def set_worker_drain(self, worker_id: str, drain: bool) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT status FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            if row is None:
                return False
            new_status = row["status"]
            if row["status"] != WorkerStatus.OFFLINE.value:
                new_status = WorkerStatus.DRAINING.value if drain else WorkerStatus.ONLINE.value
            self._conn.execute(
                "UPDATE workers SET drain_requested = ?, status = ? WHERE worker_id = ?",
                (int(drain), new_status, worker_id),
            )
            self._conn.commit()
            return True

    def delete_offline_worker(self, worker_id: str) -> str:
        """Delete an offline idle worker row from the registry (preserves historical jobs).

        Returns one of: 'deleted', 'not_found', 'not_offline'.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT status, active_job_id FROM workers WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
            if row is None:
                return "not_found"
            if row["status"] != WorkerStatus.OFFLINE.value or row["active_job_id"]:
                return "not_offline"
            self._conn.execute("DELETE FROM workers WHERE worker_id = ?", (worker_id,))
            self._conn.commit()
            return "deleted"

    def has_online_worker(self, tier: str) -> bool:
        """Return True if at least one non-draining online worker is registered for `tier`."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM workers WHERE tier = ? AND status = ? AND drain_requested = 0 LIMIT 1",
                (tier, WorkerStatus.ONLINE.value),
            ).fetchone()
            return row is not None

    def list_workers(self, tier_limits: dict[str, ResourceLimits] | None = None) -> list[WorkerView]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT w.*,
                       j.task_id AS active_job_task_id,
                       j.submitter AS active_job_submitter,
                       j.file_count AS active_job_file_count,
                       j.phase_detail AS active_job_phase_detail,
                       j.started_at AS active_job_started_at,
                       j.compiled_at AS active_job_compiled_at
                FROM workers w
                LEFT JOIN jobs j ON j.job_id = w.active_job_id
                ORDER BY w.tier, w.worker_id
                """
            ).fetchall()
        views: list[WorkerView] = []
        for r in rows:
            tcfg = tier_limits.get(r["tier"]) if tier_limits else None
            tier_cpus = float(tcfg.cpus) if tcfg is not None else 0.0
            tier_mem_mb = int(tcfg.memory_mb) if tcfg is not None else 0
            raw_cpu_lim = r["worker_cpu_limit"]
            raw_mem_lim = r["worker_mem_limit_mb"]
            if raw_cpu_lim is not None and tier_cpus > 0:
                eff_cpu_lim = min(float(raw_cpu_lim), tier_cpus)
            elif raw_cpu_lim is not None:
                eff_cpu_lim = float(raw_cpu_lim)
            else:
                eff_cpu_lim = tier_cpus
            if raw_mem_lim is not None and tier_mem_mb > 0:
                eff_mem_lim = min(int(raw_mem_lim), tier_mem_mb)
            elif raw_mem_lim is not None:
                eff_mem_lim = int(raw_mem_lim)
            else:
                eff_mem_lim = tier_mem_mb
            tot_mem = float(r["worker_mem_mb"] or 0.0)
            ram_mb = float(r["worker_ram_mb"] or 0.0)
            swap_mb = float(r["worker_swap_mb"] or 0.0)
            if ram_mb <= 0.0 and swap_mb <= 0.0 and tot_mem > 0.0:
                ram_mb = tot_mem
            views.append(
                WorkerView(
                    worker_id=r["worker_id"],
                    hostname=r["hostname"] or "",
                    trust=TrustLevel(r["trust"]),
                    tier=r["tier"],
                    jti=r["jti"],
                    status=WorkerStatus(r["status"]),
                    drain_requested=bool(r["drain_requested"]),
                    lean_version=r["lean_version"],
                    leck_version=r["leck_version"],
                    worker_version=str(r["worker_version"] or ""),
                    base_snapshot_id=r["base_snapshot_id"],
                    cpu_cores=int(r["cpu_cores"]),
                    cpu_pct=float(r["cpu_pct"]),
                    mem_used_mb=int(r["mem_used_mb"]),
                    mem_total_mb=int(r["mem_total_mb"]),
                    disk_free_gb=float(r["disk_free_gb"]),
                    worker_cpu_cores=float(r["worker_cpu_cores"] or 0.0),
                    worker_cpu_limit=round(eff_cpu_lim, 2),
                    worker_mem_mb=tot_mem,
                    worker_ram_mb=ram_mb,
                    worker_swap_mb=swap_mb,
                    worker_peak_mem_mb=float(r["worker_peak_mem_mb"] or 0.0),
                    worker_mem_limit_mb=eff_mem_lim,
                    worker_swap_limit_mb=int(r["worker_swap_limit_mb"] or 0),
                    active_sandboxes=int(r["active_sandboxes"] or 0),
                    active_job_id=r["active_job_id"],
                    active_job_task_id=r["active_job_task_id"],
                    active_job_submitter=r["active_job_submitter"],
                    active_job_file_count=int(r["active_job_file_count"] or 0),
                    active_job_started_at=parse_dt(r["active_job_started_at"]),
                    active_job_compiled_at=parse_dt(r["active_job_compiled_at"]),
                    active_stage=r["active_stage"],
                    active_progress=str(r["active_job_phase_detail"] or r["active_progress"] or ""),
                    jobs_completed=int(r["jobs_completed"]),
                    jobs_failed=int(r["jobs_failed"]),
                    last_heartbeat_at=datetime.fromtimestamp(float(r["last_heartbeat_at"]), tz=UTC),
                )
            )
        return views
