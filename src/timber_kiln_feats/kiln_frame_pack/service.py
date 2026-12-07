"""Public service facade for batch-invariant kiln scheduling frame packing."""

from __future__ import annotations

from typing import Sequence

from timber_kiln_feats.core import load_kiln_configs
from timber_kiln_feats.humidity_welford.contracts import WelfordFrozenSnapshot
from timber_kiln_feats.humidity_welford.service import HumidityWelfordService
from timber_kiln_feats.kiln_frame_pack.batch_frame_packer import (
    max_frame_difference,
    pack_kiln_batch,
    pack_single_kiln_frame,
)
from timber_kiln_feats.kiln_frame_pack.contracts import (
    KilnBatchFrame,
    KilnFrameSampleInput,
    PackedKilnFrame,
)


class KilnFramePackService:
    """Packs single and batched kiln zone features without cross-sample bleed."""

    def __init__(self, welford_service: HumidityWelfordService | None = None) -> None:
        self._welford = welford_service or HumidityWelfordService()
        _, policy = load_kiln_configs()
        pack_cfg = policy.get("frame_packing", {})
        self.default_max_zones = int(pack_cfg.get("max_zones_per_kiln", 8))
        self.pad_value = float(pack_cfg.get("pad_value", 0.0))
        self.batch_invariance_atol = float(pack_cfg.get("batch_invariance_atol", 1e-9))

    def pack_single(
        self,
        sample: KilnFrameSampleInput,
        feature_names: Sequence[str],
        snapshot: WelfordFrozenSnapshot,
        pad_to_width: int | None = None,
    ) -> PackedKilnFrame:
        width = pad_to_width if pad_to_width is not None else max(1, len(sample.zones))
        return pack_single_kiln_frame(
            sample=sample,
            feature_names=feature_names,
            snapshot=snapshot,
            welford_service=self._welford,
            pad_to_width=width,
            pad_value=self.pad_value,
        )

    def pack_batch(
        self,
        samples: Sequence[KilnFrameSampleInput],
        feature_names: Sequence[str],
        snapshot: WelfordFrozenSnapshot,
        min_pad_width: int = 1,
    ) -> KilnBatchFrame:
        return pack_kiln_batch(
            samples=samples,
            feature_names=feature_names,
            snapshot=snapshot,
            welford_service=self._welford,
            min_pad_width=min_pad_width,
            max_zones_cap=max(self.default_max_zones, 64),
            pad_value=self.pad_value,
        )

    def verify_batch_invariance(
        self,
        single: PackedKilnFrame,
        batched: PackedKilnFrame,
        atol: float | None = None,
    ) -> tuple[bool, float]:
        tol = self.batch_invariance_atol if atol is None else float(atol)
        diff = max_frame_difference(single, batched)
        return diff <= tol, diff
