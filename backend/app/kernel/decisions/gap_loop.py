from __future__ import annotations

from dataclasses import dataclass

from app.kernel.decisions.base import Decision, DecisionBatch


@dataclass(frozen=True, slots=True)
class GapLoopInputs:
    outcome: str
    unresolved_question_ids: frozenset[str]
    rejected_at_verify: bool
    loop_count: int
    max_gap_loops: int
    cancelled: bool = False
    budget_exhausted: bool = False
    new_evidence_this_loop: bool = True


def decide_gap_batch(inputs: GapLoopInputs) -> DecisionBatch:
    loop = decide_gap_loop(inputs)
    decisions = [
        Decision(
            model="gap_batch",
            outcome=loop.outcome,
            allowed=loop.allowed,
            reasons=loop.reasons,
            subject_id="run",
            destination=loop.outcome,
        )
    ]
    question_destination = "RETRY" if loop.outcome == "CONTINUE" else "UNKNOWN"
    decisions.extend(
        Decision(
            model="gap_batch",
            outcome=question_destination,
            allowed=loop.outcome == "CONTINUE",
            reasons=loop.reasons,
            subject_id=question_id,
            destination=question_destination,
        )
        for question_id in sorted(inputs.unresolved_question_ids)
    )
    return DecisionBatch(
        model="gap_batch",
        decisions=tuple(decisions),
        outcome=loop.outcome,
        reasons=loop.reasons,
    )


def decide_gap_loop(inputs: GapLoopInputs) -> Decision:
    if inputs.cancelled:
        return Decision(
            model="gap_loop",
            outcome="STOP_CANCELLED",
            allowed=False,
            reasons=("CANCELLED",),
        )
    if inputs.budget_exhausted:
        return Decision(
            model="gap_loop",
            outcome="STOP_PARTIAL",
            allowed=False,
            reasons=("BUDGET_EXHAUSTED",),
        )
    if inputs.outcome == "COMPLETE":
        return Decision(
            model="gap_loop",
            outcome="STOP_COMPLETE",
            allowed=True,
            reasons=("COMPLETION_POLICY_SATISFIED",),
        )
    actionable = bool(inputs.unresolved_question_ids) or inputs.rejected_at_verify
    if inputs.outcome == "PARTIAL" and actionable and not inputs.new_evidence_this_loop:
        return Decision(
            model="gap_loop",
            outcome="RECORD_UNKNOWNS",
            allowed=False,
            reasons=("DIMINISHING_RETURNS",),
        )
    if (
        inputs.outcome == "PARTIAL"
        and actionable
        and inputs.loop_count < inputs.max_gap_loops
    ):
        return Decision(
            model="gap_loop",
            outcome="CONTINUE",
            allowed=True,
            reasons=("ACTIONABLE_GAPS_REMAIN",),
            destination="CONTINUE",
        )
    if actionable:
        return Decision(
            model="gap_loop",
            outcome="RECORD_UNKNOWNS",
            allowed=False,
            reasons=("GAP_LOOP_LIMIT",),
        )
    return Decision(
        model="gap_loop",
        outcome="STOP_PARTIAL",
        allowed=False,
        reasons=("NO_ACTIONABLE_GAPS",),
    )
