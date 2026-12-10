"""SQLite WAL state store for Goldbach CI Master (5 + 1 clean tables)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .. import __version__
from ..shared.protocol import (
    TERMINAL_JOB_STATUSES,
    AdminOverviewResponse,
    ArchiveStatus,
    ArtifactKind,
    BaseSnapshotRef,
    ErrorCountItem,
    HostHistoryPoint,
    HostTelemetryView,
    HourlyBucket,
    JobDetailResponse,
    JobKind,
    JobListResponse,
    JobMetrics,
    JobPhase,
    JobStatus,
    JobSummaryView,
    ProofManifest,
    PublicStatusResponse,
    PublicTierSummary,
    ResourceLimits,
    StageLatencySummary,
    TimeoutBoostAuditEntry,
    TrustLevel,
    Verdict,
    WorkerHeartbeatRequest,
    WorkerJwtClaims,
    WorkerStatus,
    WorkerView,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id                      TEXT PRIMARY KEY,
    task_id                     TEXT NOT NULL,
    kind                        TEXT NOT NULL,
    tier                        TEXT NOT NULL,
    compile_profile             TEXT,
    extra_compile_timeout_s     INTEGER NOT NULL DEFAULT 0,
    extra_replay_timeout_s      INTEGER NOT NULL DEFAULT 0,
    timeout_boost_reason        TEXT NOT NULL DEFAULT '',
    module                      TEXT NOT NULL,
    entry_file                  TEXT,
    frozen_statement            TEXT NOT NULL DEFAULT '',
    statement_sha256            TEXT NOT NULL DEFAULT '',
    statement_imports_json      TEXT NOT NULL DEFAULT '[]',
    submission_dag_json         TEXT NOT NULL DEFAULT '{}',
    external_dag_json           TEXT NOT NULL DEFAULT '{}',
    external_sources_sha256_json TEXT NOT NULL DEFAULT '{}',
    submitter                   TEXT NOT NULL DEFAULT '',
    submitter_github_id         INTEGER,
    submitted_at                TEXT NOT NULL,
    model                       TEXT NOT NULL DEFAULT '',
    harness                     TEXT NOT NULL DEFAULT '',
    harness_version             TEXT NOT NULL DEFAULT '',
    callback_url                TEXT,

    bundle_key                  TEXT,
    bundle_sha256               TEXT,
    file_count                  INTEGER NOT NULL DEFAULT 0,
    target_main_sha             TEXT,

    status                      TEXT NOT NULL,
    phase                       TEXT NOT NULL DEFAULT 'queued',
    phase_detail                TEXT NOT NULL DEFAULT '',
    phase_updated_at            TEXT,
    compiled_at                 TEXT,
    attempt                     INTEGER NOT NULL DEFAULT 0,
    max_attempts                INTEGER NOT NULL DEFAULT 2,
    worker_id                   TEXT,
    lease_token                 TEXT,
    lease_expires_at            REAL,

    verdict                     TEXT,
    error_code                  TEXT,
    diagnostic                  TEXT NOT NULL DEFAULT '',
    log_path                    TEXT,
    log_bytes                   INTEGER NOT NULL DEFAULT 0,
    manifest_json               TEXT,

    archive_status              TEXT NOT NULL DEFAULT 'none',
    archive_pr_url              TEXT,
    archive_commit_sha          TEXT,
    archive_error               TEXT,

    created_at                  TEXT NOT NULL,
    started_at                  TEXT,
    finished_at                 TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_queue   ON jobs(status, tier, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_lease   ON jobs(status, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_jobs_archive ON jobs(archive_status, finished_at);
CREATE INDEX IF NOT EXISTS idx_jobs_task    ON jobs(task_id, created_at);

CREATE TABLE IF NOT EXISTS job_metrics (
    job_id            TEXT NOT NULL,
    attempt           INTEGER NOT NULL,
    worker_id         TEXT NOT NULL,
    tier              TEXT NOT NULL,
    verdict           TEXT NOT NULL,
    queue_wait_ms     INTEGER NOT NULL DEFAULT 0,
    guard_ms          INTEGER NOT NULL DEFAULT 0,
    cache_fetch_ms    INTEGER NOT NULL DEFAULT 0,
    dep_compile_ms    INTEGER NOT NULL DEFAULT 0,
    compile_ms        INTEGER NOT NULL DEFAULT 0,
    leck_replay_ms    INTEGER NOT NULL DEFAULT 0,
    total_ms          INTEGER NOT NULL DEFAULT 0,
    file_count        INTEGER NOT NULL DEFAULT 0,
    olean_total_mb    REAL NOT NULL DEFAULT 0.0,
    peak_mem_mb       REAL NOT NULL DEFAULT 0.0,
    cache_hits        INTEGER NOT NULL DEFAULT 0,
    cache_misses      INTEGER NOT NULL DEFAULT 0,
    dep_rebuilt_count INTEGER NOT NULL DEFAULT 0,
    recorded_at       TEXT NOT NULL,
    PRIMARY KEY (job_id, attempt)
);
CREATE INDEX IF NOT EXISTS idx_metrics_recorded ON job_metrics(recorded_at);

CREATE TABLE IF NOT EXISTS workers (
    worker_id           TEXT PRIMARY KEY,
    hostname            TEXT NOT NULL DEFAULT '',
    trust               TEXT NOT NULL,
    tier                TEXT NOT NULL,
    jti                 TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL,
    drain_requested     INTEGER NOT NULL DEFAULT 0,
    lean_version        TEXT NOT NULL DEFAULT '',
    leck_version        TEXT NOT NULL DEFAULT '',
    worker_version      TEXT NOT NULL DEFAULT '',
    zram_used_mb        REAL NOT NULL DEFAULT 0.0,
    zram_total_mb       REAL NOT NULL DEFAULT 0.0,
    zram_phys_mb        REAL NOT NULL DEFAULT 0.0,
    zram_compr_ratio    REAL,
    slice_mem_used_mb   REAL NOT NULL DEFAULT 0.0,
    slice_mem_max_mb    REAL NOT NULL DEFAULT 0.0,
    base_snapshot_id    TEXT,
    cpu_cores           INTEGER NOT NULL DEFAULT 0,
    cpu_pct             REAL NOT NULL DEFAULT 0.0,
    mem_used_mb         INTEGER NOT NULL DEFAULT 0,
    mem_total_mb        INTEGER NOT NULL DEFAULT 0,
    disk_free_gb        REAL NOT NULL DEFAULT 0.0,
    worker_cpu_cores    REAL NOT NULL DEFAULT 0.0,
    worker_mem_mb       REAL NOT NULL DEFAULT 0.0,
    worker_ram_mb       REAL NOT NULL DEFAULT 0.0,
    worker_swap_mb      REAL NOT NULL DEFAULT 0.0,
    worker_peak_mem_mb  REAL NOT NULL DEFAULT 0.0,
    active_sandboxes    INTEGER NOT NULL DEFAULT 0,
    worker_cpu_limit    REAL,
    worker_mem_limit_mb INTEGER,
    worker_swap_limit_mb INTEGER NOT NULL DEFAULT 0,
    active_job_id       TEXT,
    active_stage        TEXT NOT NULL DEFAULT '',
    active_progress     TEXT NOT NULL DEFAULT '',
    jobs_completed      INTEGER NOT NULL DEFAULT 0,
    jobs_failed         INTEGER NOT NULL DEFAULT 0,
    last_heartbeat_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cache_objects (
    cache_key         TEXT NOT NULL,
    kind              TEXT NOT NULL,
    module            TEXT NOT NULL,
    base_snapshot_id  TEXT NOT NULL DEFAULT '',
    storage_key       TEXT NOT NULL,
    size_bytes        INTEGER NOT NULL,
    sha256            TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'available',
    hit_count         INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    last_hit_at       TEXT,
    PRIMARY KEY (cache_key, kind)
);
CREATE INDEX IF NOT EXISTS idx_cache_base ON cache_objects(base_snapshot_id, status);

CREATE TABLE IF NOT EXISTS web_outbox (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id          TEXT NOT NULL UNIQUE,
    job_id            TEXT NOT NULL,
    event_type        TEXT NOT NULL,
    target_url        TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    attempts          INTEGER NOT NULL DEFAULT 0,
    next_retry_at     REAL NOT NULL,
    delivered_at      TEXT,
    last_error        TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbox_due ON web_outbox(delivered_at, next_retry_at);

CREATE TABLE IF NOT EXISTS kv_state (
    key               TEXT PRIMARY KEY,
    value             TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_timeout_boosts (
    id                            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                        TEXT NOT NULL,
    actor                         TEXT NOT NULL DEFAULT '',
    source                        TEXT NOT NULL DEFAULT 'admin',
    delta_compile_timeout_s       INTEGER NOT NULL DEFAULT 0,
    delta_replay_timeout_s        INTEGER NOT NULL DEFAULT 0,
    total_extra_compile_timeout_s INTEGER NOT NULL DEFAULT 0,
    total_extra_replay_timeout_s  INTEGER NOT NULL DEFAULT 0,
    reason                        TEXT NOT NULL DEFAULT '',
    idempotency_key               TEXT,
    created_at                    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_timeout_boosts_job
    ON job_timeout_boosts(job_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_job_timeout_boosts_idem
    ON job_timeout_boosts(job_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL AND idempotency_key != '';
"""


