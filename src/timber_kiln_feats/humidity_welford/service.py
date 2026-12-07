"""Public service facade for streaming Welford psychrometric normalization."""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Iterable, Mapping, Sequence

from timber_kiln_feats.humidity_welford.contracts import (
    CrackBucketMetrics,
    WelfordChannelStats,
    WelfordFrozenSnapshot,
    WelfordNormalizationResult,
)
from timber_kiln_feats.humidity_welford.psychro_welford import (
    WelfordAccumulator,
    evaluate_crack_bucket_metrics,
    normalize_with_frozen_stats,
)


class HumidityWelfordService:
    """Manages per-channel streaming Welford accumulators and frozen snapshots."""

    def __init__(self, epsilon: float = 1e-6) -> None:
        self.epsilon = float(epsilon)
        self._accumulators: dict[str, WelfordAccumulator] = {}
        self._lock = threading.RLock()

    def observe(self, channel_name: str, value: float) -> WelfordChannelStats:
        with self._lock:
            acc = self._accumulators.setdefault(channel_name, WelfordAccumulator(channel_name, self.epsilon))
            acc.update(value)
            return acc.stats()

    def observe_batch(self, channel_name: str, values: Iterable[float]) -> WelfordChannelStats:
        with self._lock:
            acc = self._accumulators.setdefault(channel_name, WelfordAccumulator(channel_name, self.epsilon))
            acc.update_batch(values)
            return acc.stats()

    def observe_feature_dicts(self, records: Iterable[Mapping[str, float]], channels: Sequence[str]) -> WelfordFrozenSnapshot:
        with self._lock:
            for rec in records:
                for ch in channels:
                    if ch in rec and rec[ch] is not None:
                        acc = self._accumulators.setdefault(ch, WelfordAccumulator(ch, self.epsilon))
                        acc.update(float(rec[ch]))
            return self.freeze_snapshot(channels)

    def freeze_snapshot(self, channels: Sequence[str] | None = None) -> WelfordFrozenSnapshot:
        with self._lock:
            keys = list(channels) if channels is not None else sorted(self._accumulators)
            frozen: dict[str, WelfordChannelStats] = {}
            for ch in keys:
                acc = self._accumulators.get(ch)
                if acc is None:
                    acc = WelfordAccumulator(ch, self.epsilon)
                frozen[ch] = acc.stats()
            digest_payload = {
                ch: {"n": st.count, "m": round(st.mean, 12), "v": round(st.variance, 12)}
                for ch, st in sorted(frozen.items())
            }
            snap_id = hashlib.sha256(json.dumps(digest_payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]
            return WelfordFrozenSnapshot(snapshot_id=snap_id, epsilon=self.epsilon, channels=frozen)

    def normalize_with_snapshot(
        self,
        snapshot: WelfordFrozenSnapshot,
        features: Mapping[str, float],
    ) -> dict[str, WelfordNormalizationResult]:
        out: dict[str, WelfordNormalizationResult] = {}
        for ch, raw_val in features.items():
            st = snapshot.channels.get(ch)
            if st is None:
                st = WelfordChannelStats(ch, 0, 0.0, 0.0, 0.0, self.epsilon ** 0.5, "EMPTY_PROBE_STREAM")
            norm_val, status = normalize_with_frozen_stats(float(raw_val), st, snapshot.epsilon)
            out[ch] = WelfordNormalizationResult(
                channel_name=ch,
                raw_value=float(raw_val),
                normalized_value=norm_val,
                mean=st.mean,
                stddev=st.stddev,
                status_code=status,
            )
        return out

    def score_crack_bucket(
        self,
        labels: Sequence[int],
        scores: Sequence[float],
        threshold: float = 0.5,
    ) -> CrackBucketMetrics:
        return evaluate_crack_bucket_metrics(labels, scores, threshold=threshold)
