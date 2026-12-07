"""Public service facade for species schema bridging with config_hash cache."""

from __future__ import annotations

import threading
from typing import Any

from timber_kiln_feats.core import InvalidKilnInputError, load_kiln_configs
from timber_kiln_feats.wood_ver_bridge.contracts import (
    BridgedSpeciesFeatures,
    SpeciesEnvelope,
    TimberSchemaInput,
)
from timber_kiln_feats.wood_ver_bridge.species_schema_mapper import (
    bridge_species_schema,
    build_species_envelopes,
)


class WoodVerBridgeService:
    """Version-aware species schema converter bound to active config_hash."""

    def __init__(self, species_catalog: dict[str, Any] | None = None) -> None:
        if species_catalog is None:
            species_catalog, _ = load_kiln_configs()
        self._envelopes: dict[str, SpeciesEnvelope] = build_species_envelopes(species_catalog)
        self._active_config_hash: str = ""
        self._cache: dict[tuple[Any, ...], BridgedSpeciesFeatures] = {}
        self._lock = threading.RLock()

    def get_envelope(self, species_code: str) -> SpeciesEnvelope:
        key = species_code.strip()
        if key not in self._envelopes:
            raise InvalidKilnInputError(
                f"Unknown timber species: '{species_code}'",
                error_code="E_UNKNOWN_SPECIES",
                detail={"known_species": sorted(self._envelopes)},
            )
        return self._envelopes[key]

    def invalidate_for_config(self, new_config_hash: str, schema_version: int = 0) -> int:
        """Purge cached schema projections whenever config_hash changes."""
        with self._lock:
            evicted = len(self._cache)
            self._cache.clear()
            self._active_config_hash = new_config_hash
            return evicted

    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def convert(self, req: TimberSchemaInput) -> BridgedSpeciesFeatures:
        envelope = self.get_envelope(req.species)
        cache_key = (
            req.config_hash,
            req.species,
            req.source_version,
            req.target_version,
            round(req.dry_bulb_c, 6),
            round(req.wet_bulb_c, 6),
            round(req.core_mc_pct, 6),
            round(req.shell_mc_pct, 6),
            round(req.board_thickness_mm, 6),
            req.provided_emc_pct,
            req.provided_stress_index,
        )
        with self._lock:
            if self._active_config_hash and req.config_hash != self._active_config_hash:
                self._cache.clear()
                self._active_config_hash = req.config_hash
            cached = self._cache.get(cache_key)
            if cached is not None:
                return BridgedSpeciesFeatures(
                    species=cached.species,
                    source_version=cached.source_version,
                    target_version=cached.target_version,
                    config_hash=cached.config_hash,
                    fields=dict(cached.fields),
                    derived_fields=cached.derived_fields,
                    cache_hit=True,
                )
            computed = bridge_species_schema(req, envelope, cache_hit=False)
            self._cache[cache_key] = computed
            if not self._active_config_hash:
                self._active_config_hash = req.config_hash
            return computed
