"""Unit tests for timber_feat_log archival, config_hash caching, and atomic export."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from timber_kiln_feats.core import WoodWalStore
from timber_kiln_feats.timber_feat_log import TimberFeatLogService


class TestTimberFeatLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = WoodWalStore(self.tmp_dir / "logs.sqlite3")
        self.svc = TimberFeatLogService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_and_query_aggregates_fallback_counts(self) -> None:
        e1 = self.svc.build_entry(
            kiln_id="K1",
            species="white_oak",
            schedule_ts_utc="2026-12-06T08:00:00Z",
            contract_version=1,
            schema_version=2,
            config_hash="cfg-h1",
            leakage_blocked_count=2,
            ood_reject_count=1,
            fallback_counts={"live_probe": 2, "chamber_peer_probe": 1, "timber_species_baseline": 0},
            frame_summary={"valid_zone_count": 3},
        )
        e2 = self.svc.build_entry(
            kiln_id="K2",
            species="european_beech",
            schedule_ts_utc="2026-12-06T09:00:00Z",
            contract_version=1,
            schema_version=2,
            config_hash="cfg-h1",
            leakage_blocked_count=1,
            ood_reject_count=2,
            fallback_counts={"live_probe": 0, "chamber_peer_probe": 1, "timber_species_baseline": 2},
            frame_summary={"valid_zone_count": 3},
        )
        id1 = self.svc.record(e1)
        id2 = self.svc.record(e2)
        self.assertGreater(id2, id1)

        summary = self.svc.query_logs("cfg-h1", limit=10)
        self.assertEqual(summary.total_returned, 2)
        self.assertEqual(summary.total_leakage_blocked, 3)
        self.assertEqual(summary.total_ood_rejected, 3)
        self.assertEqual(summary.fallback_totals["live_probe"], 2)
        self.assertEqual(summary.fallback_totals["chamber_peer_probe"], 2)
        self.assertEqual(summary.fallback_totals["timber_species_baseline"], 2)

    def test_query_cache_hit_and_invalidation(self) -> None:
        e1 = self.svc.build_entry(
            "K1", "white_oak", "2026-12-06T08:00:00Z", 1, 2, "cfg-alpha", 0, 0, {"live_probe": 1}, {}
        )
        self.svc.record(e1)
        first = self.svc.query_logs("cfg-alpha", limit=5)
        second = self.svc.query_logs("cfg-alpha", limit=5)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.svc.cache_size(), 1)

        evicted = self.svc.invalidate_for_config("cfg-beta", schema_version=3)
        self.assertEqual(evicted, 1)
        self.assertEqual(self.svc.cache_size(), 0)

    def test_filter_by_config_hash_isolates_generations(self) -> None:
        self.svc.record(self.svc.build_entry("K1", "white_oak", "2026-12-06T08:00:00Z", 1, 2, "cfg-v2", 0, 0, {}, {}))
        self.svc.record(self.svc.build_entry("K2", "white_oak", "2026-12-06T09:00:00Z", 2, 3, "cfg-v3", 1, 0, {}, {}))

        filtered = self.svc.query_logs("cfg-v3", limit=10, filter_by_config_hash=True)
        self.assertEqual(filtered.total_returned, 1)
        self.assertEqual(filtered.records[0]["kiln_id"], "K2")

    def test_atomic_json_export_succeeds_and_parses(self) -> None:
        self.svc.record(self.svc.build_entry("K1", "scots_pine", "2026-12-06T08:00:00Z", 1, 2, "cfg-exp", 1, 0, {"live_probe": 1}, {}))
        export_file = self.tmp_dir / "exports" / "audit_snapshot.json"
        res = self.svc.export_snapshot(export_file, active_config_hash="cfg-exp", limit=10)
        self.assertTrue(res.ok)
        self.assertFalse(res.fallback_used)
        self.assertIsNone(res.error_code)
        self.assertTrue(export_file.is_file())
        parsed = json.loads(export_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["record_count"], 1)
        self.assertEqual(parsed["active_config_hash"], "cfg-exp")

    def test_readonly_export_fallback_using_regular_file_parent_blocker(self) -> None:
        # Use a regular file as parent directory so OSError/NotADirectoryError triggers deterministically even as root.
        self.svc.record(self.svc.build_entry("K1", "asian_ash", "2026-12-06T08:00:00Z", 1, 2, "cfg-ro", 0, 1, {}, {}))
        blocker_file = self.tmp_dir / "not_a_directory"
        blocker_file.write_text("blocker", encoding="utf-8")
        unreachable_target = blocker_file / "nested_audit.json"

        res = self.svc.export_snapshot(unreachable_target, active_config_hash="cfg-ro", limit=10)
        self.assertFalse(res.ok)
        self.assertTrue(res.fallback_used)
        self.assertEqual(res.error_code, "E_EXPORT_READONLY_FALLBACK")
        written = Path(res.written_path)
        self.assertTrue(written.is_file())
        written.unlink(missing_ok=True)

    def test_empty_archive_query_returns_zero_totals(self) -> None:
        summary = self.svc.query_logs("cfg-empty", limit=10)
        self.assertEqual(summary.total_returned, 0)
        self.assertEqual(summary.total_leakage_blocked, 0)
        self.assertEqual(summary.total_ood_rejected, 0)
