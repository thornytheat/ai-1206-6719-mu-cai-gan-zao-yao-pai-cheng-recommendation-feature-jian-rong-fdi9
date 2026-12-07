"""Public service facade for three-tier probe dropout fallback and OOD checks."""

from __future__ import annotations

import threading
from typing import Any, Sequence

from timber_kiln_feats.core import InvalidKilnInputError, load_kiln_configs
from timber_kiln_feats.sensor_out_mux.contracts import (
    FallbackResolution,
    OodAssessment,
    SensorCandidate,
)
from timber_kiln_feats.sensor_out_mux.probe_fallback_engine import (
    compute_ece,
    evaluate_helmholtz_ood,
    resolve_zone_with_fallback,
)
from timber_kiln_feats.wood_ver_bridge.contracts import SpeciesEnvelope


class SensorOutMuxService:
    """Resolves offline kiln probes with config-hash-bound species baseline caches."""

    def __init__(
        self,
        species_catalog: dict[str, Any] | None = None,
        contract_policy: dict[str, Any] | None = None,
    ) -> None:
        if species_catalog is None or contract_policy is None:
            loaded_species, loaded_policy = load_kiln_configs()
            species_catalog = species_catalog or loaded_species
            contract_policy = contract_policy or loaded_policy
        self._envelopes: dict[str, SpeciesEnvelope] = {
            code: SpeciesEnvelope.from_dict(code, data)
            for code, data in species_catalog.get("species", {}).items()
        }
        fb_cfg = contract_policy.get("sensor_fallback", {})
        self.max_live_age_sec = float(fb_cfg.get("max_live_probe_age_sec", 300.0))
        self.max_peer_age_sec = float(fb_cfg.get("max_peer_probe_age_sec", 900.0))
        self.ood_energy_threshold = float(fb_cfg.get("ood_energy_threshold", 6.5))
        self.calibration_temperature = float(fb_cfg.get("calibration_temperature", 1.45))
        self._baseline_cache: dict[tuple[str, str], FallbackResolution] = {}
        self._active_config_hash: str = ""
        self._lock = threading.RLock()

    def _envelope(self, species: str) -> SpeciesEnvelope:
        key = species.strip()
        if key not in self._envelopes:
            raise InvalidKilnInputError(
                f"Unknown species '{species}' in sensor_out_mux",
                error_code="E_UNKNOWN_SPECIES",
            )
        return self._envelopes[key]

    def invalidate_for_config(self, new_config_hash: str, schema_version: int = 0) -> int:
        with self._lock:
            evicted = len(self._baseline_cache)
            self._baseline_cache.clear()
            self._active_config_hash = new_config_hash
            return evicted

    def baseline_cache_size(self) -> int:
        with self._lock:
            return len(self._baseline_cache)

    def assess_candidate(self, species: str, candidate: SensorCandidate) -> OodAssessment:
        env = self._envelope(species)
        return evaluate_helmholtz_ood(
            candidate,
            env,
            energy_threshold=self.ood_energy_threshold,
            calibration_temperature=self.calibration_temperature,
        )

    def resolve_zone(
        self,
        zone_id: str,
        species: str,
        schedule_ts_utc: float,
        zone_probes: Sequence[SensorCandidate],
        chamber_peer_probes: Sequence[SensorCandidate],
        config_hash: str,
    ) -> FallbackResolution:
        env = self._envelope(species)
        res = resolve_zone_with_fallback(
            zone_id=zone_id,
            envelope=env,
            schedule_ts_utc=schedule_ts_utc,
            zone_probes=zone_probes,
            chamber_peer_probes=chamber_peer_probes,
            config_hash=config_hash,
            max_live_age_sec=self.max_live_age_sec,
            max_peer_age_sec=self.max_peer_age_sec,
            energy_threshold=self.ood_energy_threshold,
            calibration_temperature=self.calibration_temperature,
        )
        if res.tier_used == "timber_species_baseline":
            with self._lock:
                if self._active_config_hash and config_hash != self._active_config_hash:
                    self._baseline_cache.clear()
                self._active_config_hash = config_hash
                self._baseline_cache[(config_hash, species)] = res
        return res

    def calibration_ece(self, confidences: Sequence[float], correctness: Sequence[int], num_bins: int = 5) -> float:
        return compute_ece(confidences, correctness, num_bins=num_bins)
