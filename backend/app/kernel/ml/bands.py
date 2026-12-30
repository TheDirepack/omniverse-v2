"""Calibrated accept, reject, and escalate bands for ML decision scores."""

from __future__ import annotations

from enum import StrEnum


class DecisionBand(StrEnum):
    ACCEPT = "ACCEPT"
    REJECT = "REJECT"
    ESCALATE = "ESCALATE"


RERANK_ACCEPT = 0.70
RERANK_REJECT = 0.30
CLASSIFY_ACCEPT = 0.70
CLASSIFY_MARGIN = 0.15
ENTAILMENT_ACCEPT = 0.70
CONTRADICTION_ACCEPT = 0.70
ENTAILMENT_REJECT_FLOOR = 0.20


def rerank_band(score: float) -> DecisionBand:
    if score >= RERANK_ACCEPT:
        return DecisionBand.ACCEPT
    if score <= RERANK_REJECT:
        return DecisionBand.REJECT
    return DecisionBand.ESCALATE


def classification_band(
    scores: tuple[tuple[str, float], ...], top_score: float
) -> DecisionBand:
    ordered = sorted((score for _label, score in scores), reverse=True)
    runner_up = ordered[1] if len(ordered) > 1 else 0.0
    if top_score >= CLASSIFY_ACCEPT and (top_score - runner_up) >= CLASSIFY_MARGIN:
        return DecisionBand.ACCEPT
    return DecisionBand.ESCALATE


def entailment_band(
    entailment: float, contradiction: float, neutral: float
) -> DecisionBand:
    if (
        entailment >= ENTAILMENT_ACCEPT
        and contradiction <= ENTAILMENT_REJECT_FLOOR
        and entailment >= contradiction
        and entailment >= neutral
    ):
        return DecisionBand.ACCEPT
    if (
        contradiction >= CONTRADICTION_ACCEPT
        and entailment <= ENTAILMENT_REJECT_FLOOR
        and contradiction >= entailment
        and contradiction >= neutral
    ):
        return DecisionBand.REJECT
    return DecisionBand.ESCALATE
