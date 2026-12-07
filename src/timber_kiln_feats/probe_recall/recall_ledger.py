"""Pure recall bookkeeping: reading fingerprints and schedule-impact analysis.

Kept free of threading/SQLite concerns so the SUSPEND-vs-RECOMPUTE decision is
exhaustively unit-testable in isolation.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Sequence

from timber_kiln_feats.probe_recall.contracts import (
    DISPOSITION_RECOMPUTE,
    DISPOSITION_SUSPEND,
    REASON_ALREADY_IMPACTED,
    REASON_HOME_ZONE_LIVE_READING,
    REASON_PEER_COMPOSITE_CONTAMINATED,
)

# Provenance dispositions considered still mutable by a new recall.
PUBLISHED_STATE = "PUBLISHED"


def reading_key_dict(kiln_id: str, zone_id: str, probe_id: str, ts_utc_sec: float) -> dict[str, Any]:
    return {
        "kiln_id": str(kiln_id),
        "zone_id": str(zone_id),
        "probe_id": str(probe_id),
        "ts_utc_sec": float(ts_utc_sec),
    }


def compute_reading_fingerprint(reading_key: dict[str, Any], measurements: dict[str, Any] | None = None) -> str:
    """Canonical SHA-256 fingerprint binding reading identity to its measurements."""
    canonical = {
        "key": {
            "kiln_id": str(reading_key["kiln_id"]),
            "zone_id": str(reading_key["zone_id"]),
            "probe_id": str(reading_key["probe_id"]),
            "ts_utc_sec": float(reading_key["ts_utc_sec"]),
        },
        "measurements": measurements or {},
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def key_matches(source_key: dict[str, Any], recalled: dict[str, Any]) -> bool:
    return (
        str(source_key.get("kiln_id")) == str(recalled["kiln_id"])
        and str(source_key.get("zone_id")) == str(recalled["zone_id"])
        and str(source_key.get("probe_id")) == str(recalled["probe_id"])
        and float(source_key.get("ts_utc_sec", 0.0)) == float(recalled["ts_utc_sec"])
    )


def decide_provenance_impact(provenance_row: dict[str, Any], recalled_key: dict[str, Any]) -> dict[str, Any] | None:
    """Decide how one published zone result is affected by a recalled reading.

    Decision rules:

    * The reading is not part of the result's provenance -> ``None`` (no impact).
    * The result's home zone directly published the reading via ``live_probe``
      -> ``RECOMPUTE``: the kiln still has independent probes / peer / baseline
      tiers available, so a corrected result can be produced without halting
      the whole kiln.
    * The reading was only synthesized into a sibling zone via
      ``chamber_peer_probe`` -> ``SUSPEND``: the composite is contaminated and
      must not be served until replayed without the withdrawn reading.
    * Results already SUSPENDED/RECOMPUTED by an earlier recall are never
      mutated again; they are reported with ``E_RECALL_RESULT_ALREADY_IMPACTED``.
    """
    sources: Sequence[dict[str, Any]] = provenance_row.get("source_reading_keys", [])
    if not any(key_matches(src, recalled_key) for src in sources):
        return None

    already_impacted = provenance_row.get("disposition", PUBLISHED_STATE) != PUBLISHED_STATE
    is_home_live = (
        str(provenance_row.get("zone_id")) == str(recalled_key["zone_id"])
        and str(provenance_row.get("tier_used")) == "live_probe"
    )

    if already_impacted:
        disposition = str(provenance_row["disposition"])
        reason_code = REASON_ALREADY_IMPACTED
    elif is_home_live:
        disposition = DISPOSITION_RECOMPUTE
        reason_code = REASON_HOME_ZONE_LIVE_READING
    else:
        disposition = DISPOSITION_SUSPEND
        reason_code = REASON_PEER_COMPOSITE_CONTAMINATED

    return {
        "assembly_batch_id": int(provenance_row["assembly_batch_id"]),
        "archive_record_id": int(provenance_row["archive_record_id"]),
        "provenance_id": int(provenance_row["id"]),
        "kiln_id": str(provenance_row["kiln_id"]),
        "zone_id": str(provenance_row["zone_id"]),
        "disposition": disposition,
        "reason_code": reason_code,
        "impacted_tier": str(provenance_row.get("tier_used", "")),
        "source_reading_keys": list(sources),
        "already_impacted": already_impacted,
    }


def analyze_recall_impacts(
    provenance_rows: Sequence[dict[str, Any]],
    recalled_key: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return every zone result touched by the recalled reading with its decision."""
    decisions: list[dict[str, Any]] = []
    for row in provenance_rows:
        decision = decide_provenance_impact(row, recalled_key)
        if decision is not None:
            decisions.append(decision)
    return decisions
