"""Contracts for point-in-time kiln telemetry filtering and DAG validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from timber_kiln_feats.core import KilnDomainError


class CycleDetectionError(KilnDomainError):
    """Raised when derived moisture-gradient feature dependencies contain a cycle."""

    def __init__(self, cycle_path: list[str]) -> None:
        rendered = " -> ".join(cycle_path)
        super().__init__(
            error_code="E_DAG_CYCLE",
            message=f"Derived moisture-gradient feature DAG contains cycle: {rendered}",
            http_status=400,
            detail={"cycle_path": cycle_path},
        )
        self.cycle_path = cycle_path


@dataclass(frozen=True)
class ProbeReadingInput:
    probe_id: str
    zone_id: str
    kiln_id: str
    ts_iso: str
    ts_utc_sec: float
    dry_bulb_c: float
    wet_bulb_c: float
    core_mc_pct: float
    shell_mc_pct: float
    raw_payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CrackLabelSample:
    label_id: str
    zone_id: str
    ts_iso: str
    ts_utc_sec: float
    crack_rate: float


@dataclass(frozen=True)
class DerivedFeatureEdge:
    upstream_feature: str
    downstream_feature: str


@dataclass(frozen=True)
class GuardRequest:
    kiln_id: str
    zone_id: str
    schedule_ts_iso: str
    lookback_sec: float
    probes: tuple[ProbeReadingInput, ...]
    crack_labels: tuple[CrackLabelSample, ...] = ()
    dag_edges: tuple[DerivedFeatureEdge, ...] = ()


@dataclass(frozen=True)
class LeakageCutReport:
    kiln_id: str
    zone_id: str
    schedule_ts_utc: float
    window_start_utc: float
    allowed_probes: tuple[ProbeReadingInput, ...]
    blocked_probes: tuple[ProbeReadingInput, ...]
    stale_before_window_probes: tuple[ProbeReadingInput, ...]
    allowed_crack_labels: tuple[CrackLabelSample, ...]
    blocked_crack_labels: tuple[CrackLabelSample, ...]
    historical_crack_rate: float | None
    leakage_blocked_count: int
    reason_codes: tuple[str, ...]


@dataclass(frozen=True)
class DagValidationReport:
    acyclic: bool
    node_count: int
    edge_count: int
    topological_order: tuple[str, ...]
    cycle_path: tuple[str, ...]
    error_code: str | None
