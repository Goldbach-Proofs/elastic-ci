"""Status aggregation and percentile analytics for MasterStore."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from .. import __version__
from ..shared.protocol import (
    AdminOverviewResponse,
    ErrorCountItem,
    HostTelemetryView,
    HourlyBucket,
    PublicStatusResponse,
    PublicTierSummary,
    StageLatencySummary,
)
from .db_schema import (
    utc_iso,
    utc_now,
)


class AnalyticsMixin:
    @staticmethod
    def _percentile(sorted_vals: list[int], pct: float) -> int | None:
        if not sorted_vals:
            return None
        idx = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * pct)))
        return sorted_vals[idx]

    @staticmethod
    def _percentile_f(sorted_vals: list[float], pct: float) -> float | None:
        if not sorted_vals:
            return None
        idx = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * pct)))
        return round(sorted_vals[idx], 1)

    def build_status(
        self, configured_tiers: list[str], *, admin: bool = False
    ) -> PublicStatusResponse | AdminOverviewResponse:
        now = utc_now()
        cutoff = utc_iso(now - timedelta(hours=24))
        with self._lock:
            workers = self._conn.execute(
                """
                SELECT worker_id, hostname, tier, status, active_job_id,
                       cpu_cores, cpu_pct, mem_used_mb, mem_total_mb, disk_free_gb,
                       disk_total_gb, disk_used_gb, disk_min_free_gb,
                       cache_total_gb, cache_max_gb, cache_low_gb,
                       cache_small_gb, cache_small_files, cache_large_gb, cache_large_files,
                       cache_ephemeral_gb, work_used_gb,
                       zram_used_mb, zram_total_mb, zram_phys_mb, zram_compr_ratio,
                       slice_mem_used_mb, slice_mem_max_mb, last_heartbeat_at
                FROM workers
                """
            ).fetchall()
            active_jobs = self._conn.execute(
                "SELECT tier, status, COUNT(*) as cnt FROM jobs WHERE status IN ('queued', 'running') GROUP BY tier, status"
            ).fetchall()
            recent_verdicts = self._conn.execute(
                "SELECT verdict, COUNT(*) as cnt FROM jobs WHERE finished_at >= ? AND verdict IS NOT NULL GROUP BY verdict",
                (cutoff,),
            ).fetchall()
            recent_hourly = self._conn.execute(
                """
                SELECT substr(finished_at, 1, 13) as hr, verdict, COUNT(*) as cnt
                FROM jobs
                WHERE finished_at >= ? AND verdict IS NOT NULL
                GROUP BY hr, verdict
                """,
                (cutoff,),
            ).fetchall()
            recent_errors = self._conn.execute(
                """
                SELECT error_code, COUNT(*) as cnt
                FROM jobs
                WHERE finished_at >= ? AND error_code IS NOT NULL AND error_code != ''
                GROUP BY error_code
                ORDER BY cnt DESC, error_code ASC
                LIMIT 6
                """,
                (cutoff,),
            ).fetchall()
            metric_rows = self._conn.execute(
                """
                SELECT cache_fetch_ms, dep_compile_ms, compile_ms, leck_replay_ms,
                       total_ms, peak_mem_mb, cache_hits, cache_misses
                FROM job_metrics
                WHERE recorded_at >= ?
                """,
                (cutoff,),
            ).fetchall()
            cache_pool_row = self._conn.execute(
                "SELECT COUNT(*) as cnt, COALESCE(SUM(size_bytes), 0) as total_bytes FROM cache_objects WHERE status = 'available'"
            ).fetchone()
            outbox_pending = int(
                self._conn.execute("SELECT COUNT(*) FROM web_outbox WHERE delivered_at IS NULL").fetchone()[0]
            )
            archive_pending = int(
                self._conn.execute("SELECT COUNT(*) FROM jobs WHERE archive_status = 'pending'").fetchone()[0]
            )
            main_sha = self.get_kv("current_main_sha")
            target_snap = self.get_kv("target_base_snapshot_id")

        tier_names = list(
            dict.fromkeys([*configured_tiers, *(r["tier"] for r in workers), *(r["tier"] for r in active_jobs)])
        )
        tiers: list[PublicTierSummary] = []
        for t in tier_names:
            w_online = sum(1 for w in workers if w["tier"] == t and w["status"] != "offline")
            w_busy = sum(1 for w in workers if w["tier"] == t and w["status"] != "offline" and w["active_job_id"])
            q_cnt = sum(int(j["cnt"]) for j in active_jobs if j["tier"] == t and j["status"] == "queued")
            r_cnt = sum(int(j["cnt"]) for j in active_jobs if j["tier"] == t and j["status"] == "running")
            tiers.append(
                PublicTierSummary(
                    tier=t, workers_online=w_online, workers_busy=w_busy, jobs_queued=q_cnt, jobs_running=r_cnt
                )
            )

        # Deduplicate physical hosts from online workers (pick freshest heartbeat per host)
        host_groups: dict[str, list[sqlite3.Row]] = {}
        for w in workers:
            if w["status"] == "offline":
                continue
            hkey = (w["hostname"] or "").strip() or str(w["worker_id"])
            host_groups.setdefault(hkey, []).append(w)

        hosts: list[HostTelemetryView] = []
        for hname in sorted(host_groups.keys()):
            group = host_groups[hname]
            freshest = max(group, key=lambda r: float(r["last_heartbeat_at"]))
            zram_src = max(
                (r for r in group if float(r["zram_total_mb"] or 0.0) > 0.0),
                key=lambda r: float(r["last_heartbeat_at"]),
                default=freshest,
            )
            slice_src = max(
                (r for r in group if float(r["slice_mem_max_mb"] or 0.0) > 0.0),
                key=lambda r: float(r["last_heartbeat_at"]),
                default=freshest,
            )
            storage_src = max(
                (r for r in group if float(r["disk_total_gb"] or 0.0) > 0.0),
                key=lambda r: float(r["last_heartbeat_at"]),
                default=freshest,
            )
            host_tiers = list(dict.fromkeys(str(r["tier"]) for r in group))
            hosts.append(
                HostTelemetryView(
                    hostname=hname,
                    workers_online=len(group),
                    workers_busy=sum(1 for r in group if r["active_job_id"]),
                    tiers=host_tiers,
                    cpu_cores=int(freshest["cpu_cores"]),
                    cpu_pct=float(freshest["cpu_pct"]),
                    mem_used_mb=int(freshest["mem_used_mb"]),
                    mem_total_mb=int(freshest["mem_total_mb"]),
                    disk_free_gb=float(storage_src["disk_free_gb"]),
                    disk_total_gb=float(storage_src["disk_total_gb"] or 0.0),
                    disk_used_gb=float(storage_src["disk_used_gb"] or 0.0),
                    disk_min_free_gb=float(storage_src["disk_min_free_gb"] or 0.0),
                    cache_total_gb=float(storage_src["cache_total_gb"] or 0.0),
                    cache_max_gb=float(storage_src["cache_max_gb"] or 0.0),
                    cache_low_gb=float(storage_src["cache_low_gb"] or 0.0),
                    cache_small_gb=float(storage_src["cache_small_gb"] or 0.0),
                    cache_small_files=int(storage_src["cache_small_files"] or 0),
                    cache_large_gb=float(storage_src["cache_large_gb"] or 0.0),
                    cache_large_files=int(storage_src["cache_large_files"] or 0),
                    cache_ephemeral_gb=float(storage_src["cache_ephemeral_gb"] or 0.0),
                    work_used_gb=float(storage_src["work_used_gb"] or 0.0),
                    zram_used_mb=float(zram_src["zram_used_mb"] or 0.0),
                    zram_total_mb=float(zram_src["zram_total_mb"] or 0.0),
                    zram_phys_mb=float(zram_src["zram_phys_mb"] or 0.0),
                    zram_compr_ratio=(
                        float(zram_src["zram_compr_ratio"]) if zram_src["zram_compr_ratio"] is not None else None
                    ),
                    slice_mem_used_mb=float(slice_src["slice_mem_used_mb"] or 0.0),
                    slice_mem_max_mb=float(slice_src["slice_mem_max_mb"] or 0.0),
                    sampled_at=datetime.fromtimestamp(float(freshest["last_heartbeat_at"]), tz=UTC),
                )
            )

        with self._lock:
            host_history = {h: list(self._host_history.get(h, ())) for h in host_groups}

        # Build 24 fixed 1-hour UTC buckets ending at current hour
        hour_end = now.replace(minute=0, second=0, microsecond=0)
        bucket_map: dict[str, HourlyBucket] = {}
        hourly_24h: list[HourlyBucket] = []
        for offset_h in range(23, -1, -1):
            dt_h = hour_end - timedelta(hours=offset_h)
            key = dt_h.strftime("%Y-%m-%dT%H")
            b = HourlyBucket(hour_utc=f"{key}:00:00Z")
            bucket_map[key] = b
            hourly_24h.append(b)
        for r in recent_hourly:
            b = bucket_map.get(str(r["hr"]))
            if b is None:
                continue
            v = str(r["verdict"])
            cnt = int(r["cnt"])
            if v == "accepted":
                b.accepted += cnt
            elif v == "rejected":
                b.rejected += cnt
            elif v == "error":
                b.error += cnt

        error_breakdown = [ErrorCountItem(error_code=str(r["error_code"]), count=int(r["cnt"])) for r in recent_errors]

        durations = sorted(int(r["total_ms"]) for r in metric_rows if int(r["total_ms"]) > 0)
        cf_ms = sorted(int(r["cache_fetch_ms"]) for r in metric_rows if int(r["cache_fetch_ms"]) > 0)
        dep_ms = sorted(int(r["dep_compile_ms"]) for r in metric_rows if int(r["dep_compile_ms"]) > 0)
        cmp_ms = sorted(int(r["compile_ms"]) for r in metric_rows if int(r["compile_ms"]) > 0)
        rep_ms = sorted(int(r["leck_replay_ms"]) for r in metric_rows if int(r["leck_replay_ms"]) > 0)
        mem_mb = sorted(float(r["peak_mem_mb"]) for r in metric_rows if float(r["peak_mem_mb"]) > 0)

        cache_hits_24h = sum(int(r["cache_hits"]) for r in metric_rows)
        cache_misses_24h = sum(int(r["cache_misses"]) for r in metric_rows)
        cache_denom = cache_hits_24h + cache_misses_24h
        cache_hit_rate = round(cache_hits_24h / cache_denom, 4) if cache_denom > 0 else None

        stage_latency = StageLatencySummary(
            cache_fetch_p50_ms=self._percentile(cf_ms, 0.50),
            cache_fetch_p95_ms=self._percentile(cf_ms, 0.95),
            dep_compile_p50_ms=self._percentile(dep_ms, 0.50),
            dep_compile_p95_ms=self._percentile(dep_ms, 0.95),
            compile_p50_ms=self._percentile(cmp_ms, 0.50),
            compile_p95_ms=self._percentile(cmp_ms, 0.95),
            leck_replay_p50_ms=self._percentile(rep_ms, 0.50),
            leck_replay_p95_ms=self._percentile(rep_ms, 0.95),
            peak_mem_p95_mb=self._percentile_f(mem_mb, 0.95),
        )

        vmap = {r["verdict"]: int(r["cnt"]) for r in recent_verdicts}
        med = self._percentile(durations, 0.50)
        p95 = self._percentile(durations, 0.95)
        pool_cnt = int(cache_pool_row["cnt"]) if cache_pool_row else 0
        pool_gb = round(int(cache_pool_row["total_bytes"]) / (1024**3), 2) if cache_pool_row else 0.0

        base_kwargs = dict(
            service_version=__version__,
            current_main_sha=main_sha,
            target_base_snapshot_id=target_snap,
            maintenance=self.get_maintenance_state(),
            tiers=tiers,
            hosts=hosts,
            host_history=host_history,
            jobs_24h_total=sum(vmap.values()),
            jobs_24h_accepted=vmap.get("accepted", 0),
            jobs_24h_rejected=vmap.get("rejected", 0),
            jobs_24h_error=vmap.get("error", 0),
            median_total_ms_24h=med,
            p95_total_ms_24h=p95,
            cache_hits_24h=cache_hits_24h,
            cache_misses_24h=cache_misses_24h,
            cache_hit_rate_24h=cache_hit_rate,
            cache_pool_objects=pool_cnt,
            cache_pool_gb=pool_gb,
            hourly_24h=hourly_24h,
            error_breakdown_24h=error_breakdown,
            stage_latency_24h=stage_latency,
            updated_at=now,
        )
        if admin:
            return AdminOverviewResponse(
                **base_kwargs, outbox_pending=outbox_pending, archive_pending=archive_pending
            )
        return PublicStatusResponse(**base_kwargs)
