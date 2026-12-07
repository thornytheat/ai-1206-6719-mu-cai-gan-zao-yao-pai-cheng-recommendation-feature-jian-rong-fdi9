"""Unit tests for lumber_cut_guard point-in-time cutoff and DAG cycle checks."""

from __future__ import annotations

import unittest

from timber_kiln_feats.core import InvalidKilnInputError
from timber_kiln_feats.lumber_cut_guard import (
    CycleDetectionError,
    DerivedFeatureEdge,
    LumberCutGuardService,
)


class TestLumberCutGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = LumberCutGuardService()

    def test_utc_offset_equivalence_z_and_plus8(self) -> None:
        ts_utc = self.svc.parse_ts("2026-12-06T08:00:00Z")
        ts_beijing = self.svc.parse_ts("2026-12-06T16:00:00+08:00")
        self.assertEqual(ts_utc, ts_beijing)

    def test_naive_timestamp_rejected(self) -> None:
        with self.assertRaises(InvalidKilnInputError) as ctx:
            self.svc.parse_ts("2026-12-06T08:00:00")
        self.assertEqual(ctx.exception.error_code, "E_NAIVE_TIMESTAMP")

    def test_future_crack_label_blocked_and_invariant(self) -> None:
        base_zone = {
            "zone_id": "Z1",
            "probes": [
                {"probe_id": "P1", "ts": "2026-12-06T07:55:00Z", "dry_bulb_c": 60.0, "wet_bulb_c": 52.0, "core_mc_pct": 14.0, "shell_mc_pct": 11.0},
                {"probe_id": "P_FUTURE", "ts": "2026-12-06T08:05:00Z", "dry_bulb_c": 99.0, "wet_bulb_c": 40.0, "core_mc_pct": 5.0, "shell_mc_pct": 4.0},
            ],
            "crack_labels": [
                {"label_id": "L_PAST", "ts": "2026-12-06T07:30:00Z", "crack_rate": 0.02},
                {"label_id": "L_BOUNDARY_AT_SCHED", "ts": "2026-12-06T08:00:00Z", "crack_rate": 0.85},
                {"label_id": "L_POST_DRY", "ts": "2026-12-06T11:00:00Z", "crack_rate": 0.99},
            ],
        }
        mutated_zone = {
            "zone_id": "Z1",
            "probes": [
                {"probe_id": "P1", "ts": "2026-12-06T07:55:00Z", "dry_bulb_c": 60.0, "wet_bulb_c": 52.0, "core_mc_pct": 14.0, "shell_mc_pct": 11.0},
                {"probe_id": "P_FUTURE", "ts": "2026-12-06T08:05:00Z", "dry_bulb_c": 120.0, "wet_bulb_c": 30.0, "core_mc_pct": 1.0, "shell_mc_pct": 1.0},
            ],
            "crack_labels": [
                {"label_id": "L_PAST", "ts": "2026-12-06T07:30:00Z", "crack_rate": 0.02},
                {"label_id": "L_BOUNDARY_AT_SCHED", "ts": "2026-12-06T08:00:00Z", "crack_rate": 0.11},
                {"label_id": "L_POST_DRY", "ts": "2026-12-06T11:00:00Z", "crack_rate": 0.01},
            ],
        }
        req_a = self.svc.build_zone_guard_request("K1", base_zone, "2026-12-06T08:00:00Z", lookback_sec=3600)
        req_b = self.svc.build_zone_guard_request("K1", mutated_zone, "2026-12-06T08:00:00Z", lookback_sec=3600)
        rep_a, dag_a = self.svc.guard_zone_telemetry(req_a)
        rep_b, _ = self.svc.guard_zone_telemetry(req_b)

        self.assertTrue(dag_a.acyclic)
        self.assertEqual(len(rep_a.allowed_probes), 1)
        self.assertEqual(len(rep_a.blocked_probes), 1)
        self.assertEqual(len(rep_a.blocked_crack_labels), 2)
        self.assertEqual(rep_a.leakage_blocked_count, 3)
        self.assertEqual(rep_a.historical_crack_rate, 0.02)
        self.assertEqual(rep_a.historical_crack_rate, rep_b.historical_crack_rate)
        self.assertEqual(rep_a.allowed_probes[0].dry_bulb_c, rep_b.allowed_probes[0].dry_bulb_c)
        self.assertIn("E_FUTURE_LEAKAGE_BLOCKED", rep_a.reason_codes)

    def test_self_loop_and_multi_hop_cycle_detected(self) -> None:
        edges = (
            DerivedFeatureEdge("core_mc_pct", "moisture_gradient"),
            DerivedFeatureEdge("moisture_gradient", "stress_index"),
            DerivedFeatureEdge("stress_index", "core_mc_pct"),
        )
        req = self.svc.build_zone_guard_request(
            "K1",
            {"zone_id": "Z1", "probes": []},
            "2026-12-06T08:00:00Z",
            dag_edges=edges,
        )
        with self.assertRaises(CycleDetectionError) as ctx:
            self.svc.guard_zone_telemetry(req, raise_on_cycle=True)
        self.assertEqual(ctx.exception.error_code, "E_DAG_CYCLE")
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])
        self.assertGreaterEqual(len(ctx.exception.cycle_path), 4)

    def test_self_reference_cycle_non_raising_report(self) -> None:
        edges = (DerivedFeatureEdge("emc_pct", "emc_pct"),)
        req = self.svc.build_zone_guard_request(
            "K1",
            {"zone_id": "Z1", "probes": []},
            "2026-12-06T08:00:00Z",
            dag_edges=edges,
        )
        _, dag_rep = self.svc.guard_zone_telemetry(req, raise_on_cycle=False)
        self.assertFalse(dag_rep.acyclic)
        self.assertEqual(dag_rep.error_code, "E_DAG_CYCLE")
        self.assertEqual(dag_rep.cycle_path, ("emc_pct", "emc_pct"))

    def test_iterative_cycle_detection_deep_chain(self) -> None:
        # > 1800 edges deep chain would blow default Python recursion limit (1000) if recursive.
        deep_edges = tuple(
            DerivedFeatureEdge(f"node_{i}", f"node_{i + 1}") for i in range(1800)
        )
        req = self.svc.build_zone_guard_request(
            "K1",
            {"zone_id": "Z1", "probes": []},
            "2026-12-06T08:00:00Z",
            dag_edges=deep_edges,
        )
        _, dag_rep = self.svc.guard_zone_telemetry(req, raise_on_cycle=True)
        self.assertTrue(dag_rep.acyclic)
        self.assertEqual(dag_rep.node_count, 1801)
        self.assertEqual(dag_rep.topological_order[0], "node_0")
        self.assertEqual(dag_rep.topological_order[-1], "node_1800")
