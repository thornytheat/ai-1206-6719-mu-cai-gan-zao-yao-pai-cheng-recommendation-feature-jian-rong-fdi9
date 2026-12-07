"""Numerical Welford variance accumulation, Chan batch merging, and PR-AUC safety."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from timber_kiln_feats.core import InvalidKilnInputError
from timber_kiln_feats.humidity_welford.contracts import (
    CrackBucketMetrics,
    WelfordChannelStats,
)


class WelfordAccumulator:
    """Single-pass Welford mean/M2 tracker preventing catastrophic cancellation."""

    def __init__(self, channel_name: str, epsilon: float = 1e-6) -> None:
        if epsilon <= 0.0:
            raise InvalidKilnInputError("Welford epsilon must be positive", error_code="E_INVALID_EPSILON")
        self.channel_name = channel_name
        self.epsilon = float(epsilon)
        self.count: int = 0
        self.mean: float = 0.0
        self.m2: float = 0.0

    def update(self, value: float) -> None:
        val = float(value)
        if not math.isfinite(val):
            raise InvalidKilnInputError(
                f"Non-finite value for channel '{self.channel_name}': {value}",
                error_code="E_NON_FINITE_READING",
            )
        self.count += 1
        delta = val - self.mean
        self.mean += delta / self.count
        delta2 = val - self.mean
        self.m2 += delta * delta2

    def update_batch(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(val)

    def merge(self, other: "WelfordAccumulator") -> "WelfordAccumulator":
        """Chan's parallel merge combining two disjoint chamber streams cleanly."""
        if other.channel_name != self.channel_name:
            raise InvalidKilnInputError(
                f"Cannot merge '{self.channel_name}' with '{other.channel_name}'",
                error_code="E_CHANNEL_MISMATCH",
            )
        merged = WelfordAccumulator(self.channel_name, epsilon=self.epsilon)
        if self.count == 0:
            merged.count, merged.mean, merged.m2 = other.count, other.mean, other.m2
            return merged
        if other.count == 0:
            merged.count, merged.mean, merged.m2 = self.count, self.mean, self.m2
            return merged
        total = self.count + other.count
        delta = other.mean - self.mean
        merged.count = total
        merged.mean = self.mean + delta * (other.count / total)
        merged.m2 = self.m2 + other.m2 + (delta ** 2) * (self.count * other.count / total)
        return merged

    def stats(self, ddof: int = 0) -> WelfordChannelStats:
        if self.count == 0:
            return WelfordChannelStats(
                channel_name=self.channel_name,
                count=0,
                mean=0.0,
                m2=0.0,
                variance=0.0,
                stddev=math.sqrt(self.epsilon),
                status_code="EMPTY_PROBE_STREAM",
            )
        denom = max(1, self.count - ddof)
        raw_var = max(0.0, self.m2 / denom) if self.count > ddof else 0.0
        stddev = math.sqrt(raw_var + self.epsilon)
        status = "ZERO_VARIANCE_CLAMPED" if raw_var <= 1e-15 else "OK"
        return WelfordChannelStats(
            channel_name=self.channel_name,
            count=self.count,
            mean=self.mean,
            m2=self.m2,
            variance=raw_var,
            stddev=stddev,
            status_code=status,
        )

    def normalize(self, value: float) -> tuple[float, WelfordChannelStats]:
        st = self.stats(ddof=0)
        if st.count == 0:
            return 0.0, st
        val = float(value)
        if not math.isfinite(val):
            raise InvalidKilnInputError(
                f"Non-finite normalization value for '{self.channel_name}'",
                error_code="E_NON_FINITE_READING",
            )
        if st.variance <= 1e-15 and abs(val - st.mean) <= 1e-12:
            return 0.0, st
        return (val - st.mean) / st.stddev, st


def normalize_with_frozen_stats(value: float, stats: WelfordChannelStats, epsilon: float) -> tuple[float, str]:
    """Pure stateless normalization using a frozen inference snapshot."""
    if stats.count == 0:
        return 0.0, "EMPTY_PROBE_STREAM"
    val = float(value)
    if not math.isfinite(val):
        raise InvalidKilnInputError(
            f"Non-finite inference reading for '{stats.channel_name}'",
            error_code="E_NON_FINITE_READING",
        )
    if stats.variance <= 1e-15 and abs(val - stats.mean) <= 1e-12:
        return 0.0, "ZERO_VARIANCE_CLAMPED"
    denom = math.sqrt(max(0.0, stats.variance) + epsilon)
    return (val - stats.mean) / denom, stats.status_code


def evaluate_crack_bucket_metrics(
    labels: Sequence[int],
    scores: Sequence[float],
    threshold: float = 0.5,
) -> CrackBucketMetrics:
    """Compute imbalanced crack-rate classification metrics without 0/0 crashes."""
    if len(labels) != len(scores):
        raise InvalidKilnInputError("labels and scores must have equal length", error_code="E_METRIC_LENGTH_MISMATCH")
    n = len(labels)
    if n == 0:
        return CrackBucketMetrics(
            total_samples=0,
            positive_samples=0,
            positive_rate=0.0,
            precision=0.0,
            recall=0.0,
            f1=0.0,
            pr_auc=0.0,
            status_code="EMPTY_PROBE_STREAM",
        )
    pos_total = sum(1 for y in labels if int(y) > 0)
    if pos_total == 0:
        return CrackBucketMetrics(
            total_samples=n,
            positive_samples=0,
            positive_rate=0.0,
            precision=0.0,
            recall=0.0,
            f1=0.0,
            pr_auc=0.0,
            status_code="ZERO_POSITIVE_LABELS",
        )

    tp = fp = fn = 0
    for y, s in zip(labels, scores):
        pred = 1 if float(s) >= threshold else 0
        truth = 1 if int(y) > 0 else 0
        if pred == 1 and truth == 1:
            tp += 1
        elif pred == 1 and truth == 0:
            fp += 1
        elif pred == 0 and truth == 1:
            fn += 1

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

    # Step-wise PR-AUC sorted by descending predicted risk score
    ranked = sorted(zip(scores, labels), key=lambda pair: float(pair[0]), reverse=True)
    cum_tp = 0
    cum_fp = 0
    prev_recall = 0.0
    pr_auc = 0.0
    for _, y in ranked:
        if int(y) > 0:
            cum_tp += 1
        else:
            cum_fp += 1
        cur_recall = cum_tp / pos_total
        cur_precision = cum_tp / (cum_tp + cum_fp)
        pr_auc += (cur_recall - prev_recall) * cur_precision
        prev_recall = cur_recall

    return CrackBucketMetrics(
        total_samples=n,
        positive_samples=pos_total,
        positive_rate=round(pos_total / n, 6),
        precision=round(precision, 6),
        recall=round(recall, 6),
        f1=round(f1, 6),
        pr_auc=round(pr_auc, 6),
        status_code="OK",
    )
