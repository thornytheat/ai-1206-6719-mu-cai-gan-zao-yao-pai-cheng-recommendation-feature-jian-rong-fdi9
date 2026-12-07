"""Unit tests for kiln_frame_pack batch invariance and mask isolation."""

from __future__ import annotations

import unittest

from timber_kiln_feats.core import InvalidKilnInputError
from timber_kiln_feats.humidity_welford import HumidityWelfordService
from timber_kiln_feats.kiln_frame_pack import (
    KilnFramePackService,
    KilnFrameSampleInput,
    ZoneFeatureVector,
)


class TestKilnFramePack(unittest.TestCase):
    def setUp(self) -> None:
        self.welford = HumidityWelfordService(epsilon=1e-6)
        self.features = ("dry_bulb_c", "wet_bulb_c", "core_mc_pct")
        self.welford.observe_feature_dicts(
            [
                {"dry_bulb_c": 58.0, "wet_bulb_c": 51.0, "core_mc_pct": 12.5},
                {"dry_bulb_c": 62.0, "wet_bulb_c": 54.0, "core_mc_pct": 14.5},
                {"dry_bulb_c": 66.0, "wet_bulb_c": 56.0, "core_mc_pct": 16.5},
            ],
            self.features,
        )
        self.snapshot = self.welford.freeze_snapshot(self.features)
        self.packer = KilnFramePackService(self.welford)

    def test_batch_invariance_single_vs_dynamic_padded_batch(self) -> None:
        target_sample = KilnFrameSampleInput(
            kiln_id="K-TARGET",
            species="white_oak",
            schema_version=2,
            config_hash="cfg-1",
            zones=(
                ZoneFeatureVector("Z1", {"dry_bulb_c": 61.5, "wet_bulb_c": 53.5, "core_mc_pct": 14.1}),
                ZoneFeatureVector("Z2", {"dry_bulb_c": 63.0, "wet_bulb_c": 54.2, "core_mc_pct": 15.3}),
            ),
        )
        long_sibling = KilnFrameSampleInput(
            kiln_id="K-LONG-SIBLING",
            species="scots_pine",
            schema_version=2,
            config_hash="cfg-1",
            zones=tuple(
                ZoneFeatureVector(f"ZS{i}", {"dry_bulb_c": 70.0 + i, "wet_bulb_c": 58.0, "core_mc_pct": 19.0 - i})
                for i in range(6)
            ),
        )
        single_frame = self.packer.pack_single(target_sample, self.features, self.snapshot, pad_to_width=2)
        batch_out = self.packer.pack_batch([target_sample, long_sibling], self.features, self.snapshot)

        self.assertEqual(batch_out.padded_zone_width, 6)
        batched_target = batch_out.frames[0]
        self.assertEqual(batched_target.valid_mask, (1, 1, 0, 0, 0, 0))
        ok, diff = self.packer.verify_batch_invariance(single_frame, batched_target, atol=1e-9)
        self.assertTrue(ok)
        self.assertLess(diff, 1e-9)

    def test_padding_slots_zeroed_and_excluded_from_pooled_stats(self) -> None:
        sample = KilnFrameSampleInput(
            kiln_id="K-PAD",
            species="black_walnut",
            schema_version=2,
            config_hash="cfg-1",
            zones=(ZoneFeatureVector("Z1", {"dry_bulb_c": 58.0, "wet_bulb_c": 51.0, "core_mc_pct": 12.5}),),
        )
        packed = self.packer.pack_single(sample, self.features, self.snapshot, pad_to_width=5)
        self.assertEqual(packed.valid_mask, (1, 0, 0, 0, 0))
        for pad_row in packed.normalized_matrix[1:]:
            self.assertEqual(pad_row, (0.0, 0.0, 0.0))
        # Pooled mean & max must equal the single valid row, unaffected by zero padding
        self.assertAlmostEqual(packed.pooled_mean["dry_bulb_c"], packed.normalized_matrix[0][0], places=12)
        self.assertAlmostEqual(packed.pooled_max["dry_bulb_c"], packed.normalized_matrix[0][0], places=12)

    def test_empty_zone_frame_handled_cleanly(self) -> None:
        empty_sample = KilnFrameSampleInput(
            kiln_id="K-EMPTY",
            species="asian_ash",
            schema_version=2,
            config_hash="cfg-1",
            zones=(),
        )
        packed = self.packer.pack_single(empty_sample, self.features, self.snapshot, pad_to_width=3)
        self.assertEqual(packed.status_code, "EMPTY_ZONE_FRAME")
        self.assertEqual(packed.valid_mask, (0, 0, 0))
        self.assertEqual(packed.pooled_mean["dry_bulb_c"], 0.0)

    def test_empty_batch_returns_zero_size(self) -> None:
        batch_out = self.packer.pack_batch([], self.features, self.snapshot)
        self.assertEqual(batch_out.batch_size, 0)
        self.assertEqual(batch_out.frames, ())

    def test_pad_width_underflow_raises(self) -> None:
        sample = KilnFrameSampleInput(
            kiln_id="K-UNDERFLOW",
            species="white_oak",
            schema_version=2,
            config_hash="cfg-1",
            zones=(
                ZoneFeatureVector("Z1", {"dry_bulb_c": 60.0, "wet_bulb_c": 52.0, "core_mc_pct": 14.0}),
                ZoneFeatureVector("Z2", {"dry_bulb_c": 61.0, "wet_bulb_c": 53.0, "core_mc_pct": 14.5}),
            ),
        )
        with self.assertRaises(InvalidKilnInputError) as ctx:
            self.packer.pack_single(sample, self.features, self.snapshot, pad_to_width=1)
        self.assertEqual(ctx.exception.error_code, "E_PAD_WIDTH_UNDERFLOW")

    def test_zone_count_cap_exceeded_raises(self) -> None:
        too_many = KilnFrameSampleInput(
            kiln_id="K-TOO-MANY",
            species="white_oak",
            schema_version=2,
            config_hash="cfg-1",
            zones=tuple(
                ZoneFeatureVector(f"Z{i}", {"dry_bulb_c": 60.0, "wet_bulb_c": 52.0, "core_mc_pct": 14.0})
                for i in range(70)
            ),
        )
        with self.assertRaises(InvalidKilnInputError) as ctx:
            self.packer.pack_batch([too_many], self.features, self.snapshot)
        self.assertEqual(ctx.exception.error_code, "E_ZONE_COUNT_EXCEEDS_CAP")
