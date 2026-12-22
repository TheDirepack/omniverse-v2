from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Decision:
    """Explicit, testable output of a decision model.

    ``outcome`` is the action or classification. ``allowed`` is true when the
    caller may proceed with that outcome. ``reasons`` are stable codes, never
    free-form model text.
    """

    model: str
    outcome: str
    allowed: bool
    reasons: tuple[str, ...] = ()

    def require(self) -> Decision:
        if not self.allowed:
            raise DecisionRejectedError(self)
        return self


class DecisionRejectedError(ValueError):
    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        codes = ",".join(decision.reasons) or decision.outcome
        super().__init__(f"{decision.model} rejected: {codes}")
