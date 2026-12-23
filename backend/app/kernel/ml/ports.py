"""Ports for discriminative ML decision models.

These ports score, rerank, classify, and check entailment. They are not
autoregressive generators and they are not deterministic policy rules.
"""

from __future__ import annotations

from typing import Protocol

from app.kernel.ml.types import (
    Classification,
    EntailmentScore,
    RerankCandidate,
    RerankScore,
)


class RerankerPort(Protocol):
    async def rerank(
        self, query: str, candidates: tuple[RerankCandidate, ...]
    ) -> tuple[RerankScore, ...]: ...


class ClassifierPort(Protocol):
    async def classify(
        self,
        text: str,
        labels: tuple[str, ...],
        *,
        context: str = "",
    ) -> Classification: ...


class EntailmentPort(Protocol):
    async def score(self, premise: str, hypothesis: str) -> EntailmentScore: ...


class SyncRerankerPort(Protocol):
    def rerank(
        self, query: str, candidates: tuple[RerankCandidate, ...]
    ) -> tuple[RerankScore, ...]: ...


class SyncClassifierPort(Protocol):
    def classify(
        self,
        text: str,
        labels: tuple[str, ...],
        *,
        context: str = "",
    ) -> Classification: ...


class SyncEntailmentPort(Protocol):
    def score(self, premise: str, hypothesis: str) -> EntailmentScore: ...


class DecisionModelPorts:
    """Async bundle used by the V2 pipeline."""

    def __init__(
        self,
        reranker: RerankerPort,
        classifier: ClassifierPort,
        entailment: EntailmentPort,
    ) -> None:
        self.reranker = reranker
        self.classifier = classifier
        self.entailment = entailment


class SyncDecisionModelPorts:
    """Sync bundle used by the in-memory research kernel."""

    def __init__(
        self,
        reranker: SyncRerankerPort,
        classifier: SyncClassifierPort,
        entailment: SyncEntailmentPort,
    ) -> None:
        self.reranker = reranker
        self.classifier = classifier
        self.entailment = entailment
