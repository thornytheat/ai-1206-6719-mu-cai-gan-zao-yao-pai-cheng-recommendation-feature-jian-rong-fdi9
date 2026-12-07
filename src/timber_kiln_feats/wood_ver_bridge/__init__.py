"""Multi-generation timber species schema bridge (v1 -> v2 -> v3)."""

from __future__ import annotations

from timber_kiln_feats.wood_ver_bridge.contracts import (
    BridgedSpeciesFeatures,
    SpeciesEnvelope,
    TimberSchemaInput,
)
from timber_kiln_feats.wood_ver_bridge.service import WoodVerBridgeService

__all__ = [
    "BridgedSpeciesFeatures",
    "SpeciesEnvelope",
    "TimberSchemaInput",
    "WoodVerBridgeService",
]
