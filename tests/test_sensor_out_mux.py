"""Unit tests for sensor_out_mux three-tier fallback and Helmholtz OOD rejection."""

from __future__ import annotations

import unittest

from timber_kiln_feats.sensor_out_mux import SensorCandidate, SensorOutMuxService


class TestSensorOutMux(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = SensorOutMuxService()
        self.schedule_ts = 1_765_008_000.0

    def test_tier1_live_probe_selected_when_fresh_and_valid(self) -> None:
        live = SensorCandidate("P1", "Z1", self.schedule_ts - 45.0, 62.0, 54.0, 14.2, 11.0)
        peer = SensorCandidate("P2", "Z2", self.schedule_ts - 20.0, 61.0, 53.0, 15.0, 11.5)
        res = self.svc.resolve_zone("Z1", "white_oak", self.schedule_ts, [live], [live, peer], "cfg-1")
        self.assertEqual(res.tier_used, "live_probe")
        self.assertEqual(res.selected_probe_id, "P1")
        self.assertEqual(res.status_code, "OK_LIVE_PROBE")
        self.assertGreater(res.calibrated_confidence, 0.5)

    def test_tier2_peer_probe_fallback_when_live_stale(self) -> None:
        stale_live = SensorCandidate("P1-STALE", "Z1", self.schedule_ts - 1800.0, 62.0, 54.0, 14.2, 11.0)
        peer = SensorCandidate("P2-PEER", "Z2", self.schedule_ts - 120.0, 60.5, 52.5, 15.6, 12.0)
        res = self.svc.resolve_zone("Z1", "european_beech", self.schedule_ts, [stale_live], [stale_live, peer], "cfg-1")
        self.assertEqual(res.tier_used, "chamber_peer_probe")
        self.assertIn("P2-PEER", res.selected_probe_id)
        self.assertEqual(res.status_code, "DEGRADED_PEER_PROBE_FALLBACK")

    def test_tier3_species_baseline_when_empty_or_all_offline(self) -> None:
        res = self.svc.resolve_zone("Z1", "asian_ash", self.schedule_ts, [], [], "cfg-1")
        self.assertEqual(res.tier_used, "timber_species_baseline")
        self.assertEqual(res.selected_probe_id, "BASELINE[asian_ash]")
        self.assertEqual(res.dry_bulb_c, 61.0)
        self.assertEqual(res.core_mc_pct, 14.0)
        self.assertEqual(res.status_code, "TIMBER_SPECIES_BASELINE_FALLBACK")

    def test_helmholtz_ood_rejects_impossible_wet_bulb_and_mc(self) -> None:
        corrupt = SensorCandidate("P-OOD", "Z3", self.schedule_ts - 15.0, 46.0, 68.5, 245.0, -4.0)
        assess = self.svc.assess_candidate("european_beech", corrupt)
        self.assertTrue(assess.ood_rejected)
        self.assertEqual(assess.error_code, "E_OOD_THERMODYNAMIC_VIOLATION")
        self.assertIn("WET_BULB_EXCEEDS_DRY_BULB", assess.violation_reasons)
        self.assertIn("CORE_MC_IMPOSSIBLE_PCT", assess.violation_reasons)
        self.assertLess(assess.calibrated_confidence, 0.1)

        # Ensure OOD live probe falls back to species baseline cleanly when no peer exists
        res = self.svc.resolve_zone("Z3", "european_beech", self.schedule_ts, [corrupt], [corrupt], "cfg-1")
        self.assertEqual(res.tier_used, "timber_species_baseline")
        self.assertIn("P-OOD", res.ood_rejected_probes)

    def test_calibration_ece_and_confidence_ordering(self) -> None:
        in_dist = SensorCandidate("P-GOOD", "Z1", self.schedule_ts - 10.0, 62.0, 54.0, 14.5, 11.2)
        near_edge = SensorCandidate("P-EDGE", "Z1", self.schedule_ts - 10.0, 79.0, 52.0, 26.0, 10.0)
        ood = SensorCandidate("P-BAD", "Z1", self.schedule_ts - 10.0, 45.0, 75.0, 220.0, 5.0)
        a_good = self.svc.assess_candidate("white_oak", in_dist)
        a_edge = self.svc.assess_candidate("white_oak", near_edge)
        a_ood = self.svc.assess_candidate("white_oak", ood)

        self.assertGreater(a_good.calibrated_confidence, a_edge.calibrated_confidence)
        self.assertGreater(a_edge.calibrated_confidence, a_ood.calibrated_confidence)
        ece = self.svc.calibration_ece([0.9, 0.85, 0.15, 0.1], [1, 1, 0, 0], num_bins=5)
        self.assertLess(ece, 0.2)

    def test_config_hash_baseline_cache_invalidation(self) -> None:
        self.svc.resolve_zone("Z1", "white_oak", self.schedule_ts, [], [], "hash-old")
        self.assertEqual(self.svc.baseline_cache_size(), 1)
        evicted = self.svc.invalidate_for_config("hash-new", schema_version=3)
        self.assertEqual(evicted, 1)
        self.assertEqual(self.svc.baseline_cache_size(), 0)
