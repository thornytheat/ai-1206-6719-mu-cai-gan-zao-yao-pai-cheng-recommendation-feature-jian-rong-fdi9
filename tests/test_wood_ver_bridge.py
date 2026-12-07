"""Unit tests for wood_ver_bridge multi-generation species schema conversion."""

from __future__ import annotations

import unittest

from timber_kiln_feats.core import InvalidKilnInputError
from timber_kiln_feats.wood_ver_bridge import TimberSchemaInput, WoodVerBridgeService


class TestWoodVerBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = WoodVerBridgeService()

    def test_v1_to_v3_derives_emc_gradient_and_stress(self) -> None:
        out = self.svc.convert(
            TimberSchemaInput(
                species="white_oak",
                source_version=1,
                target_version=3,
                dry_bulb_c=62.0,
                wet_bulb_c=54.0,
                core_mc_pct=18.0,
                shell_mc_pct=11.0,
                board_thickness_mm=38.0,
                config_hash="cfg-hash-a",
            )
        )
        self.assertIn("emc_pct", out.fields)
        self.assertIn("stress_index", out.fields)
        self.assertAlmostEqual(out.fields["wet_bulb_depression_c"], 8.0, places=6)
        self.assertGreater(out.fields["emc_pct"], 5.0)
        self.assertLess(out.fields["emc_pct"], 20.0)
        self.assertAlmostEqual(out.fields["moisture_gradient_pct_per_mm"], (18.0 - 11.0) / 38.0, places=5)
        self.assertGreater(out.fields["stress_index"], 0.0)
        self.assertFalse(out.cache_hit)

    def test_v3_to_v1_rollback_projection_strips_v2_v3_fields(self) -> None:
        out = self.svc.convert(
            TimberSchemaInput(
                species="black_walnut",
                source_version=3,
                target_version=1,
                dry_bulb_c=58.0,
                wet_bulb_c=51.0,
                core_mc_pct=13.0,
                shell_mc_pct=10.4,
                board_thickness_mm=32.0,
                config_hash="cfg-hash-b",
                provided_emc_pct=10.8,
                provided_stress_index=0.14,
            )
        )
        self.assertEqual(
            sorted(out.fields.keys()),
            ["core_mc_pct", "dry_bulb_c", "shell_mc_pct", "wet_bulb_c"],
        )

    def test_v2_preserves_provided_emc_when_upgrading_to_v3(self) -> None:
        out = self.svc.convert(
            TimberSchemaInput(
                species="scots_pine",
                source_version=2,
                target_version=3,
                dry_bulb_c=70.0,
                wet_bulb_c=58.0,
                core_mc_pct=15.0,
                shell_mc_pct=12.0,
                board_thickness_mm=45.0,
                config_hash="cfg-hash-c",
                provided_emc_pct=9.25,
            )
        )
        self.assertEqual(out.fields["emc_pct"], 9.25)
        self.assertIn("stress_index", out.derived_fields)

    def test_cache_hit_and_config_hash_invalidation(self) -> None:
        req = TimberSchemaInput(
            species="european_beech",
            source_version=1,
            target_version=2,
            dry_bulb_c=60.0,
            wet_bulb_c=52.5,
            core_mc_pct=16.0,
            shell_mc_pct=12.1,
            board_thickness_mm=40.0,
            config_hash="hash-v1",
        )
        first = self.svc.convert(req)
        second = self.svc.convert(req)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.svc.cache_size(), 1)

        evicted = self.svc.invalidate_for_config("hash-v2", schema_version=3)
        self.assertEqual(evicted, 1)
        self.assertEqual(self.svc.cache_size(), 0)

    def test_unknown_species_raises_structured_error(self) -> None:
        with self.assertRaises(InvalidKilnInputError) as ctx:
            self.svc.convert(
                TimberSchemaInput(
                    species="martian_redwood",
                    source_version=1,
                    target_version=2,
                    dry_bulb_c=60.0,
                    wet_bulb_c=50.0,
                    core_mc_pct=14.0,
                    shell_mc_pct=11.0,
                    board_thickness_mm=30.0,
                    config_hash="h1",
                )
            )
        self.assertEqual(ctx.exception.error_code, "E_UNKNOWN_SPECIES")

    def test_unsupported_schema_version_raises(self) -> None:
        with self.assertRaises(InvalidKilnInputError) as ctx:
            self.svc.convert(
                TimberSchemaInput(
                    species="white_oak",
                    source_version=1,
                    target_version=9,
                    dry_bulb_c=60.0,
                    wet_bulb_c=50.0,
                    core_mc_pct=14.0,
                    shell_mc_pct=11.0,
                    board_thickness_mm=30.0,
                    config_hash="h1",
                )
            )
        self.assertEqual(ctx.exception.error_code, "E_UNSUPPORTED_SCHEMA_VERSION")
