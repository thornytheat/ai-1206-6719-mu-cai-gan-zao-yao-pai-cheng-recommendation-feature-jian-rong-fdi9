"""Data contracts for Welford online moisture statistics and empty-bucket metrics."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WelfordChannelStats:
    channel_name: str
    count: int
    mean: float
    m2: float
    variance: float
    stddev: float
    status_code: str


@dataclass(frozen=True)
class WelfordFrozenSnapshot:
    snapshot_id: str
    epsilon: float
    channels: dict[str, WelfordChannelStats]


@dataclass(frozen=True)
class WelfordNormalizationResult:
    channel_name: str
    raw_value: float
    normalized_value: float
    mean: float
    stddev: float
    status_code: str


@dataclass(frozen=True)
class CrackBucketMetrics:
    total_samples: int
    positive_samples: int
    positive_rate: float
    precision: float
    recall: float
    f1: float
    pr_auc: float
    status_code: str
