"""Data contracts for SQLite WAL optimistic-locked schema transitions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ContractMutationRequest:
    contract_key: str
    expected_version: int
    target_schema_version: int
    operator: str
    reason: str
    extra_overrides: dict[str, Any] | None = None


@dataclass(frozen=True)
class ActiveContractSnapshot:
    contract_key: str
    version: int
    schema_version: int
    config_hash: str
    schema_fields: tuple[str, ...]
    updated_at_utc: str
    operator: str
    notes: str


@dataclass(frozen=True)
class ContractMutationOutcome:
    action: str
    contract_key: str
    previous_version: int
    new_version: int
    previous_schema_version: int
    new_schema_version: int
    previous_config_hash: str
    new_config_hash: str
    evicted_caches: dict[str, int]
    schema_fields: tuple[str, ...]
