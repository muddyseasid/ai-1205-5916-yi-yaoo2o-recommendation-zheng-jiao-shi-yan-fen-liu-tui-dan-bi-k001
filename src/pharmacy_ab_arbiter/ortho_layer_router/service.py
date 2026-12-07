"""Service facade for orthogonal multi-layer traffic routing bound to WAL config_hash."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from ..bucket_budget_splitter import BucketBudgetAllocation
from ..rx_exp_state_store import ConfigEpochBroadcast, ExperimentEpochSnapshot, RxExpStateService
from ..rx_traffic_hasher import LayerBucketSpec, RxTrafficHasherService, TrafficHashRequest
from .contracts import (
    LayerAssignmentDecision,
    OrthogonalRoutingVerdict,
    PharmacyTrafficContext,
    RouterConfigError,
    RoutingPolicyRule,
)
from .layer_router import arbitrate_layer_policies, canonicalize_rules, summarize_layer_assignment


@dataclass(slots=True)
class _ActiveLayerSlot:
    experiment_id: str
    layer_id: str
    layer_salt: str
    baseline_variant: str
    state_version: int
    state: str
    config_hash: str
    layer_spec: LayerBucketSpec
    bucket_unit: str = "patient"


class OrthoLayerRouterService:
    """Routes Pharmacy O2O requests across orthogonal layers with live config_hash sync."""

    def __init__(
        self,
        hasher_service: RxTrafficHasherService | None = None,
        rules: Sequence[RoutingPolicyRule | dict[str, Any]] = (),
        state_service: RxExpStateService | None = None,
    ) -> None:
        self.hasher = hasher_service or RxTrafficHasherService()
        self._rules: list[RoutingPolicyRule] = []
        self._layers: dict[str, _ActiveLayerSlot] = {}
        self.active_global_config_hash: str = "UNINITIALIZED"
        if rules:
            self.set_rules(rules)
        if state_service is not None:
            self.sync_from_state_service(state_service)
            state_service.subscribe(self.on_config_epoch)

    def set_rules(self, rules: Sequence[RoutingPolicyRule | dict[str, Any]]) -> None:
        """Load and canonicalize policy rules into explicit priority order."""
        parsed = [
            item if isinstance(item, RoutingPolicyRule) else RoutingPolicyRule.from_dict(item)
            for item in rules
        ]
        self._rules = canonicalize_rules(parsed)

    def get_rules(self) -> list[RoutingPolicyRule]:
        return list(self._rules)

    def _register_layer_snapshot(
        self,
        experiment_id: str,
        layer_id: str,
        layer_salt: str,
        baseline_variant: str,
        state_version: int,
        state: str,
        config_hash: str,
        allocations: dict[str, Any],
        bucket_unit: str = "patient",
    ) -> None:
        allocation_obj = BucketBudgetAllocation.from_dict(allocations)
        layer_spec = self.hasher.build_layer_spec(
            experiment_id=experiment_id,
            layer_id=layer_id,
            layer_salt=layer_salt,
            slices=[item.to_dict() for item in allocation_obj.slices],
            total_bps=allocation_obj.total_bps,
            bucket_unit=bucket_unit,
        )
        self._layers[layer_id] = _ActiveLayerSlot(
            experiment_id=experiment_id,
            layer_id=layer_id,
            layer_salt=layer_salt,
            baseline_variant=baseline_variant,
            state_version=state_version,
            state=state,
            config_hash=config_hash,
            layer_spec=layer_spec,
            bucket_unit=bucket_unit,
        )

    def sync_from_state_service(self, state_service: RxExpStateService) -> str:
        """Pull all active experiment epochs from WAL store and update active_global_config_hash."""
        self._layers.clear()
        for snap in state_service.list_experiments():
            self._register_layer_snapshot(
                experiment_id=snap.experiment_id,
                layer_id=snap.layer_id,
                layer_salt=snap.layer_salt,
                baseline_variant=snap.baseline_variant,
                state_version=snap.version_num,
                state=snap.state,
                config_hash=snap.config_hash,
                allocations=snap.allocations,
                bucket_unit=snap.bucket_unit,
            )
        self.active_global_config_hash = state_service.get_global_config_hash()
        return self.active_global_config_hash

    def on_config_epoch(self, broadcast: ConfigEpochBroadcast) -> None:
        """Receive live config_hash epoch broadcast from RxExpStateService."""
        self._register_layer_snapshot(
            experiment_id=broadcast.experiment_id,
            layer_id=broadcast.layer_id,
            layer_salt=broadcast.layer_salt,
            baseline_variant=broadcast.baseline_variant,
            state_version=broadcast.state_version,
            state=broadcast.state,
            config_hash=broadcast.config_hash,
            allocations=broadcast.allocations,
            bucket_unit=broadcast.bucket_unit,
        )
        self.active_global_config_hash = broadcast.global_config_hash

    def active_layer_hashes(self) -> dict[str, str]:
        return {layer_id: slot.config_hash for layer_id, slot in sorted(self._layers.items())}

    def route_request(
        self,
        context: PharmacyTrafficContext | dict[str, Any],
        expected_global_config_hash: str | None = None,
    ) -> OrthogonalRoutingVerdict:
        """Route one request across all active orthogonal layers and resolve policy conflicts."""
        ctx = context if isinstance(context, PharmacyTrafficContext) else PharmacyTrafficContext.from_dict(context)
        if not self._layers:
            raise RouterConfigError("No active experiment layers registered in OrthoLayerRouterService")
        if expected_global_config_hash and expected_global_config_hash != self.active_global_config_hash:
            raise RouterConfigError(
                f"Stale global_config_hash '{expected_global_config_hash}' != "
                f"active '{self.active_global_config_hash}'"
            )

        hash_req = TrafficHashRequest(
            request_id=ctx.request_id,
            patient_token=ctx.patient_token,
            pharmacy_id=ctx.pharmacy_id,
        )
        decisions: list[LayerAssignmentDecision] = []
        conflict_trace: list[str] = []

        for layer_id in sorted(self._layers.keys()):
            slot = self._layers[layer_id]
            hashed = self.hasher.assign_single(hash_req, slot.layer_spec)
            final_var, win_rule, overridden, reason, trace = arbitrate_layer_policies(
                layer_id=layer_id,
                context=ctx,
                rules=self._rules,
                hashed_variant=hashed.variant_id,
                baseline_variant=slot.baseline_variant,
            )
            conflict_trace.extend(trace)
            decisions.append(
                summarize_layer_assignment(
                    experiment_id=slot.experiment_id,
                    layer_id=layer_id,
                    state_version=slot.state_version,
                    experiment_state=slot.state,
                    config_hash=slot.config_hash,
                    hashed_slot=hashed.bucket_slot,
                    hashed_variant=hashed.variant_id,
                    final_variant=final_var,
                    winning_rule_id=win_rule,
                    overridden_rule_ids=overridden,
                    override_reason=reason,
                    bucket_unit=slot.bucket_unit,
                )
            )

        return OrthogonalRoutingVerdict(
            request_id=ctx.request_id,
            patient_token=ctx.patient_token,
            global_config_hash=self.active_global_config_hash,
            layer_decisions=tuple(decisions),
            conflict_trace=tuple(conflict_trace),
        )

    def route_batch(
        self,
        contexts: Sequence[PharmacyTrafficContext | dict[str, Any]],
    ) -> list[OrthogonalRoutingVerdict]:
        """Route a batch of requests orthogonally with identical per-request semantics."""
        return [self.route_request(ctx) for ctx in contexts]
