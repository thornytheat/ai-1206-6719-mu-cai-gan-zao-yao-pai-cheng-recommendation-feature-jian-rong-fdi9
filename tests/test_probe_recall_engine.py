"""Integration tests for published probe-reading withdrawal through the engine.

Covers the full requirement set:
* recall enters through the scheduling feature assembly entrypoint;
* home-zone live reading -> RECOMPUTE, borrowed peer composite -> SUSPEND,
  independent zones and whole-kiln operation are not disturbed unnecessarily;
* withdrawal vs. assembly concurrency: an effective recall can never be
  re-published inside a later feature frame;
* idempotent retries never mutate schedule results twice;
* retrospective replay keeps the original schedule result reproducible.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request

from timber_kiln_feats.cli import TimberKilnEngine
from timber_kiln_feats.core import InvalidKilnInputError
from timber_kiln_feats.server import create_server

SCHEDULE_TS = "2026-12-06T09:00:00Z"


def _probe(probe_id: str, zone: str, minute: int, db: float = 60.0, wb: float = 52.0,
           core: float = 14.0, shell: float = 11.0) -> dict:
    return {
        "probe_id": probe_id,
        "ts": f"2026-12-06T08:{minute:02d}:00Z",
        "dry_bulb_c": db,
        "wet_bulb_c": wb,
        "core_mc_pct": core,
        "shell_mc_pct": shell,
    }


def _payload() -> dict:
    """One kiln, four zones.

    * Z1-HOME: publishes a fresh live probe (borrowed by the peer-fallback zones);
    * Z2-BORROW / Z3-BORROW: only stale own probes -> chamber-peer fallback;
    * Z4-INDEP: its own fresh independent live probe, untouched by Z1's recall.
    """
    return {
        "kilns": [
            {
                "kiln_id": "KILN-R",
                "species": "european_beech",
                "board_thickness_mm": 40.0,
                "schedule_ts": SCHEDULE_TS,
                "lookback_sec": 3600,
                "target_schema_version": 3,
                "zones": [
                    {
                        "zone_id": "Z1-HOME",
                        "schema_version": 2,
                        # Distinctive measurements so removing this probe visibly
                        # changes any result that had synthesized it.
                        "probes": [_probe("P-HOME", "Z1-HOME", 58, db=72.5, wb=48.0, core=22.0, shell=18.5)],
                        "crack_labels": [],
                    },
                    {
                        # Stale own probe -> falls back to the chamber peer pool.
                        "zone_id": "Z2-BORROW",
                        "schema_version": 2,
                        "probes": [_probe("P-STALE-2", "Z2-BORROW", 5)],
                        "crack_labels": [],
                    },
                    {
                        "zone_id": "Z3-BORROW",
                        "schema_version": 2,
                        "probes": [_probe("P-STALE-3", "Z3-BORROW", 6)],
                        "crack_labels": [],
                    },
                    {
                        "zone_id": "Z4-INDEP",
                        "schema_version": 2,
                        "probes": [_probe("P-INDEP", "Z4-INDEP", 57)],
                        "crack_labels": [],
                    },
                ],
            }
        ]
    }


class TestProbeRecallEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "recall.sqlite3"
        self.engine = TimberKilnEngine(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assemble(self) -> dict:
        return self.engine.assemble_features(_payload())

    def test_baseline_assembly_records_provenance_and_observations(self) -> None:
        out = self._assemble()
        self.assertEqual(out["withdrawn_filtered_total"], 0)
        diag = {d["zone_id"]: d for d in out["frames"][0]["zone_diagnostics"]}
        self.assertEqual(diag["Z1-HOME"]["tier_used"], "live_probe")
        self.assertEqual(diag["Z2-BORROW"]["tier_used"], "chamber_peer_probe")
        self.assertEqual(diag["Z3-BORROW"]["tier_used"], "chamber_peer_probe")
        self.assertEqual(diag["Z4-INDEP"]["tier_used"], "live_probe")
        # Peer composites must cite the borrowed home probe in their provenance.
        self.assertIn("P-HOME", diag["Z2-BORROW"]["selected_probe_id"])
        prov = self.engine.store.list_all_provenance()
        self.assertEqual(len(prov), 4)
        peer_sources = next(p for p in prov if p["zone_id"] == "Z2-BORROW")
        self.assertTrue(any(s["probe_id"] == "P-HOME" for s in peer_sources["source_reading_keys"]))
        # The independent zone relies solely on its own probe.
        indep = next(p for p in prov if p["zone_id"] == "Z4-INDEP")
        self.assertEqual([s["probe_id"] for s in indep["source_reading_keys"]], ["P-INDEP"])

    def test_recall_classifies_recompute_and_suspend_without_stopping_kiln(self) -> None:
        self._assemble()
        outcome = self.engine.recall_probe_reading(
            kiln_id="KILN-R",
            zone_id="Z1-HOME",
            probe_id="P-HOME",
            ts_iso="2026-12-06T08:58:00Z",
            reason="calibration drift",
            operator="qa",
            idempotency_key="recall-1",
        )
        self.assertFalse(outcome.idempotent_replay)
        # Home zone recomputes; both peer-borrowing sibling zones suspend.
        self.assertEqual(outcome.recomputed_zone_count, 1)
        self.assertEqual(outcome.suspended_zone_count, 2)
        dispositions = {i.zone_id: i.disposition for i in outcome.impacts}
        self.assertEqual(dispositions["Z1-HOME"], "RECOMPUTE")
        self.assertEqual(dispositions["Z2-BORROW"], "SUSPEND")
        self.assertEqual(dispositions["Z3-BORROW"], "SUSPEND")
        # Provenance rows reflect the new lifecycle states.
        states = {p["zone_id"]: p["disposition"] for p in self.engine.store.list_all_provenance()}
        self.assertEqual(states["Z1-HOME"], "RECOMPUTED")
        self.assertEqual(states["Z2-BORROW"], "SUSPENDED")

    def test_recall_of_unpublished_reading_is_rejected(self) -> None:
        self._assemble()
        with self.assertRaises(InvalidKilnInputError) as ctx:
            self.engine.recall_probe_reading(
                kiln_id="KILN-R",
                zone_id="Z1-HOME",
                probe_id="P-GHOST",
                ts_iso="2026-12-06T08:58:00Z",
                reason="n/a",
                operator="qa",
                idempotency_key="recall-ghost",
            )
        self.assertEqual(ctx.exception.error_code, "E_RECALL_UNKNOWN_READING")

    def test_fingerprint_conflict_blocks_recall(self) -> None:
        self._assemble()
        with self.assertRaises(InvalidKilnInputError) as ctx:
            self.engine.recall_probe_reading(
                kiln_id="KILN-R",
                zone_id="Z1-HOME",
                probe_id="P-HOME",
                ts_iso="2026-12-06T08:58:00Z",
                reason="n/a",
                operator="qa",
                idempotency_key="recall-conflict",
                expected_fingerprint="deadbeef",
            )
        self.assertEqual(ctx.exception.error_code, "E_RECALL_FINGERPRINT_CONFLICT")

    def test_idempotent_retry_does_not_mutate_results_twice(self) -> None:
        self._assemble()
        first = self.engine.recall_probe_reading(
            kiln_id="KILN-R", zone_id="Z1-HOME", probe_id="P-HOME",
            ts_iso="2026-12-06T08:58:00Z", reason="r", operator="qa", idempotency_key="idem-1",
        )
        impact_rows_after_first = len(self.engine.store.list_impacts_for_recall(first.recall_id))
        # A second, unrelated recall on an independent live reading changes one
        # zone that the first recall never touched.
        second_recall = self.engine.recall_probe_reading(
            kiln_id="KILN-R", zone_id="Z4-INDEP", probe_id="P-INDEP",
            ts_iso="2026-12-06T08:57:00Z", reason="r2", operator="qa", idempotency_key="idem-2",
        )
        self.assertGreaterEqual(second_recall.recomputed_zone_count, 1)

        # Retry the first recall with the same idempotency key: identical outcome,
        # and no additional impact rows / disposition mutations.
        retry = self.engine.recall_probe_reading(
            kiln_id="KILN-R", zone_id="Z1-HOME", probe_id="P-HOME",
            ts_iso="2026-12-06T08:58:00Z", reason="r", operator="qa", idempotency_key="idem-1",
        )
        self.assertTrue(retry.idempotent_replay)
        self.assertEqual(retry.recall_id, first.recall_id)
        self.assertEqual(
            len(self.engine.store.list_impacts_for_recall(first.recall_id)),
            impact_rows_after_first,
        )
        self.assertEqual(retry.suspended_zone_count, first.suspended_zone_count)

    def test_recall_covers_every_batch_that_consumed_the_reading(self) -> None:
        first = self._assemble()
        second = self._assemble()  # same payload, same physical reading reused
        self.assertNotEqual(first["assembly_batch_id"], second["assembly_batch_id"])
        outcome = self.engine.recall_probe_reading(
            kiln_id="KILN-R", zone_id="Z1-HOME", probe_id="P-HOME",
            ts_iso="2026-12-06T08:58:00Z", reason="r", operator="qa", idempotency_key="multi-batch",
        )
        self.assertEqual(
            set(outcome.observed_assembly_batch_ids),
            {first["assembly_batch_id"], second["assembly_batch_id"]},
        )
        # Both batches' home-zone results are marked RECOMPUTED (one impact each).
        impacted_batches = {i.assembly_batch_id for i in outcome.impacts if i.zone_id == "Z1-HOME"}
        self.assertEqual(
            impacted_batches,
            {first["assembly_batch_id"], second["assembly_batch_id"]},
        )

    def test_effective_recall_never_republished_in_later_assembly(self) -> None:
        first = self._assemble()
        self.engine.recall_probe_reading(
            kiln_id="KILN-R", zone_id="Z1-HOME", probe_id="P-HOME",
            ts_iso="2026-12-06T08:58:00Z", reason="r", operator="qa", idempotency_key="r-filter",
        )
        second = self._assemble()
        self.assertEqual(second["withdrawn_filtered_total"], 1)
        # The home zone must no longer resolve from the withdrawn live probe.
        diag = {d["zone_id"]: d for d in second["frames"][0]["zone_diagnostics"]}
        self.assertNotEqual(diag["Z1-HOME"]["selected_probe_id"], "P-HOME")
        self.assertIn("P-HOME", diag["Z1-HOME"]["withdrawn_probe_ids"])
        # No newly recorded observation / provenance source may contain the reading.
        new_prov = [p for p in self.engine.store.list_all_provenance()
                    if p["assembly_batch_id"] == second["assembly_batch_id"]]
        for p in new_prov:
            self.assertFalse(any(s["probe_id"] == "P-HOME" for s in p["source_reading_keys"]))
        self.assertNotEqual(first["assembly_batch_id"], second["assembly_batch_id"])

    def test_concurrent_assembly_and_recall_are_linearized(self) -> None:
        self._assemble()
        barrier = threading.Event()
        recall_done = threading.Event()
        errors: list[Exception] = []

        def recall_worker() -> None:
            barrier.wait(2.0)
            try:
                self.engine.recall_probe_reading(
                    kiln_id="KILN-R", zone_id="Z1-HOME", probe_id="P-HOME",
                    ts_iso="2026-12-06T08:58:00Z", reason="race", operator="qa",
                    idempotency_key="race-recall",
                )
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)
            finally:
                recall_done.set()

        workers = [threading.Thread(target=recall_worker) for _ in range(1)]
        barrier.set()
        for w in workers:
            w.start()

        # Hammer assemblies concurrently with the recall.
        assemblies: list[dict] = []
        asm_threads = []

        def asm_worker() -> None:
            try:
                assemblies.append(self._assemble())
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        for _ in range(6):
            t = threading.Thread(target=asm_worker)
            asm_threads.append(t)
            t.start()
        for w in workers:
            w.join()
        for t in asm_threads:
            t.join()
        recall_done.wait(1.0)
        self.assertEqual(errors, [])

        # Every assembly that observed the withdrawn reading must have filtered it;
        # none may publish a provenance source containing P-HOME after the recall.
        post_batches = {a["assembly_batch_id"] for a in assemblies}
        for batch_id in post_batches:
            for p in self.engine.store.list_provenance_for_batches([batch_id]):
                self.assertFalse(
                    any(s["probe_id"] == "P-HOME" for s in p["source_reading_keys"]),
                    f"withdrawn reading leaked into batch {batch_id}",
                )

    def test_replay_reproduces_original_then_shows_corrected_frame(self) -> None:
        original = self._assemble()
        batch_id = original["assembly_batch_id"]
        original_pooled = original["frames"][0]["pooled_mean"]

        # Before any withdrawal, replay must reproduce the original frame bit-for-bit.
        clean_replay = self.engine.replay_assembly_batch(batch_id)
        self.assertEqual(
            clean_replay["replayed"]["frames"][0]["pooled_mean"],
            original_pooled,
        )
        # The original immutable archive rows remain untouched and queryable.
        stored = self.engine.store.query_archive_records(limit=100)
        self.assertTrue(any(r["id"] in original["archive_record_ids"] for r in stored))

        self.engine.recall_probe_reading(
            kiln_id="KILN-R", zone_id="Z1-HOME", probe_id="P-HOME",
            ts_iso="2026-12-06T08:58:00Z", reason="r", operator="qa", idempotency_key="r-replay",
        )
        after = self.engine.replay_assembly_batch(batch_id)
        corrected = after["replayed"]["frames"][0]
        self.assertEqual(after["replayed"]["withdrawn_filtered_total"], 1)
        self.assertNotEqual(corrected["pooled_mean"], original_pooled)
        # Original archive snapshot is still intact for retrospective review.
        self.assertEqual(
            [r["id"] for r in after["original_archive"]],
            sorted(original["archive_record_ids"]),
        )

    def test_resolve_suspended_recomputes_without_withdrawn_reading(self) -> None:
        self._assemble()
        self.engine.recall_probe_reading(
            kiln_id="KILN-R", zone_id="Z1-HOME", probe_id="P-HOME",
            ts_iso="2026-12-06T08:58:00Z", reason="r", operator="qa", idempotency_key="r-resolve",
        )
        self.assertEqual(len(self.engine.recall.list_suspended_results()), 2)
        resolution = self.engine.resolve_suspended_results()
        self.assertEqual(resolution.resolved_zone_count, 2)
        self.assertEqual(resolution.remaining_suspended_zone_count, 0)
        # All previously suspended provenance rows now carry RECOMPUTED state.
        self.assertEqual(self.engine.recall.list_suspended_results(), [])
        zones = {o["zone_id"]: o for o in resolution.zone_outcomes}
        self.assertIn("Z2-BORROW", zones)
        # The replayed zone must no longer synthesize the withdrawn P-HOME probe.
        replay_batch_id = resolution.zone_outcomes[0]["replay_batch_id"]
        replay = self.engine.replay_assembly_batch(replay_batch_id)
        diag = {d["zone_id"]: d for d in replay["replayed"]["frames"][0]["zone_diagnostics"]}
        self.assertNotIn("P-HOME", diag["Z2-BORROW"]["selected_probe_id"])


class TestProbeRecallHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "http.sqlite3"
        self.srv = create_server(host="127.0.0.1", port=0, db_path=str(self.db_path))
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_recall_and_replay_http_roundtrip(self) -> None:
        self._post("/api/timber/features", _payload())
        recall = self._post(
            "/api/timber/probe-recall",
            {
                "kiln_id": "KILN-R", "zone_id": "Z1-HOME", "probe_id": "P-HOME",
                "ts": "2026-12-06T08:58:00Z", "idempotency_key": "http-1",
                "reason": "http recall",
            },
        )
        self.assertTrue(recall["ok"])
        self.assertEqual(recall["recall"]["recomputed_zone_count"], 1)
        # Idempotent retry over HTTP returns the same recall id.
        retry = self._post(
            "/api/timber/probe-recall",
            {
                "kiln_id": "KILN-R", "zone_id": "Z1-HOME", "probe_id": "P-HOME",
                "ts": "2026-12-06T08:58:00Z", "idempotency_key": "http-1",
            },
        )
        self.assertTrue(retry["recall"]["idempotent_replay"])
        replay = self._post("/api/timber/assembly/replay", {"batch_id": 1})
        self.assertTrue(replay["ok"])
        resolve = self._post("/api/timber/suspended/resolve", {})
        self.assertEqual(resolve["resolution"]["resolved_zone_count"], 2)


if __name__ == "__main__":
    unittest.main()
