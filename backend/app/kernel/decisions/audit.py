from __future__ import annotations

from dataclasses import dataclass

from app.kernel.decisions.base import Decision

VERDICT_RANK = {
    "REJECT": 5,
    "CONTRADICTED": 4,
    "NEEDS_EVIDENCE": 3,
    "REVISE": 2,
    "ACCEPT": 1,
}


@dataclass(frozen=True, slots=True)
class AuditAggregationInputs:
    field_verdicts: tuple[str, ...]
    required_field_count: int


def decide_audit_aggregation(inputs: AuditAggregationInputs) -> Decision:
    if inputs.required_field_count <= 0:
        return Decision(
            model="audit_aggregation",
            outcome="INCOMPLETE",
            allowed=False,
            reasons=("NO_MATERIAL_FIELDS",),
        )
    if len(inputs.field_verdicts) != inputs.required_field_count:
        return Decision(
            model="audit_aggregation",
            outcome="INCOMPLETE",
            allowed=False,
            reasons=("MISSING_FIELD_VERDICTS",),
        )
    unknown = tuple(
        verdict for verdict in inputs.field_verdicts if verdict not in VERDICT_RANK
    )
    if unknown:
        return Decision(
            model="audit_aggregation",
            outcome="INCOMPLETE",
            allowed=False,
            reasons=("UNKNOWN_VERDICT",),
        )
    worst = max(inputs.field_verdicts, key=lambda verdict: VERDICT_RANK[verdict])
    if worst == "ACCEPT":
        return Decision(
            model="audit_aggregation",
            outcome="ACCEPT",
            allowed=True,
            reasons=("ALL_FIELDS_ACCEPTED",),
        )
    return Decision(
        model="audit_aggregation",
        outcome=worst,
        allowed=False,
        reasons=(f"FIELD_{worst}",),
    )
