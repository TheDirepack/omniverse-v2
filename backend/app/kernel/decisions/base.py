from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Decision:
    """One placement produced by a decision model.

    ``subject_id`` names the item being placed. ``destination`` is where that
    item goes in this pass, such as ``CANON``, ``FETCH``, ``TRY``, or ``GAP``.
    ``reasons`` are stable codes, never free-form model text.
    """

    model: str
    outcome: str
    allowed: bool
    reasons: tuple[str, ...] = ()
    subject_id: str = ""
    destination: str = ""

    def require(self) -> Decision:
        if not self.allowed:
            raise DecisionRejectedError(self)
        return self


@dataclass(frozen=True, slots=True)
class DecisionBatch:
    """All placements from one decision-model pass."""

    model: str
    decisions: tuple[Decision, ...]
    outcome: str = ""
    reasons: tuple[str, ...] = ()

    def ids_for(self, destination: str) -> tuple[str, ...]:
        return tuple(
            item.subject_id
            for item in self.decisions
            if item.destination == destination
        )

    def for_destination(self, destination: str) -> tuple[Decision, ...]:
        return tuple(
            item for item in self.decisions if item.destination == destination
        )

    def by_subject(self) -> dict[str, Decision]:
        mapping: dict[str, Decision] = {}
        for item in self.decisions:
            if item.subject_id in mapping:
                raise ValueError("duplicate subject_id")  # noqa: TRY003
            mapping[item.subject_id] = item
        return mapping


class DecisionRejectedError(ValueError):
    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        codes = ",".join(decision.reasons) or decision.outcome
        super().__init__(f"{decision.model} rejected: {codes}")
