"""Point-in-time cutoff enforcement and iterative Tarjan/DFS cycle detection."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable

from timber_kiln_feats.core import InvalidKilnInputError
from timber_kiln_feats.lumber_cut_guard.contracts import (
    CrackLabelSample,
    CycleDetectionError,
    DagValidationReport,
    DerivedFeatureEdge,
    GuardRequest,
    LeakageCutReport,
    ProbeReadingInput,
)

DEFAULT_MOISTURE_DAG: tuple[DerivedFeatureEdge, ...] = (
    DerivedFeatureEdge("dry_bulb_c", "wet_bulb_depression_c"),
    DerivedFeatureEdge("wet_bulb_c", "wet_bulb_depression_c"),
    DerivedFeatureEdge("wet_bulb_depression_c", "emc_pct"),
    DerivedFeatureEdge("dry_bulb_c", "emc_pct"),
    DerivedFeatureEdge("core_mc_pct", "moisture_gradient_pct_per_mm"),
    DerivedFeatureEdge("shell_mc_pct", "moisture_gradient_pct_per_mm"),
    DerivedFeatureEdge("core_mc_pct", "fiber_saturation_ratio"),
    DerivedFeatureEdge("moisture_gradient_pct_per_mm", "stress_index"),
    DerivedFeatureEdge("emc_pct", "stress_index"),
    DerivedFeatureEdge("fiber_saturation_ratio", "stress_index"),
    DerivedFeatureEdge("core_mc_pct", "target_mc_delta"),
    DerivedFeatureEdge("stress_index", "crack_propensity"),
)


def parse_utc_timestamp(ts_iso: str) -> float:
    """Parse ISO-8601 timestamp with Z or explicit offset into UTC epoch seconds."""
    text = str(ts_iso or "").strip()
    if not text:
        raise InvalidKilnInputError("Empty timestamp string", error_code="E_INVALID_TIMESTAMP")
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise InvalidKilnInputError(
            f"Malformed ISO-8601 timestamp: '{ts_iso}'",
            error_code="E_INVALID_TIMESTAMP",
        ) from exc
    if dt.tzinfo is None:
        raise InvalidKilnInputError(
            f"Timestamp '{ts_iso}' must include explicit UTC offset or 'Z'",
            error_code="E_NAIVE_TIMESTAMP",
        )
    return dt.astimezone(timezone.utc).timestamp()


def filter_point_in_time(request: GuardRequest) -> LeakageCutReport:
    """Enforce strict point-in-time intervals eliminating future probes and crack labels."""
    if request.lookback_sec <= 0:
        raise InvalidKilnInputError(
            f"lookback_sec must be positive, got {request.lookback_sec}",
            error_code="E_INVALID_LOOKBACK_WINDOW",
        )
    schedule_ts = parse_utc_timestamp(request.schedule_ts_iso)
    window_start = schedule_ts - float(request.lookback_sec)

    allowed_probes: list[ProbeReadingInput] = []
    blocked_probes: list[ProbeReadingInput] = []
    stale_probes: list[ProbeReadingInput] = []
    for probe in sorted(request.probes, key=lambda p: (p.ts_utc_sec, p.probe_id)):
        if probe.ts_utc_sec > schedule_ts:
            blocked_probes.append(probe)
        elif probe.ts_utc_sec < window_start:
            stale_probes.append(probe)
        else:
            allowed_probes.append(probe)

    allowed_labels: list[CrackLabelSample] = []
    blocked_labels: list[CrackLabelSample] = []
    for label in sorted(request.crack_labels, key=lambda lbl: (lbl.ts_utc_sec, lbl.label_id)):
        # Strict half-open [window_start, schedule_ts) prevents post-drying labels at or after schedule_ts.
        if label.ts_utc_sec >= schedule_ts:
            blocked_labels.append(label)
        elif label.ts_utc_sec >= window_start:
            allowed_labels.append(label)

    hist_crack_rate: float | None = None
    if allowed_labels:
        total = sum((Decimal(str(lbl.crack_rate)) for lbl in allowed_labels), start=Decimal("0"))
        avg = (total / Decimal(len(allowed_labels))).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        hist_crack_rate = float(avg)

    leakage_count = len(blocked_probes) + len(blocked_labels)
    reasons: list[str] = []
    if leakage_count > 0:
        reasons.append("E_FUTURE_LEAKAGE_BLOCKED")
    if not allowed_probes:
        reasons.append("NO_POINT_IN_TIME_PROBES")

    return LeakageCutReport(
        kiln_id=request.kiln_id,
        zone_id=request.zone_id,
        schedule_ts_utc=schedule_ts,
        window_start_utc=window_start,
        allowed_probes=tuple(allowed_probes),
        blocked_probes=tuple(blocked_probes),
        stale_before_window_probes=tuple(stale_probes),
        allowed_crack_labels=tuple(allowed_labels),
        blocked_crack_labels=tuple(blocked_labels),
        historical_crack_rate=hist_crack_rate,
        leakage_blocked_count=leakage_count,
        reason_codes=tuple(reasons),
    )


def validate_derived_feature_dag(
    edges: Iterable[DerivedFeatureEdge] | None = None,
    raise_on_cycle: bool = True,
) -> DagValidationReport:
    """Iterative 3-color DFS cycle detector and topological sorter (safe on deep chains)."""
    edge_list = list(edges) if edges is not None else list(DEFAULT_MOISTURE_DAG)
    if not edge_list:
        edge_list = list(DEFAULT_MOISTURE_DAG)

    adj: dict[str, list[str]] = {}
    nodes_set: set[str] = set()
    for edge in edge_list:
        u = edge.upstream_feature.strip()
        v = edge.downstream_feature.strip()
        if not u or not v:
            raise InvalidKilnInputError("DAG edge endpoint cannot be empty", error_code="E_EMPTY_DAG_NODE")
        nodes_set.add(u)
        nodes_set.add(v)
        adj.setdefault(u, []).append(v)
        adj.setdefault(v, [])
    for node in adj:
        adj[node] = sorted(adj[node])

    sorted_nodes = sorted(nodes_set)
    # 0 = unvisited, 1 = on active stack, 2 = completed
    state: dict[str, int] = {node: 0 for node in sorted_nodes}
    postorder: list[str] = []

    for start in sorted_nodes:
        if state[start] != 0:
            continue
        state[start] = 1
        stack: list[tuple[str, int]] = [(start, 0)]
        path_index: dict[str, int] = {start: 0}

        while stack:
            cur, idx = stack[-1]
            neighbors = adj[cur]
            if idx < len(neighbors):
                nxt = neighbors[idx]
                stack[-1] = (cur, idx + 1)
                nxt_state = state[nxt]
                if nxt_state == 1:
                    pos = path_index[nxt]
                    cycle = [item[0] for item in stack[pos:]] + [nxt]
                    if raise_on_cycle:
                        raise CycleDetectionError(cycle)
                    return DagValidationReport(
                        acyclic=False,
                        node_count=len(sorted_nodes),
                        edge_count=len(edge_list),
                        topological_order=(),
                        cycle_path=tuple(cycle),
                        error_code="E_DAG_CYCLE",
                    )
                if nxt_state == 0:
                    state[nxt] = 1
                    path_index[nxt] = len(stack)
                    stack.append((nxt, 0))
            else:
                stack.pop()
                path_index.pop(cur, None)
                state[cur] = 2
                postorder.append(cur)

    topo = tuple(reversed(postorder))
    return DagValidationReport(
        acyclic=True,
        node_count=len(sorted_nodes),
        edge_count=len(edge_list),
        topological_order=topo,
        cycle_path=(),
        error_code=None,
    )
