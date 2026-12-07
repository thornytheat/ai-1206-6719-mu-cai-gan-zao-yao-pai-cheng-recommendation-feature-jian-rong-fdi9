"""Unit tests for humidity_welford numerical stability and empty-bucket safety."""

from __future__ import annotations

import math
import unittest

from timber_kiln_feats.humidity_welford import HumidityWelfordService
from timber_kiln_feats.humidity_welford.psychro_welford import WelfordAccumulator


class TestHumidityWelford(unittest.TestCase):
    def test_large_offset_cancellation_vs_naive(self) -> None:
        # Anti-naive counterexample: naive E[x^2] - E[x]^2 cancels on large offset 1e9 + small perturbations.
        values = [1e9 + 1.0, 1e9 + 2.0, 1e9 + 3.0, 1e9 + 4.0]
        naive_mean = sum(values) / len(values)
        naive_mean_sq = sum(v * v for v in values) / len(values)
        naive_var = naive_mean_sq - (naive_mean * naive_mean)

        svc = HumidityWelfordService(epsilon=1e-6)
        stats = svc.observe_batch("dry_bulb_c", values)
        # True population variance of [1, 2, 3, 4] is 1.25
        self.assertAlmostEqual(stats.variance, 1.25, places=6)
        self.assertNotAlmostEqual(naive_var, 1.25, places=1)

    def test_zero_variance_constant_stream_no_div_zero(self) -> None:
        svc = HumidityWelfordService(epsilon=1e-6)
        stats = svc.observe_batch("core_mc_pct", [12.5, 12.5, 12.5, 12.5])
        self.assertEqual(stats.status_code, "ZERO_VARIANCE_CLAMPED")
        self.assertEqual(stats.variance, 0.0)

        snap = svc.freeze_snapshot(["core_mc_pct"])
        norm = svc.normalize_with_snapshot(snap, {"core_mc_pct": 12.5})
        self.assertEqual(norm["core_mc_pct"].normalized_value, 0.0)
        self.assertTrue(math.isfinite(norm["core_mc_pct"].stddev))

    def test_empty_probe_stream_protection(self) -> None:
        svc = HumidityWelfordService(epsilon=1e-6)
        snap = svc.freeze_snapshot(["wet_bulb_depression_c"])
        self.assertEqual(snap.channels["wet_bulb_depression_c"].status_code, "EMPTY_PROBE_STREAM")
        res = svc.normalize_with_snapshot(snap, {"wet_bulb_depression_c": 8.0})
        self.assertEqual(res["wet_bulb_depression_c"].normalized_value, 0.0)
        self.assertEqual(res["wet_bulb_depression_c"].status_code, "EMPTY_PROBE_STREAM")

    def test_chan_parallel_merge_matches_single_stream(self) -> None:
        stream_a = [58.1, 60.4, 62.2, 59.8]
        stream_b = [61.5, 63.0, 57.9, 60.1, 64.2]

        acc_full = WelfordAccumulator("dry_bulb_c", epsilon=1e-6)
        acc_full.update_batch(stream_a + stream_b)

        acc_a = WelfordAccumulator("dry_bulb_c", epsilon=1e-6)
        acc_a.update_batch(stream_a)
        acc_b = WelfordAccumulator("dry_bulb_c", epsilon=1e-6)
        acc_b.update_batch(stream_b)
        merged = acc_a.merge(acc_b)

        self.assertEqual(merged.stats().count, acc_full.stats().count)
        self.assertAlmostEqual(merged.stats().mean, acc_full.stats().mean, places=10)
        self.assertAlmostEqual(merged.stats().variance, acc_full.stats().variance, places=10)

    def test_crack_bucket_zero_positive_and_empty_no_crash(self) -> None:
        svc = HumidityWelfordService()
        empty_res = svc.score_crack_bucket([], [])
        self.assertEqual(empty_res.status_code, "EMPTY_PROBE_STREAM")
        self.assertEqual(empty_res.pr_auc, 0.0)

        zero_pos = svc.score_crack_bucket([0, 0, 0, 0], [0.1, 0.2, 0.8, 0.05])
        self.assertEqual(zero_pos.status_code, "ZERO_POSITIVE_LABELS")
        self.assertEqual(zero_pos.positive_samples, 0)
        self.assertEqual(zero_pos.f1, 0.0)

    def test_imbalanced_crack_bucket_pr_auc(self) -> None:
        svc = HumidityWelfordService()
        labels = [0, 0, 0, 0, 0, 0, 0, 0, 1, 1]
        scores = [0.05, 0.1, 0.12, 0.15, 0.2, 0.25, 0.3, 0.4, 0.85, 0.92]
        metrics = svc.score_crack_bucket(labels, scores, threshold=0.5)
        self.assertEqual(metrics.status_code, "OK")
        self.assertAlmostEqual(metrics.positive_rate, 0.2, places=6)
        self.assertAlmostEqual(metrics.precision, 1.0, places=6)
        self.assertAlmostEqual(metrics.recall, 1.0, places=6)
        self.assertAlmostEqual(metrics.pr_auc, 1.0, places=6)
