"""Per-sample masked normalization and padding-invariant pooling."""

from __future__ import annotations

from typing import Sequence

from timber_kiln_feats.core import InvalidKilnInputError
from timber_kiln_feats.humidity_welford.contracts import WelfordFrozenSnapshot
from timber_kiln_feats.humidity_welford.service import HumidityWelfordService
from timber_kiln_feats.kiln_frame_pack.contracts import (
    KilnBatchFrame,
    KilnFrameSampleInput,
    PackedKilnFrame,
)


def pack_single_kiln_frame(
    sample: KilnFrameSampleInput,
    feature_names: Sequence[str],
    snapshot: WelfordFrozenSnapshot,
    welford_service: HumidityWelfordService,
    pad_to_width: int,
    pad_value: float = 0.0,
) -> PackedKilnFrame:
    """Pack and normalize one kiln sample strictly isolated from batch siblings."""
    if pad_to_width < len(sample.zones):
        raise InvalidKilnInputError(
            f"pad_to_width={pad_to_width} < valid zones={len(sample.zones)} for {sample.kiln_id}",
            error_code="E_PAD_WIDTH_UNDERFLOW",
        )
    ordered_names = tuple(feature_names)
    if not ordered_names:
        raise InvalidKilnInputError("feature_names cannot be empty", error_code="E_EMPTY_FEATURE_SCHEMA")

    valid_count = len(sample.zones)
    valid_mask: list[int] = []
    norm_rows: list[tuple[float, ...]] = []
    raw_rows: list[tuple[float, ...]] = []

    for zone in sample.zones:
        selected_raw = {name: float(zone.raw_fields.get(name, 0.0)) for name in ordered_names}
        normed = welford_service.normalize_with_snapshot(snapshot, selected_raw)
        valid_mask.append(1)
        raw_rows.append(tuple(selected_raw[name] for name in ordered_names))
        norm_rows.append(tuple(normed[name].normalized_value for name in ordered_names))

    zero_row = tuple(float(pad_value) for _ in ordered_names)
    for _ in range(pad_to_width - valid_count):
        valid_mask.append(0)
        raw_rows.append(zero_row)
        norm_rows.append(zero_row)

    pooled_mean: dict[str, float] = {}
    pooled_max: dict[str, float] = {}
    if valid_count == 0:
        for name in ordered_names:
            pooled_mean[name] = 0.0
            pooled_max[name] = 0.0
        status = "EMPTY_ZONE_FRAME"
    else:
        for col_idx, name in enumerate(ordered_names):
            active_vals = [norm_rows[r][col_idx] for r in range(valid_count) if valid_mask[r] == 1]
            pooled_mean[name] = sum(active_vals) / len(active_vals)
            pooled_max[name] = max(active_vals)
        status = "OK"

    return PackedKilnFrame(
        kiln_id=sample.kiln_id,
        species=sample.species,
        schema_version=sample.schema_version,
        config_hash=sample.config_hash,
        feature_names=ordered_names,
        valid_zone_count=valid_count,
        padded_zone_width=pad_to_width,
        valid_mask=tuple(valid_mask),
        normalized_matrix=tuple(norm_rows),
        raw_matrix=tuple(raw_rows),
        pooled_mean=pooled_mean,
        pooled_max=pooled_max,
        status_code=status,
    )


def pack_kiln_batch(
    samples: Sequence[KilnFrameSampleInput],
    feature_names: Sequence[str],
    snapshot: WelfordFrozenSnapshot,
    welford_service: HumidityWelfordService,
    min_pad_width: int = 1,
    max_zones_cap: int = 64,
    pad_value: float = 0.0,
) -> KilnBatchFrame:
    """Pack a dynamic batch of variable-zone kilns preserving exact batch=1 invariance."""
    if not samples:
        return KilnBatchFrame(
            batch_size=0,
            padded_zone_width=0,
            feature_names=tuple(feature_names),
            frames=(),
            config_hash="",
        )
    max_len = max(len(s.zones) for s in samples)
    if max_len > max_zones_cap:
        raise InvalidKilnInputError(
            f"Kiln zone count {max_len} exceeds cap {max_zones_cap}",
            error_code="E_ZONE_COUNT_EXCEEDS_CAP",
        )
    target_width = max(int(min_pad_width), max_len)
    frames = tuple(
        pack_single_kiln_frame(
            sample=sample,
            feature_names=feature_names,
            snapshot=snapshot,
            welford_service=welford_service,
            pad_to_width=target_width,
            pad_value=pad_value,
        )
        for sample in samples
    )
    return KilnBatchFrame(
        batch_size=len(frames),
        padded_zone_width=target_width,
        feature_names=tuple(feature_names),
        frames=frames,
        config_hash=samples[0].config_hash,
    )


def max_frame_difference(single: PackedKilnFrame, batched: PackedKilnFrame) -> float:
    """Measure maximum absolute deviation on valid slots and pooled summaries."""
    if single.valid_zone_count != batched.valid_zone_count:
        raise InvalidKilnInputError("Mismatched valid_zone_count", error_code="E_PARITY_MISMATCH")
    if single.feature_names != batched.feature_names:
        raise InvalidKilnInputError("Mismatched feature_names", error_code="E_PARITY_MISMATCH")
    max_diff = 0.0
    for r in range(single.valid_zone_count):
        for c in range(len(single.feature_names)):
            diff = abs(single.normalized_matrix[r][c] - batched.normalized_matrix[r][c])
            if diff > max_diff:
                max_diff = diff
    for name in single.feature_names:
        diff_mean = abs(single.pooled_mean[name] - batched.pooled_mean[name])
        diff_max = abs(single.pooled_max[name] - batched.pooled_max[name])
        max_diff = max(max_diff, diff_mean, diff_max)
    return max_diff