_SEMVER_RE = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")
MIN_STATEMENT_WORKER_VERSION = (4, 2, 6)
MIN_STATEMENT_LECK_VERSION = (0, 4, 0)


def _parse_semver_tuple(raw: str | None) -> tuple[int, int, int] | None:
    if not raw:
        return None
    m = _SEMVER_RE.match(raw)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def _worker_supports_v426_statement(worker_version: str | None, leck_version: str | None) -> bool:
    """Gate `check_statement` jobs so pre-4.2.6 / pre-leck-0.4.0 workers never false-reject them."""
    wv = _parse_semver_tuple(worker_version)
    if wv is not None and wv < MIN_STATEMENT_WORKER_VERSION:
        return False
    lv = _parse_semver_tuple(leck_version)
    if lv is not None and lv < MIN_STATEMENT_LECK_VERSION:
        return False
    return True


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_iso(dt: datetime | None = None) -> str:
    return (dt or utc_now()).astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


class MasterStore:
    def __init__(self, db_path: Path, logs_dir: Path) -> None:
        self.db_path = db_path
        self.logs_dir = logs_dir
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        (self.logs_dir / "jobs").mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._host_history: dict[str, deque[HostHistoryPoint]] = {}
        self._host_history_last_ts: dict[str, float] = {}
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA synchronous = NORMAL;")
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            self._conn.executescript(SCHEMA_SQL)
            self._ensure_columns()
            self._conn.commit()

    def _ensure_columns(self) -> None:
        """Idempotent additive migrations for existing SQLite databases."""
        migrations = [
            ("jobs", "phase", "TEXT NOT NULL DEFAULT 'queued'"),
            ("jobs", "phase_detail", "TEXT NOT NULL DEFAULT ''"),
            ("jobs", "phase_updated_at", "TEXT"),
            ("jobs", "compiled_at", "TEXT"),
            ("jobs", "compile_profile", "TEXT"),
            ("jobs", "extra_compile_timeout_s", "INTEGER NOT NULL DEFAULT 0"),
            ("jobs", "extra_replay_timeout_s", "INTEGER NOT NULL DEFAULT 0"),
            ("jobs", "timeout_boost_reason", "TEXT NOT NULL DEFAULT ''"),
            ("job_metrics", "dep_compile_ms", "INTEGER NOT NULL DEFAULT 0"),
            ("workers", "hostname", "TEXT NOT NULL DEFAULT ''"),
            ("workers", "worker_cpu_cores", "REAL NOT NULL DEFAULT 0.0"),
            ("workers", "worker_mem_mb", "REAL NOT NULL DEFAULT 0.0"),
            ("workers", "worker_ram_mb", "REAL NOT NULL DEFAULT 0.0"),
            ("workers", "worker_swap_mb", "REAL NOT NULL DEFAULT 0.0"),
            ("workers", "worker_peak_mem_mb", "REAL NOT NULL DEFAULT 0.0"),
            ("workers", "active_sandboxes", "INTEGER NOT NULL DEFAULT 0"),
            ("workers", "worker_cpu_limit", "REAL"),
            ("workers", "worker_mem_limit_mb", "INTEGER"),
            ("workers", "worker_swap_limit_mb", "INTEGER NOT NULL DEFAULT 0"),
            ("workers", "worker_version", "TEXT NOT NULL DEFAULT ''"),
            ("workers", "zram_used_mb", "REAL NOT NULL DEFAULT 0.0"),
            ("workers", "zram_total_mb", "REAL NOT NULL DEFAULT 0.0"),
            ("workers", "zram_phys_mb", "REAL NOT NULL DEFAULT 0.0"),
            ("workers", "zram_compr_ratio", "REAL"),
            ("workers", "slice_mem_used_mb", "REAL NOT NULL DEFAULT 0.0"),
            ("workers", "slice_mem_max_mb", "REAL NOT NULL DEFAULT 0.0"),
        ]
        for table, col, ddl in migrations:
            cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if col not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ── kv_state ──────────────────────────────────────────────────────

    def get_kv(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def set_kv(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv_state(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, utc_iso()),
            )
            self._conn.commit()

    def get_target_base_snapshot(self) -> BaseSnapshotRef | None:
        raw = self.get_kv("target_base_snapshot_json")
        if not raw:
            return None
        return BaseSnapshotRef.model_validate_json(raw)

    def set_target_base_snapshot(self, ref: BaseSnapshotRef) -> None:
        self.set_kv("target_base_snapshot_id", ref.snapshot_id)
        self.set_kv("target_base_snapshot_json", ref.model_dump_json())

    # ── jobs ──────────────────────────────────────────────────────────

    def create_job(
        self,
        *,
        job_id: str,
        task_id: str,
        kind: JobKind,
        tier: str,
        module: str,
        entry_file: str | None,
        frozen_statement: str,
        statement_sha256: str,
        statement_imports: list[str],
        submission_dag: dict[str, list[str]],
        external_dag: dict[str, list[str]],
        external_sources_sha256: dict[str, str],
        submitter: str,
        submitter_github_id: int | None,
        submitted_at: datetime,
        model: str,
        harness: str,
        harness_version: str,
        callback_url: str | None,
        bundle_key: str | None,
        bundle_sha256: str | None,
        file_count: int,
        max_attempts: int = 2,
        target_main_sha: str | None = None,
        compile_profile: str | None = None,
        extra_compile_timeout_s: int = 0,
        extra_replay_timeout_s: int = 0,
        timeout_boost_reason: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """Insert a new job idempotently. Returns (row_dict, created_bool)."""
        now_iso = utc_iso()
        log_path = str((self.logs_dir / "jobs" / f"{job_id}.log").resolve())
        extra_c = max(0, int(extra_compile_timeout_s))
        extra_r = max(0, int(extra_replay_timeout_s))
        boost_reason = (timeout_boost_reason or "").strip()[:256]
        with self._lock:
            existing = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if existing is not None:
                return dict(existing), False
            self._conn.execute(
                """
                INSERT INTO jobs (
                    job_id, task_id, kind, tier, compile_profile,
                    extra_compile_timeout_s, extra_replay_timeout_s, timeout_boost_reason,
                    module, entry_file,
                    frozen_statement, statement_sha256, statement_imports_json,
                    submission_dag_json, external_dag_json, external_sources_sha256_json,
                    submitter, submitter_github_id, submitted_at,
                    model, harness, harness_version, callback_url,
                    bundle_key, bundle_sha256, file_count, target_main_sha,
                    status, phase, phase_detail, phase_updated_at, attempt, max_attempts, log_path, created_at
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, '', ?, 0, ?, ?, ?
                )
                """,
                (
                    job_id,
                    task_id,
                    kind.value,
                    tier,
                    compile_profile,
                    extra_c,
                    extra_r,
                    boost_reason,
                    module,
                    entry_file,
                    frozen_statement,
                    statement_sha256,
                    json.dumps(statement_imports),
                    json.dumps(submission_dag),
                    json.dumps(external_dag),
                    json.dumps(external_sources_sha256),
                    submitter,
                    submitter_github_id,
                    utc_iso(submitted_at),
                    model,
                    harness,
                    harness_version,
                    callback_url,
                    bundle_key,
                    bundle_sha256,
                    file_count,
                    target_main_sha,
                    JobStatus.QUEUED.value,
                    JobPhase.QUEUED.value,
                    now_iso,
                    max_attempts,
                    log_path,
                    now_iso,
                ),
            )
            if extra_c > 0 or extra_r > 0:
                self._conn.execute(
                    """
                    INSERT INTO job_timeout_boosts (
                        job_id, actor, source, delta_compile_timeout_s, delta_replay_timeout_s,
                        total_extra_compile_timeout_s, total_extra_replay_timeout_s,
                        reason, idempotency_key, created_at
                    ) VALUES (?, ?, 'submit', ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        job_id,
                        submitter,
                        extra_c,
                        extra_r,
                        extra_c,
                        extra_r,
                        boost_reason,
                        now_iso,
                    ),
                )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row), True

    def count_active_boosted_jobs(self) -> tuple[int, int]:
        """Return (running_boosted, queued_boosted) counts excluding official goldbach-assembly."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT status, COUNT(*) AS cnt FROM jobs
                WHERE status IN ('running', 'queued')
                  AND (extra_compile_timeout_s > 0 OR extra_replay_timeout_s > 0)
                  AND submitter != 'goldbach-assembly'
                GROUP BY status
                """
            ).fetchall()
            counts = {str(r["status"]): int(r["cnt"]) for r in rows}
            return counts.get("running", 0), counts.get("queued", 0)

    def list_job_timeout_boosts(self, job_id: str) -> list[TimeoutBoostAuditEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM job_timeout_boosts WHERE job_id = ? ORDER BY id ASC",
                (job_id,),
            ).fetchall()
        out: list[TimeoutBoostAuditEntry] = []
        for r in rows:
            src = str(r["source"] or "admin")
            if src not in ("submit", "web", "admin"):
                src = "admin"
            out.append(
                TimeoutBoostAuditEntry(
                    id=int(r["id"]),
                    job_id=str(r["job_id"]),
                    actor=str(r["actor"] or ""),
                    source=src,  # type: ignore[arg-type]
                    delta_compile_timeout_s=int(r["delta_compile_timeout_s"]),
                    delta_replay_timeout_s=int(r["delta_replay_timeout_s"]),
                    total_extra_compile_timeout_s=int(r["total_extra_compile_timeout_s"]),
                    total_extra_replay_timeout_s=int(r["total_extra_replay_timeout_s"]),
                    reason=str(r["reason"] or ""),
                    idempotency_key=r["idempotency_key"],
                    created_at=parse_dt(r["created_at"]) or utc_now(),
                )
            )
        return out

    def apply_job_timeout_boost(
        self,
        *,
        job_id: str,
        source: str,
        actor: str,
        add_compile_timeout_s: int = 0,
        add_replay_timeout_s: int = 0,
        extra_compile_timeout_s: int | None = None,
        extra_replay_timeout_s: int | None = None,
        reason: str = "",
        idempotency_key: str | None = None,
        max_extra_compile_s: int = 28800,
        max_extra_replay_s: int = 28800,
        require_step_multiple: bool = False,
        step_seconds: int = 3600,
    ) -> tuple[dict[str, Any] | None, bool, bool, str | None, str]:
        """Atomically extend/update per-job compile & replay timeout boost.

        Returns `(job_row, applied, idempotent_replay, error_code, error_message)`.
        """
        clean_idem = (idempotency_key or "").strip()[:128] or None
        clean_reason = (reason or "").strip()[:256]
        now_iso = utc_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None, False, False, "job_not_found", f"unknown job {job_id}"

            if clean_idem:
                dup = self._conn.execute(
                    "SELECT id FROM job_timeout_boosts WHERE job_id = ? AND idempotency_key = ?",
                    (job_id, clean_idem),
                ).fetchone()
                if dup is not None:
                    return dict(row), False, True, None, ""

            status = JobStatus(row["status"])
            if status in TERMINAL_JOB_STATUSES:
                return (
                    dict(row),
                    False,
                    False,
                    "job_already_terminal",
                    f"job {job_id} is already in terminal status {status.value}",
                )

            if row["kind"] not in (JobKind.VERIFY_PROOF.value, JobKind.REFUTE.value):
                return (
                    dict(row),
                    False,
                    False,
                    "timeout_boost_not_supported",
                    f"timeout boost is only supported for verify_proof/refute jobs (got {row['kind']})",
                )

            old_c = int(row["extra_compile_timeout_s"] or 0)
            old_r = int(row["extra_replay_timeout_s"] or 0)
            new_c = extra_compile_timeout_s if extra_compile_timeout_s is not None else old_c + add_compile_timeout_s
            new_r = extra_replay_timeout_s if extra_replay_timeout_s is not None else old_r + add_replay_timeout_s
            if new_c < 0 or new_r < 0:
                return dict(row), False, False, "invalid_timeout_boost", "timeout boost cannot be negative"

            delta_c = new_c - old_c
            delta_r = new_r - old_r
            if status == JobStatus.RUNNING and (delta_c < 0 or delta_r < 0):
                return (
                    dict(row),
                    False,
                    False,
                    "timeout_boost_cannot_shrink",
                    "cannot shrink timeout boost on an already running job",
                )

            phase = str(row["phase"] or "")
            if status == JobStatus.RUNNING and delta_c > 0 and phase in (JobPhase.COMPILED.value, JobPhase.REPLAYING.value):
                return (
                    dict(row),
                    False,
                    False,
                    "compile_phase_already_passed",
                    f"cannot add compile timeout while job is already in phase {phase}",
                )

            if require_step_multiple and step_seconds > 0:
                if (new_c % step_seconds) != 0 or (new_r % step_seconds) != 0:
                    return (
                        dict(row),
                        False,
                        False,
                        "timeout_boost_invalid_step",
                        f"extra timeout must be a multiple of {step_seconds}s",
                    )

            if new_c > max_extra_compile_s:
                return (
                    dict(row),
                    False,
                    False,
                    "timeout_boost_exceeds_limit",
                    f"extra_compile_timeout_s={new_c}s exceeds tier maximum extra {max_extra_compile_s}s",
                )
            if new_r > max_extra_replay_s:
                return (
                    dict(row),
                    False,
                    False,
                    "timeout_boost_exceeds_limit",
                    f"extra_replay_timeout_s={new_r}s exceeds tier maximum extra {max_extra_replay_s}s",
                )

            if delta_c == 0 and delta_r == 0 and not clean_idem:
                return dict(row), False, False, None, ""

            merged_reason = clean_reason or str(row["timeout_boost_reason"] or "")
            self._conn.execute(
                """
                UPDATE jobs
                SET extra_compile_timeout_s = ?, extra_replay_timeout_s = ?, timeout_boost_reason = ?
                WHERE job_id = ?
                """,
                (new_c, new_r, merged_reason, job_id),
            )
            self._conn.execute(
                """
                INSERT INTO job_timeout_boosts (
                    job_id, actor, source, delta_compile_timeout_s, delta_replay_timeout_s,
                    total_extra_compile_timeout_s, total_extra_replay_timeout_s,
                    reason, idempotency_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    actor[:128],
                    source,
                    delta_c,
                    delta_r,
                    new_c,
                    new_r,
                    clean_reason,
                    clean_idem,
                    now_iso,
                ),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(updated), True, False, None, ""

    def get_job_row(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def list_active_pinned_shas(self) -> set[str]:
        """Return distinct `target_main_sha` values still referenced by non-terminal jobs."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT target_main_sha FROM jobs "
                "WHERE status IN ('queued', 'running') "
                "AND target_main_sha IS NOT NULL AND target_main_sha != ''"
            ).fetchall()
            return {str(r["target_main_sha"]) for r in rows}

    def is_worker_draining(self, worker_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT drain_requested FROM workers WHERE worker_id = ?", (worker_id,)
            ).fetchone()
            return bool(row and row["drain_requested"])

    def lease_next_job(
        self,
        *,
        worker_id: str,
        tier: str,
        base_snapshot_id: str | None,
        lease_timeout_s: int,
        max_concurrent_boosted_global: int = 0,
        max_concurrent_boosted_per_submitter: int = 0,
    ) -> dict[str, Any] | None:
        """Atomically claim the next queued job matching this worker's tier.

        Priority: build_base_snapshot > official goldbach-assembly > ordinary proof jobs.
        When boosted concurrency limits are configured, temporarily throttled boosted jobs
        are skipped without head-of-line blocking normal jobs behind them.
        """
        now_ts = time.time()
        now_iso = utc_iso()
        with self._lock:
            # Check worker drain state & version capability first
            wrow = self._conn.execute(
                "SELECT drain_requested, worker_version, leck_version FROM workers WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
            if wrow and wrow["drain_requested"]:
                return None

            can_run_stmt = (
                _worker_supports_v426_statement(wrow["worker_version"], wrow["leck_version"])
                if wrow is not None
                else True
            )

            target_snap = self.get_kv("target_base_snapshot_id")
            if target_snap and base_snapshot_id != target_snap:
                # Only allow claiming build_base_snapshot until synced with target snapshot
                candidates = self._conn.execute(
                    "SELECT * FROM jobs WHERE status = 'queued' AND tier = ? AND kind = 'build_base_snapshot' "
                    "ORDER BY created_at ASC LIMIT 1",
                    (tier,),
                ).fetchall()
            elif not can_run_stmt:
                # Mixed-version rolling upgrade safety: prevent pre-4.2.6 / pre-leck-0.4.0 workers
                # from leasing check_statement jobs that require external dep compilation or `leck goal`.
                candidates = self._conn.execute(
                    "SELECT * FROM jobs WHERE status = 'queued' AND tier = ? AND kind != 'check_statement' "
                    "ORDER BY CASE "
                    "WHEN kind = 'build_base_snapshot' THEN 0 "
                    "WHEN submitter = 'goldbach-assembly' THEN 1 "
                    "ELSE 2 END, created_at ASC LIMIT 64",
                    (tier,),
                ).fetchall()
            else:
                candidates = self._conn.execute(
                    "SELECT * FROM jobs WHERE status = 'queued' AND tier = ? "
                    "ORDER BY CASE "
                    "WHEN kind = 'build_base_snapshot' THEN 0 "
                    "WHEN submitter = 'goldbach-assembly' THEN 1 "
                    "ELSE 2 END, created_at ASC LIMIT 64",
                    (tier,),
                ).fetchall()
            if not candidates:
                return None

            def _submitter_key(r: sqlite3.Row) -> str:
                if r["submitter_github_id"] is not None:
                    return f"gh:{int(r['submitter_github_id'])}"
                return f"sub:{str(r['submitter'] or '').strip().lower()}"

            enforce_boost_quota = max_concurrent_boosted_global > 0 or max_concurrent_boosted_per_submitter > 0
            running_boosted_global = 0
            running_boosted_by_sub: dict[str, int] = {}
            if enforce_boost_quota:
                brows = self._conn.execute(
                    """
                    SELECT submitter, submitter_github_id FROM jobs
                    WHERE status = 'running'
                      AND (extra_compile_timeout_s > 0 OR extra_replay_timeout_s > 0)
                      AND submitter != 'goldbach-assembly'
                    """
                ).fetchall()
                running_boosted_global = len(brows)
                for br in brows:
                    k = _submitter_key(br)
                    running_boosted_by_sub[k] = running_boosted_by_sub.get(k, 0) + 1

            row = None
            for cand in candidates:
                is_user_boosted = (
                    cand["kind"] != JobKind.BUILD_BASE_SNAPSHOT.value
                    and str(cand["submitter"] or "") != "goldbach-assembly"
                    and (int(cand["extra_compile_timeout_s"] or 0) > 0 or int(cand["extra_replay_timeout_s"] or 0) > 0)
                )
                if enforce_boost_quota and is_user_boosted:
                    if max_concurrent_boosted_global > 0 and running_boosted_global >= max_concurrent_boosted_global:
                        continue
                    if max_concurrent_boosted_per_submitter > 0:
                        sk = _submitter_key(cand)
                        if running_boosted_by_sub.get(sk, 0) >= max_concurrent_boosted_per_submitter:
                            continue
                row = cand
                break
            if row is None:
                return None

            lease_token = uuid.uuid4().hex
            new_attempt = int(row["attempt"]) + 1
            lease_exp = now_ts + lease_timeout_s
            has_ext_deps = bool(row["external_dag_json"] and row["external_dag_json"] != "{}")
            init_phase = {
                JobKind.CHECK_STATEMENT.value: (
                    JobPhase.FETCHING_CACHE.value if has_ext_deps else JobPhase.CHECKING_STATEMENT.value
                ),
                JobKind.BUILD_BASE_SNAPSHOT.value: JobPhase.BUILDING_BASE.value,
            }.get(row["kind"], JobPhase.FETCHING_BUNDLE.value)
            self._conn.execute(
                """
                UPDATE jobs
                SET status = 'running', phase = ?, phase_detail = '', phase_updated_at = ?,
                    attempt = ?, worker_id = ?, lease_token = ?,
                    lease_expires_at = ?, started_at = COALESCE(started_at, ?)
                WHERE job_id = ? AND status = 'queued'
                """,
                (init_phase, now_iso, new_attempt, worker_id, lease_token, lease_exp, now_iso, row["job_id"]),
            )
            self._conn.execute(
                "UPDATE workers SET active_job_id = ?, active_stage = ?, active_progress = '' WHERE worker_id = ?",
                (row["job_id"], init_phase, worker_id),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
            return dict(updated)

    def update_job_phase(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_token: str,
        phase: JobPhase,
        detail: str = "",
        lease_timeout_s: int = 60,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Validate active lease, record fine-grained execution phase, and extend lease."""
        now_ts = time.time()
        now_iso = utc_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None, "job_not_found"
            if row["lease_token"] != lease_token or row["worker_id"] != worker_id:
                return None, "invalid_or_stale_lease"
            if row["status"] != JobStatus.RUNNING.value:
                return None, "job_not_running"

            compiled_at = now_iso if phase == JobPhase.COMPILED else row["compiled_at"]
            self._conn.execute(
                """
                UPDATE jobs
                SET phase = ?, phase_detail = ?, phase_updated_at = ?,
                    compiled_at = ?, lease_expires_at = ?
                WHERE job_id = ?
                """,
                (phase.value, detail[:512], now_iso, compiled_at, now_ts + lease_timeout_s, job_id),
            )
            self._conn.execute(
                "UPDATE workers SET active_stage = ?, active_progress = ? WHERE worker_id = ? AND active_job_id = ?",
                (phase.value, detail[:512], worker_id, job_id),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(updated), None

    def cancel_job(self, job_id: str, reason: str) -> tuple[dict[str, Any] | None, bool]:
        now_iso = utc_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None, False
            if JobStatus(row["status"]) in TERMINAL_JOB_STATUSES:
                return dict(row), False
            self._conn.execute(
                """
                UPDATE jobs
                SET status = 'cancelled', phase = 'cancelled', phase_detail = ?, phase_updated_at = ?,
                    diagnostic = ?, finished_at = ?, lease_expires_at = NULL
                WHERE job_id = ?
                """,
                (reason[:512], now_iso, reason[:4096], now_iso, job_id),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(updated), True

    def cancel_superseded_jobs_for_submitter(
        self,
        *,
        job_id: str,
        task_id: str,
        kind: JobKind,
        submitter: str,
        submitter_github_id: int | None = None,
        reason: str = "superseded_by_new_submission",
    ) -> list[dict[str, Any]]:
        """Cancel older active (queued/running) jobs for the exact same (submitter, task_id, kind).

        Strictly scoped to the same submitter so different users racing on the same task can
        never interrupt each other.
        """
        if kind not in (JobKind.VERIFY_PROOF, JobKind.REFUTE) or not task_id.strip():
            return []
        clean_sub = (submitter or "").strip()
        if submitter_github_id is not None:
            user_clause = "submitter_github_id = ?"
            user_param: Any = int(submitter_github_id)
        elif clean_sub and clean_sub.lower() not in ("contributor", "anonymous", "unknown"):
            user_clause = "LOWER(submitter) = LOWER(?)"
            user_param = clean_sub
        else:
            return []

        now_iso = utc_iso()
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT job_id FROM jobs
                WHERE task_id = ? AND kind = ? AND job_id != ?
                  AND status IN ('queued', 'running')
                  AND {user_clause}
                """,
                (task_id, kind.value, job_id, user_param),
            ).fetchall()
            if not rows:
                return []
            target_ids = [str(r["job_id"]) for r in rows]
            placeholders = ",".join("?" for _ in target_ids)
            self._conn.execute(
                f"""
                UPDATE jobs
                SET status = 'cancelled', phase = 'cancelled', phase_detail = ?, phase_updated_at = ?,
                    diagnostic = ?, finished_at = ?, lease_expires_at = NULL
                WHERE job_id IN ({placeholders}) AND status IN ('queued', 'running')
                """,
                (reason[:512], now_iso, reason[:4096], now_iso, *target_ids),
            )
            self._conn.commit()
            updated = self._conn.execute(
                f"SELECT * FROM jobs WHERE job_id IN ({placeholders})",
                target_ids,
            ).fetchall()
            return [dict(r) for r in updated if r["status"] == JobStatus.CANCELLED.value]

    def cancel_competing_jobs_for_task(
        self,
        *,
        winner_job_id: str,
        task_id: str,
        reason: str = "task_already_resolved",
    ) -> list[dict[str, Any]]:
        """Cancel all other active proof/refutation jobs for task_id once a proof is ACCEPTED."""
        if not task_id.strip():
            return []
        now_iso = utc_iso()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT job_id FROM jobs
                WHERE task_id = ? AND kind IN ('verify_proof', 'refute')
                  AND job_id != ? AND status IN ('queued', 'running')
                """,
                (task_id, winner_job_id),
            ).fetchall()
            if not rows:
                return []
            target_ids = [str(r["job_id"]) for r in rows]
            placeholders = ",".join("?" for _ in target_ids)
            self._conn.execute(
                f"""
                UPDATE jobs
                SET status = 'cancelled', phase = 'cancelled', phase_detail = ?, phase_updated_at = ?,
                    diagnostic = ?, finished_at = ?, lease_expires_at = NULL
                WHERE job_id IN ({placeholders}) AND status IN ('queued', 'running')
                """,
                (reason[:512], now_iso, reason[:4096], now_iso, *target_ids),
            )
            self._conn.commit()
            updated = self._conn.execute(
                f"SELECT * FROM jobs WHERE job_id IN ({placeholders})",
                target_ids,
            ).fetchall()
            return [dict(r) for r in updated if r["status"] == JobStatus.CANCELLED.value]

    def record_job_result(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_token: str,
        verdict: Verdict,
        error_code: str | None,
        diagnostic: str,
        manifest: ProofManifest | None,
        metrics: JobMetrics,
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        """Validate lease_token and finalize a job. Returns (job_row, error_message, transitioned)."""
        now_iso = utc_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None, "job_not_found", False
            if row["lease_token"] != lease_token or row["worker_id"] != worker_id:
                return None, "invalid_or_stale_lease", False
            if JobStatus(row["status"]) in TERMINAL_JOB_STATUSES:
                # Already finalized or cancelled while running: clear active worker slot without regressing status.
                self._conn.execute(
                    "UPDATE workers SET active_job_id = CASE WHEN active_job_id = ? THEN NULL ELSE active_job_id END, "
                    "active_stage = CASE WHEN active_job_id = ? THEN '' ELSE active_stage END, "
                    "active_progress = CASE WHEN active_job_id = ? THEN '' ELSE active_progress END "
                    "WHERE worker_id = ?",
                    (job_id, job_id, job_id, worker_id),
                )
                self._conn.commit()
                return dict(row), None, False

            # Special guard: dep_compile_oom on standard -> do not wrongly reject user proof; mark error
            new_status = {
                Verdict.ACCEPTED: JobStatus.ACCEPTED,
                Verdict.REJECTED: JobStatus.REJECTED,
                Verdict.ERROR: JobStatus.ERROR,
            }[verdict]
            kind = JobKind(row["kind"])
            archive_status = (
                ArchiveStatus.PENDING
                if (verdict == Verdict.ACCEPTED and kind in (JobKind.VERIFY_PROOF, JobKind.REFUTE))
                else ArchiveStatus.NONE
            )

            self._conn.execute(
                """
                UPDATE jobs
                SET status = ?, phase = 'completed', phase_detail = ?, phase_updated_at = ?,
                    verdict = ?, error_code = ?, diagnostic = ?,
                    manifest_json = ?, archive_status = ?, finished_at = ?, lease_expires_at = NULL
                WHERE job_id = ?
                """,
                (
                    new_status.value,
                    error_code or verdict.value,
                    now_iso,
                    verdict.value,
                    error_code,
                    diagnostic[:4096],
                    manifest.model_dump_json() if manifest else None,
                    archive_status.value,
                    now_iso,
                    job_id,
                ),
            )
            self._conn.execute(
                """
                INSERT OR REPLACE INTO job_metrics (
                    job_id, attempt, worker_id, tier, verdict,
                    queue_wait_ms, guard_ms, cache_fetch_ms, dep_compile_ms, compile_ms, leck_replay_ms,
                    total_ms, file_count, olean_total_mb, peak_mem_mb,
                    cache_hits, cache_misses, dep_rebuilt_count, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    int(row["attempt"]),
                    worker_id,
                    row["tier"],
                    verdict.value,
                    metrics.queue_wait_ms,
                    metrics.guard_ms,
                    metrics.cache_fetch_ms,
                    metrics.dep_compile_ms,
                    metrics.compile_ms,
                    metrics.leck_replay_ms,
                    metrics.total_ms,
                    metrics.file_count or int(row["file_count"]),
                    metrics.olean_total_mb,
                    metrics.peak_mem_mb,
                    metrics.cache_hits,
                    metrics.cache_misses,
                    metrics.dep_rebuilt_count,
                    now_iso,
                ),
            )
            if verdict == Verdict.ACCEPTED:
                self._conn.execute(
                    "UPDATE workers SET jobs_completed = jobs_completed + 1, "
                    "active_job_id = CASE WHEN active_job_id = ? THEN NULL ELSE active_job_id END, "
                    "active_stage = '', active_progress = '' WHERE worker_id = ?",
                    (job_id, worker_id),
                )
            else:
                self._conn.execute(
                    "UPDATE workers SET jobs_failed = jobs_failed + 1, "
                    "active_job_id = CASE WHEN active_job_id = ? THEN NULL ELSE active_job_id END, "
                    "active_stage = '', active_progress = '' WHERE worker_id = ?",
                    (job_id, worker_id),
                )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(updated), None, True

    def extend_active_leases(self, grace_seconds: float) -> int:
        """Extend lease_expires_at for all running jobs and refresh online worker heartbeats.

        Called on Master startup and whenever the reaper detects a Master-side event-loop stall,
        so healthy workers are never falsely reaped because Master itself paused or restarted.
        """
        if grace_seconds <= 0:
            return 0
        now_ts = time.time()
        min_exp = now_ts + grace_seconds
        with self._lock:
            cur = self._conn.execute(
                "UPDATE jobs SET lease_expires_at = MAX(COALESCE(lease_expires_at, ?), ?) WHERE status = 'running'",
                (min_exp, min_exp),
            )
            self._conn.execute(
                "UPDATE workers SET last_heartbeat_at = MAX(last_heartbeat_at, ?) WHERE status != 'offline'",
                (now_ts,),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def reap_expired_leases(self, lease_timeout_s: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Mark stale workers offline and recover expired running leases.

        Returns (requeued_jobs, failed_jobs).
        """
        now_ts = time.time()
        now_iso = utc_iso()
        requeued: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        with self._lock:
            self._conn.execute(
                "UPDATE workers SET status = 'offline', active_job_id = NULL, active_stage = '', active_progress = '' "
                "WHERE status != 'offline' AND last_heartbeat_at < ?",
                (now_ts - lease_timeout_s,),
            )
            expired_rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
                (now_ts,),
            ).fetchall()
            for row in expired_rows:
                if int(row["attempt"]) < int(row["max_attempts"]):
                    self._conn.execute(
                        "UPDATE jobs SET status = 'queued', phase = 'queued', phase_detail = '', "
                        "phase_updated_at = ?, compiled_at = NULL, worker_id = NULL, lease_token = NULL, "
                        "lease_expires_at = NULL WHERE job_id = ?",
                        (now_iso, row["job_id"]),
                    )
                    requeued.append(dict(row))
                else:
                    self._conn.execute(
                        "UPDATE jobs SET status = 'error', phase = 'completed', phase_detail = 'worker_lease_expired', "
                        "phase_updated_at = ?, verdict = 'error', error_code = 'worker_lease_expired', "
                        "diagnostic = 'Worker disconnected repeatedly and exceeded max_attempts', "
                        "finished_at = ?, lease_expires_at = NULL WHERE job_id = ?",
                        (now_iso, now_iso, row["job_id"]),
                    )
                    updated = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
                    failed.append(dict(updated))
            self._conn.commit()
        return requeued, failed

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
                    worker_cpu_cores, worker_mem_mb, worker_ram_mb, worker_swap_mb, worker_peak_mem_mb, active_sandboxes,
                    worker_cpu_limit, worker_mem_limit_mb, worker_swap_limit_mb,
                    active_job_id, active_stage, active_progress, last_heartbeat_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                buf.append(
                    HostHistoryPoint(
                        sampled_at=datetime.fromtimestamp(now_ts, tz=UTC),
                        cpu_pct=round(float(req.cpu_pct), 1),
                        mem_used_mb=int(req.mem_used_mb),
                        mem_total_mb=int(req.mem_total_mb),
                        zram_used_mb=zram_used,
                        slice_mem_used_mb=slice_used,
                    )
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

    # ── logs ──────────────────────────────────────────────────────────

    def append_job_log(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_token: str,
        offset: int,
        chunk: str,
        max_bytes: int,
    ) -> tuple[int, bool, str | None]:
        with self._lock:
            row = self._conn.execute(
                "SELECT worker_id, lease_token, log_path, log_bytes FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return 0, False, "job_not_found"
            if row["lease_token"] != lease_token or row["worker_id"] != worker_id:
                return 0, False, "invalid_or_stale_lease"
            log_file = Path(row["log_path"])
            log_file.parent.mkdir(parents=True, exist_ok=True)
            current_size = log_file.stat().st_size if log_file.is_file() else 0
            if current_size >= max_bytes:
                return current_size, True, None
            data = chunk.encode("utf-8")
            # Idempotent offset handling
            if offset < current_size:
                overlap = current_size - offset
                data = data[overlap:]
            if not data:
                return current_size, False, None
            truncated = False
            if current_size + len(data) > max_bytes:
                data = data[: max_bytes - current_size]
                truncated = True
            with log_file.open("ab") as fh:
                fh.write(data)
            new_size = current_size + len(data)
            self._conn.execute("UPDATE jobs SET log_bytes = ? WHERE job_id = ?", (new_size, job_id))
            self._conn.commit()
            return new_size, truncated, None

    def read_job_log(self, job_id: str, offset: int = 0, limit: int = 131_072) -> tuple[str, int, int, bool] | None:
        row = self.get_job_row(job_id)
        if row is None:
            return None
        finished = JobStatus(row["status"]) in TERMINAL_JOB_STATUSES
        log_file = Path(row["log_path"]) if row.get("log_path") else None
        if not log_file or not log_file.is_file():
            return "", 0, 0, finished
        total = log_file.stat().st_size
        start = min(max(0, offset), total)
        with log_file.open("rb") as fh:
            fh.seek(start)
            raw = fh.read(max(1, min(limit, 512 * 1024)))
        return raw.decode("utf-8", errors="replace"), start + len(raw), total, finished

    # ── cache_objects ─────────────────────────────────────────────────

    def lookup_cache_object(self, cache_key: str, kind: ArtifactKind) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cache_objects WHERE cache_key = ? AND kind = ? AND status = 'available'",
                (cache_key, kind.value),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE cache_objects SET hit_count = hit_count + 1, last_hit_at = ? WHERE cache_key = ? AND kind = ?",
                (utc_iso(), cache_key, kind.value),
            )
            self._conn.commit()
            return dict(row)

    def register_cache_object(
        self,
        *,
        cache_key: str,
        kind: ArtifactKind,
        module: str,
        base_snapshot_id: str,
        storage_key: str,
        size_bytes: int,
        sha256: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cache_objects (
                    cache_key, kind, module, base_snapshot_id, storage_key, size_bytes, sha256, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'available', ?)
                ON CONFLICT(cache_key, kind) DO UPDATE SET
                    storage_key = excluded.storage_key,
                    size_bytes = excluded.size_bytes,
                    sha256 = excluded.sha256,
                    status = 'available'
                """,
                (cache_key, kind.value, module, base_snapshot_id, storage_key, size_bytes, sha256, utc_iso()),
            )
            self._conn.commit()

    # ── archive / merge train ─────────────────────────────────────────

    def list_pending_archives(self, limit: int = 16) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE archive_status = 'pending' ORDER BY finished_at ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_job_archived(
        self,
        job_id: str,
        *,
        status: ArchiveStatus,
        commit_sha: str | None = None,
        pr_url: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET archive_status = ?, archive_commit_sha = ?, archive_pr_url = ?, archive_error = ? "
                "WHERE job_id = ?",
                (status.value, commit_sha, pr_url, error, job_id),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    # ── web_outbox ────────────────────────────────────────────────────

    def enqueue_outbox(self, *, job_id: str, event_type: str, target_url: str, payload_json: str) -> str:
        event_id = uuid.uuid4().hex
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO web_outbox (event_id, job_id, event_type, target_url, payload_json, next_retry_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, job_id, event_type, target_url, payload_json, time.time(), utc_iso()),
            )
            self._conn.commit()
        return event_id

    def due_outbox_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM web_outbox WHERE delivered_at IS NULL AND next_retry_at <= ? ORDER BY id ASC LIMIT ?",
                (time.time(), limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_outbox_delivered(self, outbox_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE web_outbox SET delivered_at = ?, last_error = '' WHERE id = ?",
                (utc_iso(), outbox_id),
            )
            self._conn.commit()

    def mark_outbox_failed(self, outbox_id: int, attempts: int, error: str) -> None:
        backoff = min(600.0, 2.0 ** min(attempts, 9))
        with self._lock:
            self._conn.execute(
                "UPDATE web_outbox SET attempts = ?, next_retry_at = ?, last_error = ? WHERE id = ?",
                (attempts, time.time() + backoff, error[:1000], outbox_id),
            )
            self._conn.commit()

    # ── views & summaries ─────────────────────────────────────────────

    def _row_to_summary(self, r: sqlite3.Row | dict[str, Any]) -> JobSummaryView:
        raw_phase = r["phase"] if "phase" in r.keys() and r["phase"] else JobPhase.QUEUED.value
        return JobSummaryView(
            job_id=r["job_id"],
            task_id=r["task_id"],
            kind=JobKind(r["kind"]),
            tier=r["tier"],
            compile_profile=r["compile_profile"] if "compile_profile" in r.keys() else None,
            extra_compile_timeout_s=int(r["extra_compile_timeout_s"] or 0) if "extra_compile_timeout_s" in r.keys() else 0,
            extra_replay_timeout_s=int(r["extra_replay_timeout_s"] or 0) if "extra_replay_timeout_s" in r.keys() else 0,
            module=r["module"],
            submitter=r["submitter"],
            status=JobStatus(r["status"]),
            phase=JobPhase(raw_phase),
            phase_detail=r["phase_detail"] or "",
            phase_updated_at=parse_dt(r["phase_updated_at"]),
            compiled_at=parse_dt(r["compiled_at"]),
            verdict=Verdict(r["verdict"]) if r["verdict"] else None,
            error_code=r["error_code"],
            worker_id=r["worker_id"],
            attempt=int(r["attempt"]),
            file_count=int(r["file_count"]),
            archive_status=ArchiveStatus(r["archive_status"]),
            archive_pr_url=r["archive_pr_url"],
            created_at=parse_dt(r["created_at"]) or utc_now(),
            started_at=parse_dt(r["started_at"]),
            finished_at=parse_dt(r["finished_at"]),
        )

    def get_job_detail(self, job_id: str) -> JobDetailResponse | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if r is None:
                return None
            mrow = self._conn.execute(
                "SELECT * FROM job_metrics WHERE job_id = ? ORDER BY attempt DESC LIMIT 1", (job_id,)
            ).fetchone()
        summary = self._row_to_summary(r)
        metrics = (
            JobMetrics(
                queue_wait_ms=int(mrow["queue_wait_ms"]),
                guard_ms=int(mrow["guard_ms"]),
                cache_fetch_ms=int(mrow["cache_fetch_ms"]),
                dep_compile_ms=int(mrow["dep_compile_ms"]),
                compile_ms=int(mrow["compile_ms"]),
                leck_replay_ms=int(mrow["leck_replay_ms"]),
                total_ms=int(mrow["total_ms"]),
                file_count=int(mrow["file_count"]),
                olean_total_mb=float(mrow["olean_total_mb"]),
                peak_mem_mb=float(mrow["peak_mem_mb"]),
                cache_hits=int(mrow["cache_hits"]),
                cache_misses=int(mrow["cache_misses"]),
                dep_rebuilt_count=int(mrow["dep_rebuilt_count"]),
            )
            if mrow
            else None
        )
        manifest = ProofManifest.model_validate_json(r["manifest_json"]) if r["manifest_json"] else None
        boost_history = self.list_job_timeout_boosts(job_id)
        return JobDetailResponse(
            **summary.model_dump(),
            entry_file=r["entry_file"],
            frozen_statement=r["frozen_statement"],
            statement_sha256=r["statement_sha256"],
            submitter_github_id=r["submitter_github_id"],
            submitted_at=parse_dt(r["submitted_at"]) or summary.created_at,
            model=r["model"],
            harness=r["harness"],
            harness_version=r["harness_version"],
            bundle_sha256=r["bundle_sha256"],
            diagnostic=r["diagnostic"],
            log_bytes=int(r["log_bytes"]),
            timeout_boost_reason=str(r["timeout_boost_reason"] or "") if "timeout_boost_reason" in r.keys() else "",
            timeout_boost_history=boost_history,
            manifest=manifest,
            metrics=metrics,
            archive_commit_sha=r["archive_commit_sha"],
            archive_error=r["archive_error"],
            submission_dag=json.loads(r["submission_dag_json"] or "{}"),
            external_dag=json.loads(r["external_dag_json"] or "{}"),
        )

    def list_jobs(
        self,
        *,
        status: str | None = None,
        kind: str | None = None,
        tier: str | None = None,
        worker_id: str | None = None,
        submitter: str | None = None,
        task_id: str | None = None,
        q: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        sort: str = "created_desc",
        points_lookup: dict[str, int] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> JobListResponse:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if tier:
            clauses.append("tier = ?")
            params.append(tier)
        if worker_id:
            clauses.append("worker_id = ?")
            params.append(worker_id)
        if submitter:
            clauses.append("submitter = ?")
            params.append(submitter)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if q and q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(job_id LIKE ? OR task_id LIKE ? OR module LIKE ? OR submitter LIKE ? OR worker_id LIKE ?)")
            params.extend([like, like, like, like, like])
        if created_after:
            clauses.append("created_at >= ?")
            params.append(created_after)
        if created_before:
            clauses.append("created_at <= ?")
            params.append(created_before)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        eff_limit = max(1, min(limit, 200))
        eff_offset = max(0, offset)
        with self._lock:
            total = int(self._conn.execute(f"SELECT COUNT(*) FROM jobs {where}", params).fetchone()[0])
            if sort in ("points_desc", "points_asc") and points_lookup is not None:
                # Cap in-memory sort scan to newest 5000 matching jobs for bounded latency;
                # rows arrive in created_at DESC so Python's stable sort breaks point ties by newest first.
                raw_rows = self._conn.execute(
                    f"SELECT * FROM jobs {where} ORDER BY created_at DESC LIMIT 5000",
                    params,
                ).fetchall()
                if sort == "points_desc":
                    raw_rows.sort(
                        key=lambda r: (
                            (0, -points_lookup[r["task_id"]]) if r["task_id"] in points_lookup else (1, 0)
                        )
                    )
                else:
                    raw_rows.sort(
                        key=lambda r: (
                            (0, points_lookup[r["task_id"]]) if r["task_id"] in points_lookup else (1, 0)
                        )
                    )
                rows = raw_rows[eff_offset : eff_offset + eff_limit]
            else:
                order_sql = "created_at ASC" if sort == "created_asc" else "created_at DESC"
                rows = self._conn.execute(
                    f"SELECT * FROM jobs {where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                    [*params, eff_limit, eff_offset],
                ).fetchall()
        total_pages = max(1, (total + eff_limit - 1) // eff_limit)
        page = (eff_offset // eff_limit) + 1
        return JobListResponse(
            total=total,
            page=page,
            page_size=eff_limit,
            total_pages=total_pages,
            limit=eff_limit,
            offset=eff_offset,
            items=[self._row_to_summary(r) for r in rows],
        )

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
                    disk_free_gb=float(freshest["disk_free_gb"]),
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
