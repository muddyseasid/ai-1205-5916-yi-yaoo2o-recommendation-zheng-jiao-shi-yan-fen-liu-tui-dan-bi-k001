"""Orthogonal multi-layer router with deterministic priority arbitration and config_hash sync."""

from .contracts import (
    LayerAssignmentDecision,
    OrthogonalRoutingVerdict,
    PharmacyTrafficContext,
    RouterConfigError,
    RoutingPolicyRule,
)
from .service import OrthoLayerRouterService

__all__ = [
    "LayerAssignmentDecision",
    "OrthoLayerRouterService",
    "OrthogonalRoutingVerdict",
    "PharmacyTrafficContext",
    "RouterConfigError",
    "RoutingPolicyRule",
]
