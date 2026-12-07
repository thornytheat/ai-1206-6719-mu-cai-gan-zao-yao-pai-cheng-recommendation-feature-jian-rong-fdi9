"""Data contracts for probe dropout fallback tiers and Helmholtz OOD scoring."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SensorCandidate:
    probe_id: str
    zone_id: str
    ts_utc_sec: float
    dry_bulb_c: float
    wet_bulb_c: float
    core_mc_pct: float
    shell_mc_pct: float


@dataclass(frozen=True)
class OodAssessment:
    ood_rejected: bool
    helmholtz_energy: float
    calibrated_confidence: float
    violation_reasons: tuple[str, ...]
    error_code: str | None


@dataclass(frozen=True)
class FallbackResolution:
    zone_id: str
    species: str
    tier_used: str  # "live_probe" | "chamber_peer_probe" | "timber_species_baseline"
    selected_probe_id: str
    dry_bulb_c: float
    wet_bulb_c: float
    core_mc_pct: float
    shell_mc_pct: float
    calibrated_confidence: float
    helmholtz_energy: float
    ood_rejected_probes: tuple[str, ...]
    status_code: str
    config_hash: str
