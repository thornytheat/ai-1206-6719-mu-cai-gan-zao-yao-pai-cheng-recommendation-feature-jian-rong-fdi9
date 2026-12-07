"""Unit tests for wood_feat_vault optimistic locking and config_hash propagation."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from timber_kiln_feats.core import InvalidKilnInputError, StaleContractVersionError, WoodWalStore
from timber_kiln_feats.sensor_out_mux import SensorOutMuxService
from timber_kiln_feats.timber_feat_log import TimberFeatLogService
from timber_kiln_feats.wood_feat_vault import WoodFeatVaultService
from timber_kiln_feats.wood_ver_bridge import TimberSchemaInput, WoodVerBridgeService


class TestWoodFeatVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "vault.sqlite3"
        self.store = WoodWalStore(self.db_path)
        self.bridge = WoodVerBridgeService()
        self.sensor = SensorOutMuxService()
        self.log = TimberFeatLogService(self.store)
        self.vault = WoodFeatVaultService(
            store=self.store,
            bridge_service=self.bridge,
            sensor_service=self.sensor,
            log_service=self.log,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bootstrap_initial_contract_v2(self) -> None:
        active = self.vault.get_active_contract()
        self.assertEqual(active.version, 1)
        self.assertEqual(active.schema_version, 2)
        self.assertEqual(len(active.config_hash), 64)
        self.assertIn("emc_pct", active.schema_fields)

    def test_upgrade_and_rollback_propagate_config_hash(self) -> None:
        initial = self.vault.get_active_contract()
        # Populate caches in all 3 downstream modules under initial config_hash
        self.bridge.convert(
            TimberSchemaInput("white_oak", 1, 2, 62.0, 54.0, 14.5, 11.2, 38.0, initial.config_hash)
        )
        self.sensor.resolve_zone("Z1", "white_oak", 1_765_008_000.0, [], [], initial.config_hash)
        self.log.query_logs(initial.config_hash, limit=10)

        self.assertEqual(self.bridge.cache_size(), 1)
        self.assertEqual(self.sensor.baseline_cache_size(), 1)
        self.assertEqual(self.log.cache_size(), 1)

        up = self.vault.upgrade(expected_version=1, target_schema_version=3, operator="lead", reason="enable v3 stress")
        self.assertEqual(up.new_version, 2)
        self.assertEqual(up.new_schema_version, 3)
        self.assertNotEqual(up.previous_config_hash, up.new_config_hash)
        self.assertEqual(up.evicted_caches, {"sensor_out_mux": 1, "timber_feat_log": 1, "wood_ver_bridge": 1})
        self.assertEqual(self.bridge.cache_size(), 0)
        self.assertEqual(self.sensor.baseline_cache_size(), 0)
        self.assertEqual(self.log.cache_size(), 0)

        rb = self.vault.rollback(expected_version=2, target_schema_version=1, operator="lead", reason="revert to v1")
        self.assertEqual(rb.new_version, 3)
        self.assertEqual(rb.new_schema_version, 1)
        self.assertNotEqual(rb.new_config_hash, up.new_config_hash)

    def test_stale_version_rejected_optimistically(self) -> None:
        self.vault.upgrade(expected_version=1, target_schema_version=3, operator="user_a", reason="first upgrade")
        with self.assertRaises(StaleContractVersionError) as ctx:
            self.vault.upgrade(expected_version=1, target_schema_version=3, operator="user_b", reason="stale submit")
        self.assertEqual(ctx.exception.error_code, "E_STALE_CONTRACT_VERSION")
        self.assertEqual(self.vault.get_active_contract().version, 2)

    def test_invalid_upgrade_direction_rejected(self) -> None:
        self.vault.upgrade(expected_version=1, target_schema_version=3)
        with self.assertRaises(InvalidKilnInputError) as ctx:
            self.vault.upgrade(expected_version=2, target_schema_version=1)
        self.assertEqual(ctx.exception.error_code, "E_INVALID_UPGRADE_DIRECTION")

    def test_invalid_rollback_direction_rejected(self) -> None:
        with self.assertRaises(InvalidKilnInputError) as ctx:
            self.vault.rollback(expected_version=1, target_schema_version=3)
        self.assertEqual(ctx.exception.error_code, "E_INVALID_ROLLBACK_DIRECTION")

    def test_contract_history_and_invalidation_events_recorded(self) -> None:
        self.vault.upgrade(expected_version=1, target_schema_version=3, operator="eng1", reason="step up")
        self.vault.rollback(expected_version=2, target_schema_version=2, operator="eng2", reason="step back")
        hist = self.vault.history(limit=10)
        self.assertEqual(len(hist), 3)
        self.assertEqual(hist[0]["action"], "rollback")
        self.assertEqual(hist[1]["action"], "upgrade")
        self.assertEqual(hist[2]["action"], "bootstrap")
        self.assertEqual(len(self.vault.invalidation_events()), 2)
