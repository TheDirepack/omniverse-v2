from __future__ import annotations

from dataclasses import dataclass

from app.kernel.decisions.base import Decision, DecisionBatch
from app.kernel.decisions.evidence import (
    EvidenceEligibilityInputs,
    decide_evidence_eligibility,
)

DEFAULT_ELIGIBLE_SOURCE_CLASSES = frozenset(
    {"PRIMARY", "OFFICIAL", "LICENSED", "SECONDARY", "MIRROR"}
)
DEFAULT_HIGH_IMPACT_MIN_INDEPENDENT = 2


@dataclass(frozen=True, slots=True)
class SourceRef:
    source_id: str
    source_class: str
    lineage_id: str | None = None


@dataclass(frozen=True, slots=True)
class SourcePolicy:
    eligible_classes: frozenset[str] = DEFAULT_ELIGIBLE_SOURCE_CLASSES
    high_impact_min_independent: int = DEFAULT_HIGH_IMPACT_MIN_INDEPENDENT


@dataclass(frozen=True, slots=True)
class PromotionInputs:
    field_name: str
    field_value: object
    audit_verdict: str
    contradicting_ids: tuple[str, ...]
    evidence: EvidenceEligibilityInputs
    sources: tuple[SourceRef, ...]
    high_impact: bool
    policy: SourcePolicy = SourcePolicy()
    proposal_in_target_scope: bool = True
    subject_id: str = ""


def decide_source_policy(
    sources: tuple[SourceRef, ...],
    *,
    high_impact: bool,
    policy: SourcePolicy | None = None,
) -> Decision:
    active = policy or SourcePolicy()
    reasons: list[str] = []
    if not sources:
        reasons.append("NO_SUPPORTING_SOURCES")
    if any(not source.source_id.strip() for source in sources):
        reasons.append("UNRESOLVED_SOURCE")
    ineligible = any(
        source.source_class.upper() not in active.eligible_classes for source in sources
    )
    if ineligible:
        reasons.append("INELIGIBLE_SOURCE_CLASS")
    independent = {source.lineage_id or source.source_id for source in sources}
    if high_impact and len(independent) < active.high_impact_min_independent:
        reasons.append("HIGH_IMPACT_NEEDS_INDEPENDENT_SUPPORT")
    if reasons:
        return Decision(
            model="source_policy",
            outcome="REJECT",
            allowed=False,
            reasons=tuple(reasons),
        )
    return Decision(
        model="source_policy",
        outcome="ACCEPT",
        allowed=True,
        reasons=("SOURCE_POLICY_SATISFIED",),
    )


def decide_promotion_batch(fields: tuple[PromotionInputs, ...]) -> DecisionBatch:
    decisions = []
    for item in fields:
        decision = decide_promotion(item)
        decisions.append(
            Decision(
                model="promotion_batch",
                outcome=decision.outcome,
                allowed=decision.allowed,
                reasons=decision.reasons,
                subject_id=item.subject_id or item.field_name,
                destination="CANON" if decision.allowed else "REJECT",
            )
        )
    promoted = tuple(item for item in decisions if item.destination == "CANON")
    return DecisionBatch(
        model="promotion_batch",
        decisions=tuple(decisions),
        outcome="CANON" if promoted else "REJECT",
        reasons=("PROMOTION_SELECTION_COMPLETE",),
    )


def decide_promotion(inputs: PromotionInputs) -> Decision:
    reasons: list[str] = []
    if not inputs.proposal_in_target_scope:
        reasons.append("PROPOSAL_OUT_OF_SCOPE")
    if inputs.audit_verdict != "ACCEPT":
        reasons.append("AUDIT_NOT_ACCEPTED")
    if inputs.contradicting_ids:
        reasons.append("CONTRADICTING_EVIDENCE_PRESENT")
    eligibility = decide_evidence_eligibility(inputs.evidence)
    if not eligibility.allowed:
        reasons.extend(eligibility.reasons)
    source_policy = decide_source_policy(
        inputs.sources,
        high_impact=inputs.high_impact,
        policy=inputs.policy,
    )
    if not source_policy.allowed:
        reasons.extend(source_policy.reasons)
    unique = tuple(dict.fromkeys(reasons))
    if unique:
        return Decision(
            model="promotion",
            outcome="REJECT",
            allowed=False,
            reasons=unique,
            subject_id=inputs.subject_id or inputs.field_name,
            destination="REJECT",
        )
    return Decision(
        model="promotion",
        outcome="PROMOTE",
        allowed=True,
        reasons=("ACCEPTED_EVIDENCE_BACKED_FIELD",),
        subject_id=inputs.subject_id or inputs.field_name,
        destination="CANON",
    )
