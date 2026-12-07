"""Unit tests for probe_recall impact classification, fingerprints, and RW lock."""

from __future__ import annotations

import threading
import time
import unittest

from timber_kiln_feats.probe_recall import (
    DISPOSITION_RECOMPUTE,
    DISPOSITION_SUSPEND,
    ReadWriteLock,
)
from timber_kiln_feats.probe_recall.recall_ledger import (
    analyze_recall_impacts,
    compute_reading_fingerprint,
    decide_provenance_impact,
    reading_key_dict,
)


def _key(probe: str = "P1", zone: str = "Z1", kiln: str = "K1", ts: float = 1000.0) -> dict:
    return reading_key_dict(kiln, zone, probe, ts)


def _prov(
    pid: int,
    zone: str,
    tier: str,
    sources: list[dict],
    batch: int = 1,
    archive: int = 10,
    disposition: str = "PUBLISHED",
) -> dict:
    return {
        "id": pid,
        "assembly_batch_id": batch,
        "archive_record_id": archive,
        "kiln_id": "K1",
        "zone_id": zone,
        "tier_used": tier,
        "selected_probe_id": "SEL",
        "source_reading_keys": sources,
        "disposition": disposition,
    }


class TestRecallLedger(unittest.TestCase):
    def test_fingerprint_is_canonical_and_measurement_sensitive(self) -> None:
        key = _key()
        m1 = {"dry_bulb_c": 60.0}
        m2 = {"dry_bulb_c": 61.0}
        fp1 = compute_reading_fingerprint(key, m1)
        fp1_again = compute_reading_fingerprint(dict(key), dict(m1))
        fp2 = compute_reading_fingerprint(key, m2)
        self.assertEqual(fp1, fp1_again)
        self.assertNotEqual(fp1, fp2)
        self.assertEqual(len(fp1), 64)  # sha-256 hex

    def test_home_live_reading_triggers_recompute(self) -> None:
        row = _prov(1, "Z1", "live_probe", [_key(probe="P1", zone="Z1")])
        decision = decide_provenance_impact(row, _key(probe="P1", zone="Z1"))
        self.assertIsNotNone(decision)
        self.assertEqual(decision["disposition"], DISPOSITION_RECOMPUTE)
        self.assertEqual(decision["reason_code"], "E_RECALL_HOME_ZONE_LIVE_READING")

    def test_borrowed_peer_reading_suspends_sibling_zone(self) -> None:
        # Z2 synthesized a peer reading that borrowed Z1's probe.
        row = _prov(2, "Z2", "chamber_peer_probe", [_key(probe="P1", zone="Z1")])
        decision = decide_provenance_impact(row, _key(probe="P1", zone="Z1"))
        self.assertIsNotNone(decision)
        self.assertEqual(decision["disposition"], DISPOSITION_SUSPEND)
        self.assertEqual(decision["reason_code"], "E_RECALL_PEER_COMPOSITE_CONTAMINATED")

    def test_independent_zone_without_reading_is_not_impacted(self) -> None:
        row = _prov(3, "Z9", "live_probe", [_key(probe="P9", zone="Z9")])
        self.assertIsNone(decide_provenance_impact(row, _key(probe="P1", zone="Z1")))

    def test_baseline_result_has_no_physical_impact(self) -> None:
        row = _prov(4, "Z3", "timber_species_baseline", [])
        self.assertIsNone(decide_provenance_impact(row, _key()))

    def test_already_impacted_result_is_not_mutated_again(self) -> None:
        row = _prov(5, "Z2", "chamber_peer_probe", [_key()], disposition="SUSPENDED")
        decision = decide_provenance_impact(row, _key())
        self.assertTrue(decision["already_impacted"])
        self.assertEqual(decision["disposition"], "SUSPENDED")
        self.assertEqual(decision["reason_code"], "E_RECALL_RESULT_ALREADY_IMPACTED")

    def test_analyze_classifies_mixed_kiln_in_one_pass(self) -> None:
        rows = [
            _prov(1, "Z1", "live_probe", [_key(probe="P1", zone="Z1")]),
            _prov(2, "Z2", "chamber_peer_probe", [_key(probe="P1", zone="Z1"), _key(probe="P2", zone="Z3")]),
            _prov(3, "Z9", "live_probe", [_key(probe="P9", zone="Z9")]),
        ]
        decisions = analyze_recall_impacts(rows, _key(probe="P1", zone="Z1"))
        self.assertEqual(len(decisions), 2)
        by_zone = {d["zone_id"]: d["disposition"] for d in decisions}
        self.assertEqual(by_zone["Z1"], DISPOSITION_RECOMPUTE)
        self.assertEqual(by_zone["Z2"], DISPOSITION_SUSPEND)
        self.assertNotIn("Z9", by_zone)


class TestReadWriteLock(unittest.TestCase):
    def test_readers_share_but_writer_is_exclusive(self) -> None:
        rw = ReadWriteLock()
        active = {"readers": 0, "max_readers": 0, "writer_active": False, "violation": False}
        gate = threading.Event()

        def reader() -> None:
            with rw.read_locked():
                active["readers"] += 1
                active["max_readers"] = max(active["max_readers"], active["readers"])
                gate.wait(1.0)
                active["readers"] -= 1

        threads = [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        time.sleep(0.1)
        self.assertGreaterEqual(active["max_readers"], 2)  # readers ran concurrently

        def writer() -> None:
            with rw.write_locked():
                if active["readers"] != 0:
                    active["violation"] = True
                active["writer_active"] = True
                time.sleep(0.05)
                active["writer_active"] = False

        w = threading.Thread(target=writer)
        w.start()
        time.sleep(0.05)
        gate.set()
        w.join()
        for t in threads:
            t.join()
        self.assertFalse(active["violation"])
        self.assertTrue(active["writer_active"] is False)

    def test_pending_writer_blocks_new_readers(self) -> None:
        rw = ReadWriteLock()
        order: list[str] = []
        first_reader_release = threading.Event()
        writer_acquired = threading.Event()

        def first_reader() -> None:
            rw.acquire_read()
            order.append("reader1-in")
            first_reader_release.wait(1.0)
            rw.release_read()

        def writer() -> None:
            # Wait until reader1 holds the lock, then queue as pending writer.
            time.sleep(0.05)
            rw.acquire_write()
            order.append("writer-in")
            writer_acquired.set()
            rw.release_write()

        def second_reader() -> None:
            time.sleep(0.1)  # ensure writer is already waiting
            rw.acquire_read()
            order.append("reader2-in")
            rw.release_read()

        t1 = threading.Thread(target=first_reader)
        tw = threading.Thread(target=writer)
        t2 = threading.Thread(target=second_reader)
        t1.start()
        tw.start()
        t2.start()
        time.sleep(0.2)
        first_reader_release.set()
        tw.join()
        t2.join()
        t1.join()
        # Writer must overtake the newly arriving reader (writer preference).
        self.assertLess(order.index("writer-in"), order.index("reader2-in"))

    def test_write_lock_reentrant_for_owner(self) -> None:
        rw = ReadWriteLock()
        with rw.write_locked():
            rw.acquire_write()  # re-enter
            try:
                rw.acquire_read()  # owner may also read
                rw.release_read()
            finally:
                rw.release_write()


if __name__ == "__main__":
    unittest.main()
