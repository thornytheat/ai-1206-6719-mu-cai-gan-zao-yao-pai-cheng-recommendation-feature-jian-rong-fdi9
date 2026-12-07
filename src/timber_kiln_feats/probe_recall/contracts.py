"""Data contracts for published probe-reading withdrawal (recall) handling.

A *recall* withdraws one published probe reading.  Because chamber-peer
fallback synthesizes a zone reading from several probes borrowed across zones
of the same kiln, one withdrawn reading can contaminate both its home zone
(``live_probe`` tier) and sibling zones (``chamber_peer_probe`` tier).  The
contracts below describe the recall ledger entries, the per-zone result
provenance used to decide which schedule results must be suspended or
recomputed, and the immutable impact record produced for each affected result.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---- Dispositions applied to already-published schedule results ------------
DISPOSITION_SUSPEND = "SUSPEND"
DISPOSITION_RECOMPUTE = "RECOMPUTE"
DISPOSITION_NONE = "NO_IMPACT"

# ---- Human/automation readable reason codes --------------------------------
# The withdrawn reading was selected directly by its home zone (live tier).
REASON_HOME_ZONE_LIVE_READING = "E_RECALL_HOME_ZONE_LIVE_READING"
# The withdrawn reading was synthesized into a sibling zone peer fallback.
REASON_PEER_COMPOSITE_CONTAMINATED = "E_RECALL_PEER_COMPOSITE_CONTAMINATED"
# The impacted result was already suspended/recomputed by an earlier recall.
REASON_ALREADY_IMPACTED = "E_RECALL_RESULT_ALREADY_IMPACTED"
# Retry of an idempotent recall request: no schedule result is mutated twice.
REASON_IDEMPOTENT_RETRY = "E_RECALL_IDEMPOTENT_RETRY"
# The recalled reading was never observed by any schedule assembly.
REASON_READING_NEVER_PUBLISHED = "E_RECALL_READING_NEVER_PUBLISHED"


@dataclass(frozen=True)
class ProbeReadingKey:
    """Identity of a single published probe reading (a probe's one sample)."""

    kiln_id: str
    zone_id: str
    probe_id: str
    ts_utc_sec: float

    def canonical_dict(self) -> dict[str, Any]:
        return {
            "kiln_id": self.kiln_id,
            "probe_id": self.probe_id,
            "ts_utc_sec": float(self.ts_utc_sec),
            "zone_id": self.zone_id,
        }


@dataclass(frozen=True)
class ProbeRecallRequest:
    """Withdraw a published reading; ``idempotency_key`` makes retries safe."""

    reading: ProbeReadingKey
    reason: str
    operator: str
    idempotency_key: str
    # Optional expected fingerprint; when provided it must match the observed
    # reading's measurements, otherwise the recall is rejected (conflict guard).
    expected_fingerprint: str | None = None


@dataclass(frozen=True)
class ProbeRecallImpact:
    """One schedule result (a zone of an assembled batch) hit by a recall."""

    impact_id: int
    recall_id: int
    assembly_batch_id: int
    archive_record_id: int
    kiln_id: str
    zone_id: str
    disposition: str  # SUSPEND | RECOMPUTE
    reason_code: str
    impacted_tier: str
    source_reading_keys: tuple[dict[str, Any], ...]
    created_at_utc: str


@dataclass(frozen=True)
class ProbeRecallOutcome:
    """Result of a recall request, including its idempotent retry semantics."""

    recall_id: int
    idempotent_replay: bool
    reading_key: dict[str, Any]
    reading_fingerprint: str
    observed_assembly_batch_ids: tuple[int, ...]
    suspended_zone_count: int
    recomputed_zone_count: int
    already_impacted_count: int
    impacts: tuple[ProbeRecallImpact, ...]
    reason_codes: tuple[str, ...]
    created_at_utc: str


@dataclass(frozen=True)
class ZoneResultProvenance:
    """Which published readings actually fed one zone's published feature.

    ``source_reading_keys`` holds every reading participating in the selected
    fallback resolution: one key for ``live_probe`` and the full peer set for a
    synthesized ``chamber_peer_probe`` result.
    """

    provenance_id: int
    assembly_batch_id: int
    archive_record_id: int
    kiln_id: str
    zone_id: str
    schedule_ts_iso: str
    tier_used: str
    selected_probe_id: str
    source_reading_keys: tuple[dict[str, Any], ...]
    disposition: str = "PUBLISHED"  # PUBLISHED | SUSPENDED | RECOMPUTED


@dataclass(frozen=True)
class RecomputeResolution:
    """Outcome of re-running a suspended schedule result without the recalled reading."""

    assembly_batch_id: int
    archive_record_id: int
    replay_archive_record_id: int | None
    replay_batch_id: int | None
    resolved_zone_count: int
    remaining_suspended_zone_count: int
    zone_outcomes: tuple[dict[str, Any], ...] = field(default_factory=tuple)
