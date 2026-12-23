from __future__ import annotations

from dataclasses import dataclass

from app.kernel.decisions.base import Decision, DecisionBatch


@dataclass(frozen=True, slots=True)
class CompletionInputs:
    planned_question_ids: frozenset[str]
    resolved_question_ids: frozenset[str]
    provenance_rate: float
    unresolved_invalidating_conflicts: int
    unresolved_audit_decisions: int
    duplicate_promotions: int
    accepted_or_reused_canon: bool = False
    rejected_at_verify: bool = False


def decide_question_batch(
    planned_question_ids: frozenset[str],
    resolved_question_ids: frozenset[str],
) -> DecisionBatch:
    decisions = []
    for question_id in sorted(planned_question_ids):
        resolved = question_id in resolved_question_ids
        decisions.append(
            Decision(
                model="question_batch",
                outcome="RESOLVED" if resolved else "UNRESOLVED",
                allowed=resolved,
                reasons=(
                    ("ACCEPTED_EVIDENCE",) if resolved else ("NO_ACCEPTED_EVIDENCE",)
                ),
                subject_id=question_id,
                destination="RESOLVED" if resolved else "GAP",
            )
        )
    unresolved = tuple(item for item in decisions if item.destination == "GAP")
    return DecisionBatch(
        model="question_batch",
        decisions=tuple(decisions),
        outcome="RESOLVED" if not unresolved else "GAP",
        reasons=("QUESTION_SELECTION_COMPLETE",),
    )


def decide_completion(inputs: CompletionInputs) -> Decision:
    reasons: list[str] = []
    if inputs.provenance_rate != 1.0:
        reasons.append("PROVENANCE_BELOW_1.0")
    if inputs.planned_question_ids - inputs.resolved_question_ids:
        reasons.append("PLANNED_QUESTIONS_UNRESOLVED")
    if inputs.unresolved_invalidating_conflicts:
        reasons.append("INVALIDATING_CONFLICTS_OPEN")
    if inputs.unresolved_audit_decisions:
        reasons.append("AUDIT_DECISIONS_UNRESOLVED")
    if inputs.duplicate_promotions:
        reasons.append("DUPLICATE_PROMOTIONS")
    if not inputs.accepted_or_reused_canon:
        reasons.append("NO_ACCEPTED_CANON")
    if inputs.rejected_at_verify:
        reasons.append("REJECTED_AT_VERIFY")
    if reasons:
        return Decision(
            model="completion",
            outcome="PARTIAL",
            allowed=False,
            reasons=tuple(reasons),
            destination="PARTIAL",
        )
    return Decision(
        model="completion",
        outcome="COMPLETE",
        allowed=True,
        reasons=("COMPLETION_POLICY_SATISFIED",),
        destination="COMPLETE",
    )


def resolve_question_ids(
    planned_question_ids: set[str],
    question_fragment_ids: dict[str, list[str]],
    accepted_fragment_ids: set[str],
) -> set[str]:
    return {
        question_id
        for question_id in planned_question_ids
        if set(question_fragment_ids.get(question_id, ())) & accepted_fragment_ids
    }
