"""Data contracts for masked and batch-invariant kiln feature frame packing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class ZoneFeatureVector:
    zone_id: str
    raw_fields: Mapping[str, float]
    tier_used: str = "live_probe"


@dataclass(frozen=True)
class KilnFrameSampleInput:
    kiln_id: str
    species: str
    schema_version: int
    config_hash: str
    zones: tuple[ZoneFeatureVector, ...]


@dataclass(frozen=True)
class PackedKilnFrame:
    kiln_id: str
    species: str
    schema_version: int
    config_hash: str
    feature_names: tuple[str, ...]
    valid_zone_count: int
    padded_zone_width: int
    valid_mask: tuple[int, ...]
    normalized_matrix: tuple[tuple[float, ...], ...]
    raw_matrix: tuple[tuple[float, ...], ...]
    pooled_mean: dict[str, float]
    pooled_max: dict[str, float]
    status_code: str


@dataclass(frozen=True)
class KilnBatchFrame:
    batch_size: int
    padded_zone_width: int
    feature_names: tuple[str, ...]
    frames: tuple[PackedKilnFrame, ...]
    config_hash: str
