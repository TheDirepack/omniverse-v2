from __future__ import annotations

from dataclasses import dataclass

from app.kernel.decisions.base import Decision, DecisionBatch


@dataclass(frozen=True, slots=True)
class GroundingFragment:
    fragment_id: str
    source_id: str
    excerpt: str


@dataclass(frozen=True, slots=True)
class ExcerptGroundingInputs:
    fragments: tuple[GroundingFragment, ...]
    source_bodies: dict[str, str]


def decide_excerpt_grounding(inputs: ExcerptGroundingInputs) -> DecisionBatch:
    decisions = []
    for fragment in inputs.fragments:
        body = inputs.source_bodies.get(fragment.source_id)
        excerpt = fragment.excerpt
        if body is None:
            decisions.append(_ungrounded(fragment.fragment_id, "SOURCE_BODY_MISSING"))
        elif not excerpt.strip():
            decisions.append(_ungrounded(fragment.fragment_id, "EMPTY_EXCERPT"))
        elif excerpt not in body:
            decisions.append(_ungrounded(fragment.fragment_id, "EXCERPT_NOT_IN_SOURCE"))
        else:
            decisions.append(
                Decision(
                    model="excerpt_grounding",
                    outcome="GROUNDED",
                    allowed=True,
                    reasons=("EXCERPT_IN_SOURCE",),
                    subject_id=fragment.fragment_id,
                    destination="KEEP",
                )
            )
    kept = tuple(item for item in decisions if item.destination == "KEEP")
    return DecisionBatch(
        model="excerpt_grounding",
        decisions=tuple(decisions),
        outcome="KEEP" if kept else "REJECT",
        reasons=("EXCERPT_GROUNDING_COMPLETE",),
    )


def _ungrounded(fragment_id: str, reason: str) -> Decision:
    return Decision(
        model="excerpt_grounding",
        outcome="UNGROUNDED",
        allowed=False,
        reasons=(reason,),
        subject_id=fragment_id,
        destination="REJECT",
    )
