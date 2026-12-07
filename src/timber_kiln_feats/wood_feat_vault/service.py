"""Public service facade for contract mutations and downstream cache propagation."""

from __future__ import annotations

from typing import Any

from timber_kiln_feats.core import (
    ConfigInvalidationRegistry,
    WoodWalStore,
    load_kiln_configs,
)
from timber_kiln_feats.sensor_out_mux.service import SensorOutMuxService
from timber_kiln_feats.timber_feat_log.service import TimberFeatLogService
from timber_kiln_feats.wood_feat_vault.contract_registry import (
    bootstrap_contract_state,
    execute_contract_transition,
    extract_schema_fields,
    row_to_snapshot,
)
from timber_kiln_feats.wood_feat_vault.contracts import (
    ActiveContractSnapshot,
    ContractMutationOutcome,
    ContractMutationRequest,
)
from timber_kiln_feats.wood_ver_bridge.service import WoodVerBridgeService

DEFAULT_CONTRACT_KEY = "timber_drying_schedule"


class WoodFeatVaultService:
    """Manages optimistic contract upgrades/rollbacks and config_hash invalidation."""

    def __init__(
        self,
        store: WoodWalStore,
        bridge_service: WoodVerBridgeService | None = None,
        sensor_service: SensorOutMuxService | None = None,
        log_service: TimberFeatLogService | None = None,
        species_catalog: dict[str, Any] | None = None,
        contract_policy: dict[str, Any] | None = None,
        contract_key: str = DEFAULT_CONTRACT_KEY,
    ) -> None:
        if species_catalog is None or contract_policy is None:
            loaded_sp, loaded_pol = load_kiln_configs()
            species_catalog = species_catalog or loaded_sp
            contract_policy = contract_policy or loaded_pol
        self._store = store
        self._species_catalog = species_catalog
        self._contract_policy = contract_policy
        self._contract_key = contract_key
        self._registry = ConfigInvalidationRegistry()

        if bridge_service is not None:
            self._registry.register("wood_ver_bridge", bridge_service.invalidate_for_config)
        if sensor_service is not None:
            self._registry.register("sensor_out_mux", sensor_service.invalidate_for_config)
        if log_service is not None:
            self._registry.register("timber_feat_log", log_service.invalidate_for_config)

        bootstrap_contract_state(self._store, self._contract_key, self._species_catalog, self._contract_policy)

    def register_invalidation_target(self, name: str, callback: Any) -> None:
        self._registry.register(name, callback)

    def get_active_contract(self, contract_key: str | None = None) -> ActiveContractSnapshot:
        key = contract_key or self._contract_key
        row = self._store.get_contract(key)
        if row is None:
            return bootstrap_contract_state(self._store, key, self._species_catalog, self._contract_policy)
        fields = extract_schema_fields(self._contract_policy, row.schema_version)
        return row_to_snapshot(row, fields)

    def upgrade(
        self,
        expected_version: int,
        target_schema_version: int,
        operator: str = "kiln_engineer",
        reason: str = "schema upgrade",
        contract_key: str | None = None,
        extra_overrides: dict[str, Any] | None = None,
    ) -> ContractMutationOutcome:
        req = ContractMutationRequest(
            contract_key=contract_key or self._contract_key,
            expected_version=int(expected_version),
            target_schema_version=int(target_schema_version),
            operator=operator,
            reason=reason,
            extra_overrides=extra_overrides,
        )
        return execute_contract_transition(
            store=self._store,
            registry=self._registry,
            species_catalog=self._species_catalog,
            contract_policy=self._contract_policy,
            request=req,
            action="upgrade",
        )

    def rollback(
        self,
        expected_version: int,
        target_schema_version: int,
        operator: str = "kiln_engineer",
        reason: str = "schema rollback",
        contract_key: str | None = None,
        extra_overrides: dict[str, Any] | None = None,
    ) -> ContractMutationOutcome:
        req = ContractMutationRequest(
            contract_key=contract_key or self._contract_key,
            expected_version=int(expected_version),
            target_schema_version=int(target_schema_version),
            operator=operator,
            reason=reason,
            extra_overrides=extra_overrides,
        )
        return execute_contract_transition(
            store=self._store,
            registry=self._registry,
            species_catalog=self._species_catalog,
            contract_policy=self._contract_policy,
            request=req,
            action="rollback",
        )

    def history(self, contract_key: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return self._store.list_contract_history(contract_key or self._contract_key, limit=limit)

    def invalidation_events(self) -> list[dict[str, Any]]:
        return self._registry.recent_events()
