"""Data contracts for kiln feature archive logging and atomic JSON export."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class KilnArchiveEntry:
    kiln_id: str
    species: str
    schedule_ts_utc: str
    contract_version: int
    schema_version: int
    config_hash: str
    leakage_blocked_count: int
    ood_reject_count: int
    fallback_counts: dict[str, int]
    frame_summary: dict[str, Any]


@dataclass(frozen=True)
class ArchiveQuerySummary:
    active_config_hash: str
    total_returned: int
    cache_hit: bool
    records: tuple[dict[str, Any], ...]
    fallback_totals: dict[str, int]
    total_leakage_blocked: int
    total_ood_rejected: int


@dataclass(frozen=True)
class ArchiveExportResult:
    ok: bool
    target_path: str
    written_path: str
    fallback_used: bool
    error_code: str | None
    record_count: int
    config_hash: str
