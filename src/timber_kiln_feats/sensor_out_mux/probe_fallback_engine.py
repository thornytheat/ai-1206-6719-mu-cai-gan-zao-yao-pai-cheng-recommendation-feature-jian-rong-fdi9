"""Helmholtz thermodynamic OOD verification and three-tier sensor fallback."""

from __future__ import annotations

import math
from typing import Sequence

from timber_kiln_feats.sensor_out_mux.contracts import (
    FallbackResolution,
    OodAssessment,
    SensorCandidate,
)
from timber_kiln_feats.wood_ver_bridge.contracts import SpeciesEnvelope


def calibrated_sigmoid(logit: float) -> float:
    """Overflow-safe sigmoid mapping energy margins to calibrated probabilities."""
    if logit >= 0.0:
        z = math.exp(-min(logit, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(logit, -60.0))
    return z / (1.0 + z)


def compute_ece(confidences: Sequence[float], correctness: Sequence[int], num_bins: int = 5) -> float:
    """Compute Expected Calibration Error (ECE) over probability bins."""
    if not confidences or len(confidences) != len(correctness):
        return 0.0
    n = len(confidences)
    ece = 0.0
    for b in range(num_bins):
        lo = b / num_bins
        hi = (b + 1) / num_bins
        indices = [
            idx for idx, p in enumerate(confidences)
            if (lo <= p <= hi if b == num_bins - 1 else lo <= p < hi)
        ]
        if not indices:
            continue
        avg_conf = sum(confidences[i] for i in indices) / len(indices)
        avg_acc = sum(1.0 if correctness[i] else 0.0 for i in indices) / len(indices)
        ece += (len(indices) / n) * abs(avg_acc - avg_conf)
    return round(ece, 6)


def evaluate_helmholtz_ood(
    candidate: SensorCandidate,
    envelope: SpeciesEnvelope,
    energy_threshold: float = 6.5,
    calibration_temperature: float = 1.45,
) -> OodAssessment:
    """Assess physical validity and Helmholtz thermodynamic energy margin."""
    vals = (candidate.dry_bulb_c, candidate.wet_bulb_c, candidate.core_mc_pct, candidate.shell_mc_pct)
    reasons: list[str] = []

    if not all(math.isfinite(v) for v in vals):
        return OodAssessment(
            ood_rejected=True,
            helmholtz_energy=50.0,
            calibrated_confidence=0.0,
            violation_reasons=("NON_FINITE_SENSOR_VALUE",),
            error_code="E_OOD_THERMODYNAMIC_VIOLATION",
        )

    hard_energy = 0.0
    if candidate.dry_bulb_c < -50.0 or candidate.dry_bulb_c > 140.0:
        reasons.append("DRY_BULB_OUT_OF_PHYSICAL_RANGE")
        hard_energy += 18.0
    if candidate.wet_bulb_c < -50.0 or candidate.wet_bulb_c > 120.0:
        reasons.append("WET_BULB_OUT_OF_PHYSICAL_RANGE")
        hard_energy += 18.0
    if candidate.wet_bulb_c > candidate.dry_bulb_c:
        reasons.append("WET_BULB_EXCEEDS_DRY_BULB")
        hard_energy += 20.0 + (candidate.wet_bulb_c - candidate.dry_bulb_c)
    if candidate.core_mc_pct < 0.0 or candidate.core_mc_pct > 200.0:
        reasons.append("CORE_MC_IMPOSSIBLE_PCT")
        hard_energy += 20.0
    if candidate.shell_mc_pct < 0.0 or candidate.shell_mc_pct > 200.0:
        reasons.append("SHELL_MC_IMPOSSIBLE_PCT")
        hard_energy += 20.0

    # Continuous Helmholtz-inspired free-energy deviation around species drying envelope
    db_lo, db_hi = envelope.safe_dry_bulb_range_c
    db_mid = 0.5 * (db_lo + db_hi)
    db_half = max(1.0, 0.5 * (db_hi - db_lo))
    db_z = (candidate.dry_bulb_c - db_mid) / db_half

    depression = candidate.dry_bulb_c - candidate.wet_bulb_c
    dep_lo, dep_hi = envelope.safe_depression_range_c
    dep_mid = 0.5 * (dep_lo + dep_hi)
    dep_half = max(1.0, 0.5 * (dep_hi - dep_lo))
    dep_z = (depression - dep_mid) / dep_half

    mc_span = max(5.0, envelope.fiber_saturation_pct)
    mc_z = (candidate.core_mc_pct - envelope.baseline_core_mc_pct) / mc_span
    shell_core_gap = abs(candidate.core_mc_pct - candidate.shell_mc_pct) / mc_span

    # Thermodynamic free-energy proxy: quadratic kinetic potential + moisture chemical potential
    soft_energy = 0.9 * (db_z ** 2) + 1.1 * (dep_z ** 2) + 0.8 * (mc_z ** 2) + 0.6 * (shell_core_gap ** 2)
    total_energy = round(hard_energy + soft_energy, 6)

    temp = max(0.1, float(calibration_temperature))
    # Temperature-scaled margin relative to OOD threshold
    margin = (energy_threshold - total_energy) / temp
    confidence = round(calibrated_sigmoid(margin), 6)

    rejected = bool(reasons) or total_energy > energy_threshold
    if total_energy > energy_threshold and not reasons:
        reasons.append("HELMHOLTZ_ENERGY_THRESHOLD_EXCEEDED")

    return OodAssessment(
        ood_rejected=rejected,
        helmholtz_energy=total_energy,
        calibrated_confidence=confidence,
        violation_reasons=tuple(reasons),
        error_code="E_OOD_THERMODYNAMIC_VIOLATION" if rejected else None,
    )


def resolve_zone_with_fallback(
    zone_id: str,
    envelope: SpeciesEnvelope,
    schedule_ts_utc: float,
    zone_probes: Sequence[SensorCandidate],
    chamber_peer_probes: Sequence[SensorCandidate],
    config_hash: str,
    max_live_age_sec: float = 300.0,
    max_peer_age_sec: float = 900.0,
    energy_threshold: float = 6.5,
    calibration_temperature: float = 1.45,
) -> FallbackResolution:
    """Resolve sensor state across live -> chamber_peer -> species_baseline tiers."""
    ood_rejected_ids: list[str] = []

    # Tier 1: live probe inside target zone within fresh age window
    valid_live: list[tuple[float, SensorCandidate, OodAssessment]] = []
    for cand in zone_probes:
        age = schedule_ts_utc - cand.ts_utc_sec
        if age < 0.0 or age > max_live_age_sec:
            continue
        assess = evaluate_helmholtz_ood(
            cand, envelope, energy_threshold=energy_threshold, calibration_temperature=calibration_temperature
        )
        if assess.ood_rejected:
            ood_rejected_ids.append(cand.probe_id)
            continue
        valid_live.append((age, cand, assess))

    if valid_live:
        valid_live.sort(key=lambda item: (item[0], item[1].probe_id))
        _, best, assess = valid_live[0]
        return FallbackResolution(
            zone_id=zone_id,
            species=envelope.species_code,
            tier_used="live_probe",
            selected_probe_id=best.probe_id,
            dry_bulb_c=round(best.dry_bulb_c, 6),
            wet_bulb_c=round(best.wet_bulb_c, 6),
            core_mc_pct=round(best.core_mc_pct, 6),
            shell_mc_pct=round(best.shell_mc_pct, 6),
            calibrated_confidence=assess.calibrated_confidence,
            helmholtz_energy=assess.helmholtz_energy,
            ood_rejected_probes=tuple(sorted(set(ood_rejected_ids))),
            status_code="OK_LIVE_PROBE",
            config_hash=config_hash,
        )

    # Tier 2: chamber peer probes from sibling zones within same kiln chamber
    valid_peers: list[tuple[float, SensorCandidate, OodAssessment]] = []
    for peer in chamber_peer_probes:
        if peer.zone_id == zone_id:
            continue
        age = schedule_ts_utc - peer.ts_utc_sec
        if age < 0.0 or age > max_peer_age_sec:
            continue
        assess = evaluate_helmholtz_ood(
            peer, envelope, energy_threshold=energy_threshold, calibration_temperature=calibration_temperature
        )
        if assess.ood_rejected:
            ood_rejected_ids.append(peer.probe_id)
            continue
        valid_peers.append((age, peer, assess))

    if valid_peers:
        weights = [1.0 / (1.0 + age / 60.0) for age, _, _ in valid_peers]
        w_sum = sum(weights)
        db = sum(w * p.dry_bulb_c for w, (_, p, _) in zip(weights, valid_peers)) / w_sum
        wb = sum(w * p.wet_bulb_c for w, (_, p, _) in zip(weights, valid_peers)) / w_sum
        core = sum(w * p.core_mc_pct for w, (_, p, _) in zip(weights, valid_peers)) / w_sum
        shell = sum(w * p.shell_mc_pct for w, (_, p, _) in zip(weights, valid_peers)) / w_sum
        avg_conf = sum(w * a.calibrated_confidence for w, (_, _, a) in zip(weights, valid_peers)) / w_sum
        avg_energy = sum(w * a.helmholtz_energy for w, (_, _, a) in zip(weights, valid_peers)) / w_sum
        peer_ids = "+".join(sorted({p.probe_id for _, p, _ in valid_peers}))
        return FallbackResolution(
            zone_id=zone_id,
            species=envelope.species_code,
            tier_used="chamber_peer_probe",
            selected_probe_id=f"PEER[{peer_ids}]",
            dry_bulb_c=round(db, 6),
            wet_bulb_c=round(wb, 6),
            core_mc_pct=round(core, 6),
            shell_mc_pct=round(shell, 6),
            calibrated_confidence=round(avg_conf * 0.9, 6),
            helmholtz_energy=round(avg_energy, 6),
            ood_rejected_probes=tuple(sorted(set(ood_rejected_ids))),
            status_code="DEGRADED_PEER_PROBE_FALLBACK",
            config_hash=config_hash,
        )

    # Tier 3: species baseline from kiln species catalog
    return FallbackResolution(
        zone_id=zone_id,
        species=envelope.species_code,
        tier_used="timber_species_baseline",
        selected_probe_id=f"BASELINE[{envelope.species_code}]",
        dry_bulb_c=round(envelope.baseline_dry_bulb_c, 6),
        wet_bulb_c=round(envelope.baseline_wet_bulb_c, 6),
        core_mc_pct=round(envelope.baseline_core_mc_pct, 6),
        shell_mc_pct=round(envelope.baseline_shell_mc_pct, 6),
        calibrated_confidence=0.65,
        helmholtz_energy=0.0,
        ood_rejected_probes=tuple(sorted(set(ood_rejected_ids))),
        status_code="TIMBER_SPECIES_BASELINE_FALLBACK",
        config_hash=config_hash,
    )
