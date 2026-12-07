"""Psychrometric EMC, moisture gradient, and species stress bridge logic."""

from __future__ import annotations

import math
from typing import Any

from timber_kiln_feats.core import InvalidKilnInputError
from timber_kiln_feats.wood_ver_bridge.contracts import (
    BridgedSpeciesFeatures,
    SpeciesEnvelope,
    TimberSchemaInput,
)

SUPPORTED_VERSIONS = frozenset({1, 2, 3})


def saturation_vapor_pressure_kpa(temp_c: float) -> float:
    """Magnus-Tetens saturation vapor pressure (kPa) for kiln air temperatures."""
    clamped_t = max(-40.0, min(140.0, temp_c))
    return 0.61078 * math.exp((17.27 * clamped_t) / (clamped_t + 237.3))


def compute_relative_humidity_ratio(dry_bulb_c: float, wet_bulb_c: float) -> float:
    """Compute psychrometric relative humidity ratio clamped to [0.01, 1.0]."""
    es_dry = saturation_vapor_pressure_kpa(dry_bulb_c)
    es_wet = saturation_vapor_pressure_kpa(wet_bulb_c)
    depression = max(0.0, dry_bulb_c - wet_bulb_c)
    # Standard psychrometric constant ~ 0.000662 * P_atm (101.325 kPa)
    ea = es_wet - (0.000662 * 101.325 * depression)
    if es_dry <= 1e-9:
        return 0.01
    rh = ea / es_dry
    return max(0.01, min(1.0, rh))


def compute_hailwood_horrobin_emc(dry_bulb_c: float, wet_bulb_c: float) -> float:
    """Compute equilibrium moisture content (%) via metric Hailwood-Horrobin equation."""
    rh = compute_relative_humidity_ratio(dry_bulb_c, wet_bulb_c)
    temp_c = max(0.0, min(110.0, float(dry_bulb_c)))
    w_coeff = 349.0 + 1.29 * temp_c + 0.0135 * (temp_c ** 2)
    k_coeff = 0.805 + 0.000736 * temp_c - 0.00000273 * (temp_c ** 2)
    k1 = 6.27 - 0.00938 * temp_c - 0.000303 * (temp_c ** 2)
    k2 = 1.91 + 0.0407 * temp_c - 0.000293 * (temp_c ** 2)
    krh = max(1e-6, min(0.995, k_coeff * rh))
    term1 = krh / (1.0 - krh)
    denom2 = 1.0 + k1 * krh + k1 * k2 * (krh ** 2)
    term2 = (k1 * krh + 2.0 * k1 * k2 * (krh ** 2)) / max(1e-9, denom2)
    emc = (1800.0 / w_coeff) * (term1 + term2)
    return round(max(0.5, min(35.0, emc)), 6)


def bridge_species_schema(
    req: TimberSchemaInput,
    envelope: SpeciesEnvelope,
    cache_hit: bool = False,
) -> BridgedSpeciesFeatures:
    """Transform v1/v2/v3 kiln telemetry deterministically into target schema fields."""
    if req.source_version not in SUPPORTED_VERSIONS:
        raise InvalidKilnInputError(
            f"Unsupported source schema version: {req.source_version}",
            error_code="E_UNSUPPORTED_SCHEMA_VERSION",
        )
    if req.target_version not in SUPPORTED_VERSIONS:
        raise InvalidKilnInputError(
            f"Unsupported target schema version: {req.target_version}",
            error_code="E_UNSUPPORTED_SCHEMA_VERSION",
        )

    thickness = max(1.0, float(req.board_thickness_mm or envelope.reference_thickness_mm))
    fields: dict[str, float] = {
        "dry_bulb_c": round(float(req.dry_bulb_c), 6),
        "wet_bulb_c": round(float(req.wet_bulb_c), 6),
        "core_mc_pct": round(float(req.core_mc_pct), 6),
        "shell_mc_pct": round(float(req.shell_mc_pct), 6),
    }
    derived: list[str] = []

    if req.target_version >= 2:
        depression = round(float(req.dry_bulb_c) - float(req.wet_bulb_c), 6)
        if req.source_version >= 2 and req.provided_emc_pct is not None:
            emc_pct = round(float(req.provided_emc_pct), 6)
        else:
            emc_pct = compute_hailwood_horrobin_emc(req.dry_bulb_c, req.wet_bulb_c)
            derived.append("emc_pct")
        gradient = round((float(req.core_mc_pct) - float(req.shell_mc_pct)) / thickness, 6)
        fields["wet_bulb_depression_c"] = depression
        fields["emc_pct"] = emc_pct
        fields["moisture_gradient_pct_per_mm"] = gradient
        derived.extend(["wet_bulb_depression_c", "moisture_gradient_pct_per_mm"])

    if req.target_version >= 3:
        fsp = max(1.0, envelope.fiber_saturation_pct)
        fsp_ratio = round(float(req.core_mc_pct) / fsp, 6)
        gradient_abs = abs(fields["moisture_gradient_pct_per_mm"])
        if req.source_version >= 3 and req.provided_stress_index is not None:
            stress_idx = round(float(req.provided_stress_index), 6)
        else:
            modulus_factor = envelope.stress_modulus_kpa / 10000.0
            moisture_amplification = 1.0 + max(0.0, fsp_ratio - 0.5)
            stress_idx = round(envelope.crack_sensitivity * modulus_factor * gradient_abs * moisture_amplification, 6)
            derived.append("stress_index")
        target_delta = round(float(req.core_mc_pct) - envelope.target_core_mc_pct, 6)
        fields["fiber_saturation_ratio"] = fsp_ratio
        fields["stress_index"] = stress_idx
        fields["target_mc_delta"] = target_delta
        derived.extend(["fiber_saturation_ratio", "target_mc_delta"])

    return BridgedSpeciesFeatures(
        species=envelope.species_code,
        source_version=req.source_version,
        target_version=req.target_version,
        config_hash=req.config_hash,
        fields=fields,
        derived_fields=tuple(sorted(set(derived))),
        cache_hit=cache_hit,
    )


def build_species_envelopes(species_catalog: dict[str, Any]) -> dict[str, SpeciesEnvelope]:
    raw_species = species_catalog.get("species", {})
    return {
        code: SpeciesEnvelope.from_dict(code, data)
        for code, data in raw_species.items()
    }
