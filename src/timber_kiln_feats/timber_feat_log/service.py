"""Public service facade for config-hash-bound feature archive logging."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any

from timber_kiln_feats.core import WoodWalStore
from timber_kiln_feats.timber_feat_log.archive_journal import (
    export_archive_snapshot,
    persist_archive_entry,
    summarize_archive_rows,
)
from timber_kiln_feats.timber_feat_log.contracts import (
    ArchiveExportResult,
    ArchiveQuerySummary,
    KilnArchiveEntry,
)


class TimberFeatLogService:
    """Archives assembled kiln frames and purges summary caches on config_hash change."""

    def __init__(self, store: WoodWalStore) -> None:
        self._store = store
        self._active_config_hash: str = ""
        self._summary_cache: dict[tuple[str, int, bool], ArchiveQuerySummary] = {}
        self._lock = threading.RLock()

    def invalidate_for_config(self, new_config_hash: str, schema_version: int = 0) -> int:
        with self._lock:
            evicted = len(self._summary_cache)
            self._summary_cache.clear()
            self._active_config_hash = new_config_hash
            return evicted

    def cache_size(self) -> int:
        with self._lock:
            return len(self._summary_cache)

    def record(self, entry: KilnArchiveEntry) -> int:
        with self._lock:
            row_id = persist_archive_entry(self._store, entry)
            self._summary_cache.clear()
            self._active_config_hash = entry.config_hash
            return row_id

    def query_logs(
        self,
        active_config_hash: str,
        limit: int = 50,
        filter_by_config_hash: bool = False,
    ) -> ArchiveQuerySummary:
        cache_key = (active_config_hash, int(limit), bool(filter_by_config_hash))
        with self._lock:
            if self._active_config_hash and active_config_hash != self._active_config_hash:
                self._summary_cache.clear()
                self._active_config_hash = active_config_hash
            cached = self._summary_cache.get(cache_key)
            if cached is not None:
                return ArchiveQuerySummary(
                    active_config_hash=cached.active_config_hash,
                    total_returned=cached.total_returned,
                    cache_hit=True,
                    records=cached.records,
                    fallback_totals=dict(cached.fallback_totals),
                    total_leakage_blocked=cached.total_leakage_blocked,
                    total_ood_rejected=cached.total_ood_rejected,
                )
            query_hash = active_config_hash if filter_by_config_hash else None
            rows = self._store.query_archive_records(config_hash=query_hash, limit=limit)
            summary = summarize_archive_rows(rows, active_config_hash=active_config_hash, cache_hit=False)
            self._summary_cache[cache_key] = summary
            if not self._active_config_hash:
                self._active_config_hash = active_config_hash
            return summary

    def export_snapshot(
        self,
        export_path: str | Path,
        active_config_hash: str,
        limit: int = 100,
        filter_by_config_hash: bool = False,
    ) -> ArchiveExportResult:
        return export_archive_snapshot(
            store=self._store,
            export_path=export_path,
            active_config_hash=active_config_hash,
            limit=limit,
            filter_by_config_hash=filter_by_config_hash,
        )

    def build_entry(
        self,
        kiln_id: str,
        species: str,
        schedule_ts_utc: str,
        contract_version: int,
        schema_version: int,
        config_hash: str,
        leakage_blocked_count: int,
        ood_reject_count: int,
        fallback_counts: dict[str, int],
        frame_summary: dict[str, Any],
    ) -> KilnArchiveEntry:
        return KilnArchiveEntry(
            kiln_id=kiln_id,
            species=species,
            schedule_ts_utc=schedule_ts_utc,
            contract_version=contract_version,
            schema_version=schema_version,
            config_hash=config_hash,
            leakage_blocked_count=leakage_blocked_count,
            ood_reject_count=ood_reject_count,
            fallback_counts=fallback_counts,
            frame_summary=frame_summary,
        )
