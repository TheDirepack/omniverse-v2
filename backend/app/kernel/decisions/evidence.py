from __future__ import annotations

from dataclasses import dataclass

from app.kernel.decisions.base import Decision, DecisionBatch

QUALIFYING_FIELDS = frozenset({"qualifier", "limitation", "limits", "conditions"})
SUPPORT_ROLES = frozenset({"SUPPORTS", "QUALIFIES"})


@dataclass(frozen=True, slots=True)
class ResearchScopeView:
    world_id: str
    subject_ids: tuple[str, ...]
    continuity: str
    era_or_timepoint: str
    conditions: tuple[str, ...]
    branch_id: str = "main"


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    evidence_id: str
    support_role: str
    world_id: str
    subject_ids: tuple[str, ...]
    continuity: str
    era_or_timepoint: str
    branch_id: str | None
    conditions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EvidenceEligibilityInputs:
    scope: ResearchScopeView
    supporting_ids: tuple[str, ...]
    contradicting_ids: tuple[str, ...]
    evidence: dict[str, EvidenceRecord]
    field_name: str = "field"
    field_value: object = None


@dataclass(frozen=True, slots=True)
class EvidenceRoutingInputs:
    scope: ResearchScopeView
    evidence: tuple[EvidenceRecord, ...]


def decide_evidence_routing(inputs: EvidenceRoutingInputs) -> DecisionBatch:
    decisions = []
    for item in inputs.evidence:
        reasons: list[str] = []
        if item.world_id != inputs.scope.world_id:
            reasons.append("WORLD_OUT_OF_SCOPE")
        if item.continuity != inputs.scope.continuity:
            reasons.append("CONTINUITY_OUT_OF_SCOPE")
        if item.era_or_timepoint != inputs.scope.era_or_timepoint:
            reasons.append("ERA_OUT_OF_SCOPE")
        if item.branch_id != inputs.scope.branch_id:
            reasons.append("BRANCH_OUT_OF_SCOPE")
        if sorted(item.conditions) != sorted(inputs.scope.conditions):
            reasons.append("CONDITIONS_OUT_OF_SCOPE")
        if not set(inputs.scope.subject_ids) & set(item.subject_ids):
            reasons.append("SUBJECT_OUT_OF_SCOPE")
        if reasons:
            destination = "REJECT"
            outcome = "OUT_OF_SCOPE"
            allowed = False
        elif item.support_role == "SUPPORTS":
            destination = "SUPPORT"
            outcome = "SUPPORT"
            allowed = True
            reasons = ["ROLE_SUPPORTS"]
        elif item.support_role == "QUALIFIES":
            destination = "QUALIFY"
            outcome = "QUALIFY"
            allowed = True
            reasons = ["ROLE_QUALIFIES"]
        elif item.support_role == "CONTRADICTS":
            destination = "CONTRADICT"
            outcome = "CONTRADICT"
            allowed = True
            reasons = ["ROLE_CONTRADICTS"]
        else:
            destination = "LEAD"
            outcome = "LEAD_ONLY"
            allowed = False
            reasons = ["ROLE_NOT_EVIDENCE"]
        decisions.append(
            Decision(
                model="evidence_routing",
                outcome=outcome,
                allowed=allowed,
                reasons=tuple(reasons),
                subject_id=item.evidence_id,
                destination=destination,
            )
        )
    return DecisionBatch(
        model="evidence_routing",
        decisions=tuple(decisions),
        outcome="ROUTED",
        reasons=("EVIDENCE_ROUTING_COMPLETE",),
    )


def decide_evidence_eligibility(inputs: EvidenceEligibilityInputs) -> Decision:
    reasons: list[str] = []
    referenced = {*inputs.supporting_ids, *inputs.contradicting_ids}
    unknown = referenced - inputs.evidence.keys()
    if unknown:
        reasons.append("UNKNOWN_EVIDENCE")

    for evidence_id in inputs.supporting_ids:
        item = inputs.evidence.get(evidence_id)
        if item is None:
            continue
        qualifier_field = inputs.field_name in QUALIFYING_FIELDS
        if item.support_role == "QUALIFIES" and not qualifier_field:
            reasons.append("QUALIFIER_MUST_PRESERVE_LIMITATION")
        empty_value = inputs.field_value in (None, "", (), [])
        if item.support_role == "QUALIFIES" and empty_value:
            reasons.append("QUALIFIER_REQUIRES_VALUE")
        if item.support_role not in SUPPORT_ROLES:
            reasons.append("INELIGIBLE_SUPPORT_ROLE")
        if item.world_id != inputs.scope.world_id:
            reasons.append("WORLD_OUT_OF_SCOPE")
        if item.continuity != inputs.scope.continuity:
            reasons.append("CONTINUITY_OUT_OF_SCOPE")
        if item.era_or_timepoint != inputs.scope.era_or_timepoint:
            reasons.append("ERA_OUT_OF_SCOPE")
        if item.branch_id != inputs.scope.branch_id:
            reasons.append("BRANCH_OUT_OF_SCOPE")
        if sorted(item.conditions) != sorted(inputs.scope.conditions):
            reasons.append("CONDITIONS_OUT_OF_SCOPE")
        if not set(inputs.scope.subject_ids) & set(item.subject_ids):
            reasons.append("SUBJECT_OUT_OF_SCOPE")

    for evidence_id in inputs.contradicting_ids:
        item = inputs.evidence.get(evidence_id)
        if item is None:
            continue
        if item.support_role != "CONTRADICTS":
            reasons.append("CONTRADICTION_ROLE_MISMATCH")

    unique = tuple(dict.fromkeys(reasons))
    if unique:
        return Decision(
            model="evidence_eligibility",
            outcome="INELIGIBLE",
            allowed=False,
            reasons=unique,
            destination="REJECT",
        )
    return Decision(
        model="evidence_eligibility",
        outcome="ELIGIBLE",
        allowed=True,
        reasons=("SCOPE_AND_ROLE_MATCH",),
        destination="SUPPORT",
    )
