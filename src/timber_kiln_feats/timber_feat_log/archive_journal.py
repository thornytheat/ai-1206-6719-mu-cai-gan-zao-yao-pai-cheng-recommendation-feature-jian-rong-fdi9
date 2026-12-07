"""Archive summarization and atomic snapshot serialization helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from timber_kiln_feats.core import ExportOutcome, WoodWalStore, atomic_write_json
from timber_kiln_feats.timber_feat_log.contracts import (
    ArchiveExportResult,
    ArchiveQuerySummary,
    KilnArchiveEntry,
)


def summarize_archive_rows(
    rows: Sequence[dict[str, Any]],
    active_config_hash: str,
    cache_hit: bool,
) -> ArchiveQuerySummary:
    """Aggregate fallback tier counters, leakage blocks, and OOD rejects."""
    tier_totals: dict[str, int] = {
        "live_probe": 0,
        "chamber_peer_probe": 0,
        "timber_species_baseline": 0,
    }
    leak_total = 0
    ood_total = 0
    for row in rows:
        leak_total += int(row.get("leakage_blocked_count", 0))
        ood_total += int(row.get("ood_reject_count", 0))
        fb = row.get("fallback_counts", {})
        for tier, cnt in fb.items():
            tier_totals[tier] = tier_totals.get(tier, 0) + int(cnt)
    return ArchiveQuerySummary(
        active_config_hash=active_config_hash,
        total_returned=len(rows),
        cache_hit=cache_hit,
        records=tuple(rows),
        fallback_totals=tier_totals,
        total_leakage_blocked=leak_total,
        total_ood_rejected=ood_total,
    )


def persist_archive_entry(store: WoodWalStore, entry: KilnArchiveEntry) -> int:
    return store.append_archive_record(
        kiln_id=entry.kiln_id,
        species=entry.species,
        schedule_ts_utc=entry.schedule_ts_utc,
        contract_version=entry.contract_version,
        schema_version=entry.schema_version,
        config_hash=entry.config_hash,
        leakage_blocked_count=entry.leakage_blocked_count,
        ood_reject_count=entry.ood_reject_count,
        fallback_counts=entry.fallback_counts,
        frame_summary=entry.frame_summary,
    )


def export_archive_snapshot(
    store: WoodWalStore,
    export_path: str | Path,
    active_config_hash: str,
    limit: int = 100,
    filter_by_config_hash: bool = False,
) -> ArchiveExportResult:
    """Atomically write JSON audit snapshot, falling back cleanly on read-only targets."""
    query_hash = active_config_hash if filter_by_config_hash else None
    rows = store.query_archive_records(config_hash=query_hash, limit=limit)
    summary = summarize_archive_rows(rows, active_config_hash=active_config_hash, cache_hit=False)
    payload = {
        "active_config_hash": active_config_hash,
        "record_count": summary.total_returned,
        "total_leakage_blocked": summary.total_leakage_blocked,
        "total_ood_rejected": summary.total_ood_rejected,
        "fallback_totals": summary.fallback_totals,
        "records": list(summary.records),
    }
    outcome: ExportOutcome = atomic_write_json(export_path, payload, config_hash=active_config_hash)
    return ArchiveExportResult(
        ok=outcome.ok,
        target_path=outcome.target_path,
        written_path=outcome.written_path,
        fallback_used=outcome.fallback_used,
        error_code=outcome.error_code,
        record_count=summary.total_returned,
        config_hash=active_config_hash,
    )
