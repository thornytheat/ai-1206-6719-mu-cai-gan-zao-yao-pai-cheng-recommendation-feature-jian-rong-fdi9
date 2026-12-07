"""Public service facade for withdrawing published probe readings.

The service owns the process-wide :class:`ReadWriteLock` that serializes
recall (write) against feature assembly (read).  It is deliberately the only
component that takes the lock, so concurrency rules live in one place.
"""

from __future__ import annotations

from typing import Any

from timber_kiln_feats.core import InvalidKilnInputError, WoodWalStore
from timber_kiln_feats.probe_recall.contracts import (
    REASON_ALREADY_IMPACTED,
    REASON_HOME_ZONE_LIVE_READING,
    REASON_IDEMPOTENT_RETRY,
    REASON_PEER_COMPOSITE_CONTAMINATED,
    REASON_READING_NEVER_PUBLISHED,
    ProbeRecallImpact,
    ProbeRecallOutcome,
    ProbeRecallRequest,
)
from timber_kiln_feats.probe_recall.recall_ledger import (
    analyze_recall_impacts,
    compute_reading_fingerprint,
)
from timber_kiln_feats.probe_recall.rw_lock import ReadWriteLock


class ProbeRecallService:
    """Coordinates reading withdrawal, impact classification, and concurrency."""

    def __init__(self, store: WoodWalStore) -> None:
        self._store = store
        self.rw_lock = ReadWriteLock()

    # -- concurrency primitives used by the assembly engine --------------
    def begin_assembly(self) -> None:
        """Acquire the read side; blocks while a recall is pending/active."""
        self.rw_lock.acquire_read()

    def end_assembly(self) -> None:
        self.rw_lock.release_read()

    def withdrawn_keys_snapshot(self) -> set[tuple[str, str, str, float]]:
        """Return currently withdrawn reading keys (call while holding the lock)."""
        return self._store.list_withdrawn_reading_keys()

    # -- core recall entrypoint ------------------------------------------
    def withdraw_reading(self, request: ProbeRecallRequest) -> ProbeRecallOutcome:
        key = request.reading
        key_dict = {
            "kiln_id": key.kiln_id,
            "zone_id": key.zone_id,
            "probe_id": key.probe_id,
            "ts_utc_sec": float(key.ts_utc_sec),
        }
        with self.rw_lock.write_locked():
            # 1. Idempotency: an identical retry returns the original outcome
            #    without touching any schedule result a second time.
            existing = self._store.get_recall_by_idempotency_key(request.idempotency_key)
            if existing is not None:
                return self._build_outcome(
                    recall_id=int(existing["id"]),
                    key_dict=key_dict,
                    fingerprint=str(existing["fingerprint"]),
                    idempotent_replay=True,
                )

            observed = self._store.get_observed_reading(
                key.kiln_id, key.zone_id, key.probe_id, key.ts_utc_sec
            )
            if observed is None:
                raise InvalidKilnInputError(
                    (
                        f"Probe reading {key.probe_id}@{key.ts_utc_sec} "
                        f"({key.kiln_id}/{key.zone_id}) was never published in any schedule feature"
                    ),
                    error_code="E_RECALL_UNKNOWN_READING",
                    detail={"reading": key_dict},
                )
            fingerprint = str(observed["fingerprint"])
            if request.expected_fingerprint is not None and request.expected_fingerprint != fingerprint:
                raise InvalidKilnInputError(
                    "Recall fingerprint conflict: expected_fingerprint does not match the published reading",
                    error_code="E_RECALL_FINGERPRINT_CONFLICT",
                    detail={
                        "expected_fingerprint": request.expected_fingerprint,
                        "actual_fingerprint": fingerprint,
                        "reading": key_dict,
                    },
                )

            # 2. Persist the recall itself; every assembly starting after this
            #    commit filters the reading out via withdrawn_keys_snapshot().
            recall_id = self._store.insert_recall(
                idempotency_key=request.idempotency_key,
                kiln_id=key.kiln_id,
                zone_id=key.zone_id,
                probe_id=key.probe_id,
                ts_utc_sec=key.ts_utc_sec,
                fingerprint=fingerprint,
                reason=request.reason,
                operator=request.operator,
            )

            # 3. Classify every already-published schedule result that used it.
            batch_ids = self._store.list_batches_observing_reading(
                key.kiln_id, key.zone_id, key.probe_id, key.ts_utc_sec
            )
            provenance_rows = self._store.list_provenance_for_batches(batch_ids)
            decisions = analyze_recall_impacts(provenance_rows, key_dict)

            impacts: list[ProbeRecallImpact] = []
            suspended = 0
            recomputed = 0
            already_impacted = 0
            for decision in decisions:
                if decision["already_impacted"]:
                    already_impacted += 1
                    # No duplicate mutation: earlier recall already changed this result.
                    continue
                impact_id = self._store.insert_recall_impact(
                    {
                        "recall_id": recall_id,
                        "assembly_batch_id": decision["assembly_batch_id"],
                        "archive_record_id": decision["archive_record_id"],
                        "kiln_id": decision["kiln_id"],
                        "zone_id": decision["zone_id"],
                        "disposition": decision["disposition"],
                        "reason_code": decision["reason_code"],
                        "impacted_tier": decision["impacted_tier"],
                        "source_reading_keys": decision["source_reading_keys"],
                    }
                )
                # Provenance tracks lifecycle states (SUSPENDED/RECOMPUTED),
                # while the impact row keeps the decision verb (SUSPEND/RECOMPUTE).
                lifecycle = "SUSPENDED" if decision["disposition"] == "SUSPEND" else "RECOMPUTED"
                self._store.update_provenance_disposition(
                    decision["provenance_id"], lifecycle
                )
                impacts.append(
                    ProbeRecallImpact(
                        impact_id=impact_id,
                        recall_id=recall_id,
                        assembly_batch_id=decision["assembly_batch_id"],
                        archive_record_id=decision["archive_record_id"],
                        kiln_id=decision["kiln_id"],
                        zone_id=decision["zone_id"],
                        disposition=decision["disposition"],
                        reason_code=decision["reason_code"],
                        impacted_tier=decision["impacted_tier"],
                        source_reading_keys=tuple(decision["source_reading_keys"]),
                        created_at_utc="",
                    )
                )
                if decision["disposition"] == "SUSPEND":
                    suspended += 1
                elif decision["disposition"] == "RECOMPUTE":
                    recomputed += 1

            return ProbeRecallOutcome(
                recall_id=recall_id,
                idempotent_replay=False,
                reading_key=key_dict,
                reading_fingerprint=fingerprint,
                observed_assembly_batch_ids=tuple(batch_ids),
                suspended_zone_count=suspended,
                recomputed_zone_count=recomputed,
                already_impacted_count=already_impacted,
                impacts=tuple(impacts),
                reason_codes=self._reason_codes(suspended, recomputed, already_impacted, idempotent=False),
                created_at_utc="",
            )

    def _build_outcome(
        self,
        recall_id: int,
        key_dict: dict[str, Any],
        fingerprint: str,
        idempotent_replay: bool,
    ) -> ProbeRecallOutcome:
        impact_rows = self._store.list_impacts_for_recall(recall_id)
        impacts = tuple(
            ProbeRecallImpact(
                impact_id=int(row["id"]),
                recall_id=recall_id,
                assembly_batch_id=int(row["assembly_batch_id"]),
                archive_record_id=int(row["archive_record_id"]),
                kiln_id=str(row["kiln_id"]),
                zone_id=str(row["zone_id"]),
                disposition=str(row["disposition"]),
                reason_code=str(row["reason_code"]),
                impacted_tier=str(row["impacted_tier"]),
                source_reading_keys=tuple(row["source_reading_keys"]),
                created_at_utc=str(row["created_at_utc"]),
            )
            for row in impact_rows
        )
        suspended = sum(1 for i in impacts if i.disposition == "SUSPEND")
        recomputed = sum(1 for i in impacts if i.disposition == "RECOMPUTE")
        return ProbeRecallOutcome(
            recall_id=recall_id,
            idempotent_replay=idempotent_replay,
            reading_key=key_dict,
            reading_fingerprint=fingerprint,
            observed_assembly_batch_ids=tuple(
                self._store.list_batches_observing_reading(
                    key_dict["kiln_id"],
                    key_dict["zone_id"],
                    key_dict["probe_id"],
                    float(key_dict["ts_utc_sec"]),
                )
            ),
            suspended_zone_count=suspended,
            recomputed_zone_count=recomputed,
            already_impacted_count=0,
            impacts=impacts,
            reason_codes=self._reason_codes(suspended, recomputed, 0, idempotent=True),
            created_at_utc="",
        )

    @staticmethod
    def _reason_codes(suspended: int, recomputed: int, already_impacted: int, idempotent: bool) -> tuple[str, ...]:
        codes: list[str] = []
        if idempotent:
            codes.append(REASON_IDEMPOTENT_RETRY)
        if suspended == 0 and recomputed == 0 and not idempotent:
            codes.append(REASON_READING_NEVER_PUBLISHED)
        if recomputed:
            codes.append(REASON_HOME_ZONE_LIVE_READING)
        if suspended:
            codes.append(REASON_PEER_COMPOSITE_CONTAMINATED)
        if already_impacted:
            codes.append(REASON_ALREADY_IMPACTED)
        return tuple(codes)

    # -- queries for audits and replay tooling ---------------------------
    def list_suspended_results(self) -> list[dict[str, Any]]:
        with self.rw_lock.read_locked():
            return self._store.list_suspended_provenance()

    def get_recall_outcome(self, recall_id: int) -> ProbeRecallOutcome | None:
        with self.rw_lock.read_locked():
            row = self._store.get_recall(recall_id)
            if row is None:
                return None
            return self._build_outcome(
                recall_id=recall_id,
                key_dict={
                    "kiln_id": str(row["kiln_id"]),
                    "zone_id": str(row["zone_id"]),
                    "probe_id": str(row["probe_id"]),
                    "ts_utc_sec": float(row["ts_utc_sec"]),
                },
                fingerprint=str(row["fingerprint"]),
                idempotent_replay=False,
            )

    @staticmethod
    def fingerprint_reading(reading_key: dict[str, Any], measurements: dict[str, Any] | None = None) -> str:
        return compute_reading_fingerprint(reading_key, measurements)
