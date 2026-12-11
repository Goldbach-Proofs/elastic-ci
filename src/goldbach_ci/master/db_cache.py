"""Cache objects, archive merge train state, and web outbox for MasterStore."""

from __future__ import annotations

import time
import uuid
from typing import Any

from ..shared.protocol import (
    ArchiveStatus,
    ArtifactKind,
)
from .db_schema import (
    utc_iso,
)


class CacheAndOutboxMixin:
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
        now_iso = utc_iso()
        with self._lock:
            if event_type in ("completed", "cancelled"):
                # Terminal event supersedes any undelivered ephemeral running/phase updates for the same job.
                self._conn.execute(
                    """
                    UPDATE web_outbox
                    SET delivered_at = ?, last_error = 'superseded_by_terminal'
                    WHERE job_id = ? AND delivered_at IS NULL AND event_type IN ('running', 'phase')
                    """,
                    (now_iso, job_id),
                )
            elif event_type == "phase":
                # Keep only the latest pending phase update per job.
                self._conn.execute(
                    """
                    UPDATE web_outbox
                    SET delivered_at = ?, last_error = 'superseded_by_newer_phase'
                    WHERE job_id = ? AND delivered_at IS NULL AND event_type = 'phase'
                    """,
                    (now_iso, job_id),
                )
            self._conn.execute(
                """
                INSERT INTO web_outbox (event_id, job_id, event_type, target_url, payload_json, next_retry_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, job_id, event_type, target_url, payload_json, time.time(), now_iso),
            )
            self._conn.commit()
        return event_id

    def coalesce_obsolete_outbox(self) -> int:
        """Retire undelivered running/phase outbox rows for jobs that have already reached a terminal state."""
        now_iso = utc_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE web_outbox
                SET delivered_at = ?, last_error = 'superseded_by_terminal'
                WHERE delivered_at IS NULL
                  AND event_type IN ('running', 'phase')
                  AND job_id IN (
                      SELECT job_id FROM jobs WHERE status IN ('accepted', 'rejected', 'cancelled', 'error')
                  )
                """,
                (now_iso,),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def due_outbox_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM web_outbox
                WHERE delivered_at IS NULL AND next_retry_at <= ?
                ORDER BY attempts ASC,
                         CASE event_type
                             WHEN 'completed' THEN 0
                             WHEN 'cancelled' THEN 0
                             WHEN 'archived' THEN 1
                             ELSE 2
                         END ASC,
                         next_retry_at ASC,
                         id ASC
                LIMIT ?
                """,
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
