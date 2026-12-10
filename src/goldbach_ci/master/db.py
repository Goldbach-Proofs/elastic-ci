"""SQLite WAL state store for Goldbach CI Master (modular domain mixins)."""

from __future__ import annotations

from .db_analytics import AnalyticsMixin
from .db_cache import CacheAndOutboxMixin
from .db_jobs import JobsMixin
from .db_schema import (
    MIN_STATEMENT_LECK_VERSION,
    MIN_STATEMENT_WORKER_VERSION,
    SCHEMA_SQL,
    MasterStoreBase,
    _parse_semver_tuple,
    _worker_supports_statement_goal,
    parse_dt,
    utc_iso,
    utc_now,
)
from .db_workers import WorkersMixin

__all__ = [
    "MIN_STATEMENT_LECK_VERSION",
    "MIN_STATEMENT_WORKER_VERSION",
    "SCHEMA_SQL",
    "MasterStore",
    "_parse_semver_tuple",
    "_worker_supports_statement_goal",
    "parse_dt",
    "utc_iso",
    "utc_now",
]


class MasterStore(
    JobsMixin,
    WorkersMixin,
    CacheAndOutboxMixin,
    AnalyticsMixin,
    MasterStoreBase,
):
    """Unified SQLite WAL state store composed from domain mixins."""
