"""Data contracts for multi-generation timber species feature schemas."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SpeciesEnvelope:
    species_code: str
    display_name: str
    fiber_saturation_pct: float
    target_core_mc_pct: float
    baseline_dry_bulb_c: float
    baseline_wet_bulb_c: float
    baseline_core_mc_pct: float
    baseline_shell_mc_pct: float
    reference_thickness_mm: float
    stress_modulus_kpa: float
    crack_sensitivity: float
    safe_dry_bulb_range_c: tuple[float, float]
    safe_depression_range_c: tuple[float, float]

    @classmethod
    def from_dict(cls, species_code: str, payload: dict[str, Any]) -> "SpeciesEnvelope":
        db_rng = payload["safe_dry_bulb_range_c"]
        dep_rng = payload["safe_depression_range_c"]
        return cls(
            species_code=species_code,
            display_name=str(payload["display_name"]),
            fiber_saturation_pct=float(payload["fiber_saturation_pct"]),
            target_core_mc_pct=float(payload["target_core_mc_pct"]),
            baseline_dry_bulb_c=float(payload["baseline_dry_bulb_c"]),
            baseline_wet_bulb_c=float(payload["baseline_wet_bulb_c"]),
            baseline_core_mc_pct=float(payload["baseline_core_mc_pct"]),
            baseline_shell_mc_pct=float(payload["baseline_shell_mc_pct"]),
            reference_thickness_mm=float(payload["reference_thickness_mm"]),
            stress_modulus_kpa=float(payload["stress_modulus_kpa"]),
            crack_sensitivity=float(payload["crack_sensitivity"]),
            safe_dry_bulb_range_c=(float(db_rng[0]), float(db_rng[1])),
            safe_depression_range_c=(float(dep_rng[0]), float(dep_rng[1])),
        )


@dataclass(frozen=True)
class TimberSchemaInput:
    species: str
    source_version: int
    target_version: int
    dry_bulb_c: float
    wet_bulb_c: float
    core_mc_pct: float
    shell_mc_pct: float
    board_thickness_mm: float
    config_hash: str
    provided_emc_pct: float | None = None
    provided_stress_index: float | None = None


@dataclass(frozen=True)
class BridgedSpeciesFeatures:
    species: str
    source_version: int
    target_version: int
    config_hash: str
    fields: dict[str, float]
    derived_fields: tuple[str, ...]
    cache_hit: bool
