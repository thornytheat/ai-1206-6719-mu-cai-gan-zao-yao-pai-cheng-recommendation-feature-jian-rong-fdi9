"""Core contract transition engine binding SQLite WAL locks and invalidations."""

from __future__ import annotations

from typing import Any

from timber_kiln_feats.core import (
    ConfigInvalidationRegistry,
    ContractRow,
    InvalidKilnInputError,
    WoodWalStore,
    compute_config_hash,
)
from timber_kiln_feats.wood_feat_vault.contracts import (
    ActiveContractSnapshot,
    ContractMutationOutcome,
    ContractMutationRequest,
)


def extract_schema_fields(contract_policy: dict[str, Any], schema_version: int) -> tuple[str, ...]:
    supported = {int(v) for v in contract_policy.get("supported_versions", [1, 2, 3])}
    if int(schema_version) not in supported:
        raise InvalidKilnInputError(
            f"Unsupported schema_version {schema_version}; supported={sorted(supported)}",
            error_code="E_UNSUPPORTED_SCHEMA_VERSION",
        )
    gens = contract_policy.get("schema_generations", {})
    gen_entry = gens.get(str(int(schema_version))) or gens.get(int(schema_version))
    if not gen_entry or "fields" not in gen_entry:
        raise InvalidKilnInputError(
            f"Missing schema_generations entry for version {schema_version}",
            error_code="E_SCHEMA_POLICY_MISSING",
        )
    return tuple(str(f) for f in gen_entry["fields"])


def bootstrap_contract_state(
    store: WoodWalStore,
    contract_key: str,
    species_catalog: dict[str, Any],
    contract_policy: dict[str, Any],
) -> ActiveContractSnapshot:
    default_schema = int(contract_policy.get("default_contract_version", 2))
    initial_hash = compute_config_hash(default_schema, species_catalog, contract_policy)
    row = store.ensure_contract(
        contract_key=contract_key,
        default_schema_version=default_schema,
        initial_config_hash=initial_hash,
    )
    fields = extract_schema_fields(contract_policy, row.schema_version)
    return row_to_snapshot(row, fields)


def row_to_snapshot(row: ContractRow, schema_fields: tuple[str, ...]) -> ActiveContractSnapshot:
    return ActiveContractSnapshot(
        contract_key=row.contract_key,
        version=row.version,
        schema_version=row.schema_version,
        config_hash=row.config_hash,
        schema_fields=schema_fields,
        updated_at_utc=row.updated_at_utc,
        operator=row.operator,
        notes=row.notes,
    )


def execute_contract_transition(
    store: WoodWalStore,
    registry: ConfigInvalidationRegistry,
    species_catalog: dict[str, Any],
    contract_policy: dict[str, Any],
    request: ContractMutationRequest,
    action: str,
) -> ContractMutationOutcome:
    """Validate transition, execute optimistic-locked SQLite update, and invalidate caches."""
    if not request.contract_key.strip():
        raise InvalidKilnInputError("contract_key cannot be empty", error_code="E_EMPTY_CONTRACT_KEY")
    fields = extract_schema_fields(contract_policy, request.target_schema_version)

    current = store.get_contract(request.contract_key)
    if current is None:
        bootstrap_contract_state(store, request.contract_key, species_catalog, contract_policy)
        current = store.get_contract(request.contract_key)
        assert current is not None

    if action == "upgrade" and request.target_schema_version < current.schema_version:
        raise InvalidKilnInputError(
            f"Upgrade cannot target lower schema_version {request.target_schema_version} < {current.schema_version}",
            error_code="E_INVALID_UPGRADE_DIRECTION",
        )
    if action == "rollback" and request.target_schema_version >= current.schema_version:
        raise InvalidKilnInputError(
            f"Rollback must target lower schema_version than current {current.schema_version}",
            error_code="E_INVALID_ROLLBACK_DIRECTION",
        )

    new_hash = compute_config_hash(
        schema_version=request.target_schema_version,
        species_catalog=species_catalog,
        contract_policy=contract_policy,
        extra_overrides=request.extra_overrides,
    )
    updated = store.transition_contract(
        contract_key=request.contract_key,
        expected_version=request.expected_version,
        target_schema_version=request.target_schema_version,
        new_config_hash=new_hash,
        action=action,
        operator=request.operator.strip() or "operator",
        reason=request.reason.strip() or action,
    )
    evicted = registry.notify(updated.config_hash, updated.schema_version)
    return ContractMutationOutcome(
        action=action,
        contract_key=updated.contract_key,
        previous_version=current.version,
        new_version=updated.version,
        previous_schema_version=current.schema_version,
        new_schema_version=updated.schema_version,
        previous_config_hash=current.config_hash,
        new_config_hash=updated.config_hash,
        evicted_caches=evicted,
        schema_fields=fields,
    )
