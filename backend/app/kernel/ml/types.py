"""Typed inputs and scores for ML decision models."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RerankCandidate:
    candidate_id: str
    text: str


@dataclass(frozen=True, slots=True)
class RerankScore:
    candidate_id: str
    score: float
    rank: int


@dataclass(frozen=True, slots=True)
class Classification:
    label: str
    score: float
    scores: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True, slots=True)
class EntailmentScore:
    label: str
    entailment: float
    contradiction: float
    neutral: float

    @property
    def ambiguous(self) -> bool:
        top = max(self.entailment, self.contradiction, self.neutral)
        return self.label == "NEUTRAL" or top < 0.55
