"""Public contracts for orthogonal layer routing and policy conflict resolution."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class RouterConfigError(ValueError):
    """Raised when orthogonal routing rules or layer states are invalid."""


@dataclass(frozen=True, slots=True)
class RoutingPolicyRule:
    """Explicitly prioritized routing policy rule applied over hashed layer buckets."""

    rule_id: str
    priority_rank: int
    specificity_score: int
    layer_id: str
    match_conditions: dict[str, Any]
    action: str
    target_variant: str | None
    exclusion_group: str
    reason: str

    def sort_key(self) -> tuple[int, int, str]:
        return (self.priority_rank, -self.specificity_score, self.rule_id)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RoutingPolicyRule":
        rule_id = str(raw.get("rule_id", "")).strip()
        layer_id = str(raw.get("layer_id", "")).strip()
        action = str(raw.get("action", "")).strip().upper()
        if not rule_id or not layer_id or action not in {"FORCE_VARIANT", "SUPPRESS_LAYER", "ALLOW_EXPERIMENT"}:
            raise RouterConfigError(f"Malformed routing policy rule: {raw}")
        return cls(
            rule_id=rule_id,
            priority_rank=int(raw["priority_rank"]),
            specificity_score=int(raw.get("specificity_score", len(raw.get("match_conditions", {})) * 10)),
            layer_id=layer_id,
            match_conditions=dict(raw.get("match_conditions", {})),
            action=action,
            target_variant=str(raw["target_variant"]) if raw.get("target_variant") else None,
            exclusion_group=str(raw.get("exclusion_group", f"DEFAULT_{layer_id}")),
            reason=str(raw.get("reason", "policy_rule_matched")),
        )


@dataclass(frozen=True, slots=True)
class PharmacyTrafficContext:
    """Pharmacy O2O recommendation request attributes used for bucketing and policy matching."""

    request_id: str
    patient_token: str
    pharmacy_id: str
    drug_category: str
    is_prescription: bool
    requires_cold_chain: bool
    pharmacy_has_thermal_pack: bool
    is_night_order: bool
    medical_insurance_pay: bool
    city_tier: str

    def as_match_map(self) -> dict[str, Any]:
        return {
            "pharmacy_id": self.pharmacy_id,
            "drug_category": self.drug_category,
            "is_prescription": self.is_prescription,
            "requires_cold_chain": self.requires_cold_chain,
            "pharmacy_has_thermal_pack": self.pharmacy_has_thermal_pack,
            "is_night_order": self.is_night_order,
            "medical_insurance_pay": self.medical_insurance_pay,
            "city_tier": self.city_tier,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PharmacyTrafficContext":
        req_id = str(raw.get("request_id", "")).strip()
        token = str(raw.get("patient_token", "")).strip()
        if not req_id or not token:
            raise RouterConfigError("request_id and patient_token are required in PharmacyTrafficContext")
        return cls(
            request_id=req_id,
            patient_token=token,
            pharmacy_id=str(raw.get("pharmacy_id", "phm_default")).strip(),
            drug_category=str(raw.get("drug_category", "general_otc")).strip(),
            is_prescription=bool(raw.get("is_prescription", False)),
            requires_cold_chain=bool(raw.get("requires_cold_chain", False)),
            pharmacy_has_thermal_pack=bool(raw.get("pharmacy_has_thermal_pack", True)),
            is_night_order=bool(raw.get("is_night_order", False)),
            medical_insurance_pay=bool(raw.get("medical_insurance_pay", False)),
            city_tier=str(raw.get("city_tier", "tier1")).strip(),
        )


@dataclass(frozen=True, slots=True)
class LayerAssignmentDecision:
    """Final routing decision for a single orthogonal layer after policy arbitration."""

    experiment_id: str
    layer_id: str
    state_version: int
    experiment_state: str
    config_hash: str
    hashed_slot: int
    hashed_variant: str
    final_variant: str
    winning_rule_id: str | None
    overridden_rule_ids: tuple[str, ...]
    override_reason: str | None
    bucket_unit: str = "patient"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["overridden_rule_ids"] = list(self.overridden_rule_ids)
        return data


@dataclass(frozen=True, slots=True)
class OrthogonalRoutingVerdict:
    """Complete multi-layer orthogonal routing verdict bound to global_config_hash."""

    request_id: str
    patient_token: str
    global_config_hash: str
    layer_decisions: tuple[LayerAssignmentDecision, ...]
    conflict_trace: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "patient_token": self.patient_token,
            "global_config_hash": self.global_config_hash,
            "layer_decisions": [item.to_dict() for item in self.layer_decisions],
            "conflict_trace": list(self.conflict_trace),
        }
