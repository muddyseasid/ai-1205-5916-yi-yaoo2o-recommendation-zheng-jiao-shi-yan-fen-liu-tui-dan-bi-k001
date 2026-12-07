"""Order-invariant deterministic policy conflict resolver for orthogonal AB layers."""

from __future__ import annotations

from typing import Any, Sequence

from .contracts import (
    LayerAssignmentDecision,
    PharmacyTrafficContext,
    RouterConfigError,
    RoutingPolicyRule,
)


def canonicalize_rules(rules: Sequence[RoutingPolicyRule]) -> list[RoutingPolicyRule]:
    """Sort policy rules by explicit (priority_rank, -specificity_score, rule_id) order."""
    seen_ids: set[str] = set()
    for rule in rules:
        if rule.rule_id in seen_ids:
            raise RouterConfigError(f"Duplicate rule_id '{rule.rule_id}' in policy set")
        seen_ids.add(rule.rule_id)
    return sorted(rules, key=lambda r: r.sort_key())


def rule_matches_context(rule: RoutingPolicyRule, context: PharmacyTrafficContext) -> bool:
    """Return True iff every condition key/value in rule.match_conditions equals context."""
    ctx_map = context.as_match_map()
    for key, expected in rule.match_conditions.items():
        if key not in ctx_map:
            return False
        if ctx_map[key] != expected:
            return False
    return True


def arbitrate_layer_policies(
    layer_id: str,
    context: PharmacyTrafficContext,
    rules: Sequence[RoutingPolicyRule],
    hashed_variant: str,
    baseline_variant: str,
) -> tuple[str, str | None, tuple[str, ...], str | None, list[str]]:
    """Resolve conflicting rules on a layer deterministically regardless of input order."""
    ordered_rules = canonicalize_rules(rules)
    matched = [
        rule for rule in ordered_rules if rule.layer_id == layer_id and rule_matches_context(rule, context)
    ]
    if not matched:
        return hashed_variant, None, (), None, []

    # Group conflicts by exclusion_group; within each exclusion group, rank-0 rule wins.
    winners_by_group: dict[str, RoutingPolicyRule] = {}
    overridden: list[str] = []
    trace: list[str] = []
    for rule in matched:
        existing = winners_by_group.get(rule.exclusion_group)
        if existing is None:
            winners_by_group[rule.exclusion_group] = rule
        else:
            overridden.append(rule.rule_id)
            trace.append(
                f"layer={layer_id} group={rule.exclusion_group}: "
                f"{existing.rule_id}(prio={existing.priority_rank}) > "
                f"{rule.rule_id}(prio={rule.priority_rank})"
            )

    # Across exclusion groups on the same layer, select highest overall canonical priority.
    ranked_winners = sorted(winners_by_group.values(), key=lambda r: r.sort_key())
    top_rule = ranked_winners[0]
    for extra in ranked_winners[1:]:
        overridden.append(extra.rule_id)
        trace.append(
            f"layer={layer_id} cross-group: "
            f"{top_rule.rule_id}(prio={top_rule.priority_rank}) > "
            f"{extra.rule_id}(prio={extra.priority_rank})"
        )

    final_variant = hashed_variant
    if top_rule.action == "FORCE_VARIANT":
        final_variant = top_rule.target_variant or baseline_variant
    elif top_rule.action == "SUPPRESS_LAYER":
        final_variant = top_rule.target_variant or baseline_variant
    elif top_rule.action == "ALLOW_EXPERIMENT":
        final_variant = hashed_variant

    return (
        final_variant,
        top_rule.rule_id,
        tuple(sorted(overridden)),
        top_rule.reason,
        trace,
    )


def summarize_layer_assignment(
    experiment_id: str,
    layer_id: str,
    state_version: int,
    experiment_state: str,
    config_hash: str,
    hashed_slot: int,
    hashed_variant: str,
    final_variant: str,
    winning_rule_id: str | None,
    overridden_rule_ids: tuple[str, ...],
    override_reason: str | None,
    bucket_unit: str = "patient",
) -> LayerAssignmentDecision:
    """Construct immutable LayerAssignmentDecision record."""
    return LayerAssignmentDecision(
        experiment_id=experiment_id,
        layer_id=layer_id,
        state_version=state_version,
        experiment_state=experiment_state,
        config_hash=config_hash,
        hashed_slot=hashed_slot,
        hashed_variant=hashed_variant,
        final_variant=final_variant,
        winning_rule_id=winning_rule_id,
        overridden_rule_ids=overridden_rule_ids,
        override_reason=override_reason,
        bucket_unit=bucket_unit,
    )
