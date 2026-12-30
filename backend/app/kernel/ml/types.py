"""Typed inputs and scores for ML decision models."""

from __future__ import annotations

from dataclasses import dataclass

from app.kernel.ml.bands import (
    DecisionBand,
    classification_band,
    entailment_band,
    rerank_band,
)


@dataclass(frozen=True, slots=True)
class RerankCandidate:
    candidate_id: str
    text: str


@dataclass(frozen=True, slots=True)
class RerankScore:
    candidate_id: str
    score: float
    rank: int

    @property
    def band(self) -> DecisionBand:
        return rerank_band(self.score)


@dataclass(frozen=True, slots=True)
class Classification:
    label: str
    score: float
    scores: tuple[tuple[str, float], ...] = ()

    @property
    def band(self) -> DecisionBand:
        return classification_band(
            self.scores or ((self.label, self.score),), self.score
        )


@dataclass(frozen=True, slots=True)
class EntailmentScore:
    label: str
    entailment: float
    contradiction: float
    neutral: float

    @property
    def band(self) -> DecisionBand:
        return entailment_band(self.entailment, self.contradiction, self.neutral)

    @property
    def ambiguous(self) -> bool:
        return self.band is DecisionBand.ESCALATE
