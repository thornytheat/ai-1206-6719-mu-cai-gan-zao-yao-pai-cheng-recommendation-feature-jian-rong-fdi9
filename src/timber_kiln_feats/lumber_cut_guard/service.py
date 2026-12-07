"""Public service facade for point-in-time filtering and moisture DAG checks."""

from __future__ import annotations

from typing import Any, Iterable

from timber_kiln_feats.lumber_cut_guard.contracts import (
    CrackLabelSample,
    DagValidationReport,
    DerivedFeatureEdge,
    GuardRequest,
    LeakageCutReport,
    ProbeReadingInput,
)
from timber_kiln_feats.lumber_cut_guard.temporal_dag_guard import (
    DEFAULT_MOISTURE_DAG,
    filter_point_in_time,
    parse_utc_timestamp,
    validate_derived_feature_dag,
)


class LumberCutGuardService:
    """Coordinates temporal leakage filtering and DAG validation for kiln zones."""

    def build_zone_guard_request(
        self,
        kiln_id: str,
        zone_payload: dict[str, Any],
        schedule_ts_iso: str,
        lookback_sec: float = 3600.0,
        dag_edges: Iterable[DerivedFeatureEdge] | None = None,
    ) -> GuardRequest:
        zone_id = str(zone_payload.get("zone_id", "")).strip() or "UNKNOWN_ZONE"
        probes: list[ProbeReadingInput] = []
        for idx, raw_probe in enumerate(zone_payload.get("probes", [])):
            ts_iso = str(raw_probe.get("ts", ""))
            ts_sec = parse_utc_timestamp(ts_iso)
            probes.append(
                ProbeReadingInput(
                    probe_id=str(raw_probe.get("probe_id", f"{zone_id}-P{idx}")),
                    zone_id=zone_id,
                    kiln_id=kiln_id,
                    ts_iso=ts_iso,
                    ts_utc_sec=ts_sec,
                    dry_bulb_c=float(raw_probe.get("dry_bulb_c", 0.0)),
                    wet_bulb_c=float(raw_probe.get("wet_bulb_c", 0.0)),
                    core_mc_pct=float(raw_probe.get("core_mc_pct", 0.0)),
                    shell_mc_pct=float(raw_probe.get("shell_mc_pct", 0.0)),
                    raw_payload=dict(raw_probe),
                )
            )
        labels: list[CrackLabelSample] = []
        for idx, raw_lbl in enumerate(zone_payload.get("crack_labels", [])):
            ts_iso = str(raw_lbl.get("ts", ""))
            ts_sec = parse_utc_timestamp(ts_iso)
            labels.append(
                CrackLabelSample(
                    label_id=str(raw_lbl.get("label_id", f"{zone_id}-CRK{idx}")),
                    zone_id=zone_id,
                    ts_iso=ts_iso,
                    ts_utc_sec=ts_sec,
                    crack_rate=float(raw_lbl.get("crack_rate", 0.0)),
                )
            )
        return GuardRequest(
            kiln_id=kiln_id,
            zone_id=zone_id,
            schedule_ts_iso=schedule_ts_iso,
            lookback_sec=float(lookback_sec),
            probes=tuple(probes),
            crack_labels=tuple(labels),
            dag_edges=tuple(dag_edges) if dag_edges is not None else DEFAULT_MOISTURE_DAG,
        )

    def guard_zone_telemetry(self, request: GuardRequest, raise_on_cycle: bool = True) -> tuple[LeakageCutReport, DagValidationReport]:
        dag_report = validate_derived_feature_dag(request.dag_edges or DEFAULT_MOISTURE_DAG, raise_on_cycle=raise_on_cycle)
        leak_report = filter_point_in_time(request)
        return leak_report, dag_report

    def parse_ts(self, ts_iso: str) -> float:
        return parse_utc_timestamp(ts_iso)
