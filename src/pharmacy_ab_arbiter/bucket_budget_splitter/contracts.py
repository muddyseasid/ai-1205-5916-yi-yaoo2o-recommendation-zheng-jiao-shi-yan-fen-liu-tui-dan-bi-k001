"""Public data contracts for 10,000-basis-point traffic slot allocation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

TOTAL_BASIS_POINTS = 10_000


class BudgetConservationError(ValueError):
    """Raised when allocated traffic slots violate strict 10,000-bps conservation."""


@dataclass(frozen=True, slots=True)
class VariantWeightInput:
    """Normalized variant traffic share request before basis-point quantization."""

    variant_id: str
    weight: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "VariantWeightInput":
        variant_id = str(raw.get("variant_id", "")).strip()
        if not variant_id:
            raise BudgetConservationError("variant_id must be a non-empty string")
        try:
            weight = float(raw["weight"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BudgetConservationError(f"Invalid weight for variant '{variant_id}'") from exc
        return cls(variant_id=variant_id, weight=weight)


@dataclass(frozen=True, slots=True)
class VariantBudgetSlice:
    """Contiguous half-open slot interval [start_bps, end_bps) assigned to one variant."""

    variant_id: str
    allocated_bps: int
    start_bps: int
    end_bps: int
    exact_ratio: float
    remainder_bonus: int

    def contains_slot(self, slot: int) -> bool:
        return self.start_bps <= slot < self.end_bps

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "VariantBudgetSlice":
        return cls(
            variant_id=str(raw["variant_id"]),
            allocated_bps=int(raw["allocated_bps"]),
            start_bps=int(raw["start_bps"]),
            end_bps=int(raw["end_bps"]),
            exact_ratio=float(raw["exact_ratio"]),
            remainder_bonus=int(raw.get("remainder_bonus", 0)),
        )


@dataclass(frozen=True, slots=True)
class BucketBudgetAllocation:
    """Complete conservative basis-point partition for an experiment layer."""

    layer_id: str
    total_bps: int
    slices: tuple[VariantBudgetSlice, ...]
    baseline_variant: str
    is_baseline_rollback: bool = False

    def slice_for_variant(self, variant_id: str) -> VariantBudgetSlice | None:
        for item in self.slices:
            if item.variant_id == variant_id:
                return item
        return None

    def variant_for_slot(self, slot: int) -> str:
        if slot < 0 or slot >= self.total_bps:
            raise BudgetConservationError(f"Slot {slot} out of bounds [0, {self.total_bps})")
        for item in self.slices:
            if item.contains_slot(slot):
                return item.variant_id
        raise BudgetConservationError(f"Slot {slot} uncovered in layer '{self.layer_id}'")

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "total_bps": self.total_bps,
            "baseline_variant": self.baseline_variant,
            "is_baseline_rollback": self.is_baseline_rollback,
            "slices": [item.to_dict() for item in self.slices],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BucketBudgetAllocation":
        return cls(
            layer_id=str(raw["layer_id"]),
            total_bps=int(raw.get("total_bps", TOTAL_BASIS_POINTS)),
            slices=tuple(VariantBudgetSlice.from_dict(item) for item in raw["slices"]),
            baseline_variant=str(raw["baseline_variant"]),
            is_baseline_rollback=bool(raw.get("is_baseline_rollback", False)),
        )
