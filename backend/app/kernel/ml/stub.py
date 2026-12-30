"""Offline test doubles for ML decision-model ports.

These stand-ins keep `./test.sh` free of model servers. They are not
cross-encoders, NLI verifiers, or production decision models.
"""

from __future__ import annotations

import hashlib
import math
import re

from app.kernel.ml.ports import DecisionModelPorts, SyncDecisionModelPorts
from app.kernel.ml.types import (
    Classification,
    EntailmentScore,
    RerankCandidate,
    RerankScore,
)

_TERM = re.compile(r"[a-z0-9]{3,}")
_NEGATION = re.compile(r"\b(not|never|no|without)\b")


def _terms(value: str) -> set[str]:
    return set(_TERM.findall(value.casefold()))


def overlap_score(query: str, text: str) -> float:
    query_terms = _terms(query)
    if not query_terms:
        return 0.0
    matched = query_terms & _terms(text)
    return len(matched) / len(query_terms)


def _rank(scores: list[tuple[str, float]]) -> tuple[RerankScore, ...]:
    ordered = sorted(scores, key=lambda item: (-item[1], item[0]))
    return tuple(
        RerankScore(candidate_id=candidate_id, score=score, rank=index)
        for index, (candidate_id, score) in enumerate(ordered, 1)
    )


class StubReranker:
    def rerank(
        self, query: str, candidates: tuple[RerankCandidate, ...]
    ) -> tuple[RerankScore, ...]:
        return _rank(
            [
                (candidate.candidate_id, overlap_score(query, candidate.text))
                for candidate in candidates
            ]
        )

    async def arerank(
        self, query: str, candidates: tuple[RerankCandidate, ...]
    ) -> tuple[RerankScore, ...]:
        return self.rerank(query, candidates)


class StubClassifier:
    def classify(
        self,
        text: str,
        labels: tuple[str, ...],
        *,
        context: str = "",
    ) -> Classification:
        folded = f"{text} {context}".casefold()
        chosen = labels[0] if labels else "IN_SCOPE"
        score = 0.51
        if "LEAD_ONLY" in labels and (
            "lead only" in text.casefold() or "search snippet" in text.casefold()
        ):
            chosen = "LEAD_ONLY"
            score = 0.9
        elif "OUT_OF_SCOPE" in labels and (
            "out of scope" in text.casefold()
            or "alternate continuity" in text.casefold()
        ):
            chosen = "OUT_OF_SCOPE"
            score = 0.9
        elif "IN_SCOPE" in labels:
            chosen = "IN_SCOPE"
            score = 0.8 if overlap_score(context, text) or not context else 0.62
        elif labels:
            ranked = sorted(
                (
                    (label, overlap_score(label.replace("_", " "), folded))
                    for label in labels
                ),
                key=lambda item: (-item[1], item[0]),
            )
            chosen, raw = ranked[0]
            score = max(raw, 0.51)
        other = max(0.0, 1.0 - score) / max(1, len(labels) - 1)
        scores = tuple(
            (label, score if label == chosen else other) for label in labels
        )
        return Classification(label=chosen, score=score, scores=scores)

    async def aclassify(
        self,
        text: str,
        labels: tuple[str, ...],
        *,
        context: str = "",
    ) -> Classification:
        return self.classify(text, labels, context=context)


class StubEntailment:
    def score(self, premise: str, hypothesis: str) -> EntailmentScore:
        premise_terms = _terms(premise)
        hypothesis_terms = _terms(hypothesis)
        if not hypothesis_terms:
            return EntailmentScore("NEUTRAL", 0.1, 0.1, 0.8)
        overlap = len(premise_terms & hypothesis_terms) / len(hypothesis_terms)
        premise_neg = bool(_NEGATION.search(premise.casefold()))
        hypothesis_neg = bool(_NEGATION.search(hypothesis.casefold()))
        if overlap >= 0.5 and premise_neg != hypothesis_neg:
            return EntailmentScore("CONTRADICTION", 0.08, 0.84, 0.08)
        if overlap >= 0.6 or hypothesis.casefold() in premise.casefold():
            return EntailmentScore("ENTAILMENT", 0.86, 0.05, 0.09)
        if overlap >= 0.3:
            return EntailmentScore("NEUTRAL", 0.28, 0.12, 0.60)
        return EntailmentScore("NEUTRAL", 0.18, 0.16, 0.66)

    async def ascore(self, premise: str, hypothesis: str) -> EntailmentScore:
        return self.score(premise, hypothesis)


def _hash_vector(text: str, dimensions: int = 32) -> tuple[float, ...]:
    values = [0.0] * dimensions
    for term in _terms(text):
        digest = hashlib.sha256(term.encode()).digest()
        values[digest[0] % dimensions] += 1.0
    return tuple(values)


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / (left_norm * right_norm)


class StubEmbedder:
    """Hashed-term vectors used only as an offline recall double."""

    def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        return tuple(_hash_vector(text) for text in texts)

    def recall(
        self,
        query: str,
        candidates: tuple[RerankCandidate, ...],
        *,
        top_k: int = 32,
    ) -> tuple[str, ...]:
        if not candidates:
            return ()
        query_vector = _hash_vector(query)
        ranked = sorted(
            candidates,
            key=lambda candidate: (
                -_cosine(query_vector, _hash_vector(candidate.text)),
                candidate.candidate_id,
            ),
        )
        return tuple(candidate.candidate_id for candidate in ranked[: max(1, top_k)])


class AsyncStubEmbedder:
    def __init__(self, inner: StubEmbedder | None = None) -> None:
        self._inner = inner or StubEmbedder()

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        return self._inner.embed(texts)

    async def recall(
        self,
        query: str,
        candidates: tuple[RerankCandidate, ...],
        *,
        top_k: int = 32,
    ) -> tuple[str, ...]:
        return self._inner.recall(query, candidates, top_k=top_k)


class AsyncStubReranker:
    def __init__(self, inner: StubReranker | None = None) -> None:
        self._inner = inner or StubReranker()

    async def rerank(
        self, query: str, candidates: tuple[RerankCandidate, ...]
    ) -> tuple[RerankScore, ...]:
        return self._inner.rerank(query, candidates)


class AsyncStubClassifier:
    def __init__(self, inner: StubClassifier | None = None) -> None:
        self._inner = inner or StubClassifier()

    async def classify(
        self,
        text: str,
        labels: tuple[str, ...],
        *,
        context: str = "",
    ) -> Classification:
        return self._inner.classify(text, labels, context=context)


class AsyncStubEntailment:
    def __init__(self, inner: StubEntailment | None = None) -> None:
        self._inner = inner or StubEntailment()

    async def score(self, premise: str, hypothesis: str) -> EntailmentScore:
        return self._inner.score(premise, hypothesis)


def stub_sync_decision_models() -> SyncDecisionModelPorts:
    return SyncDecisionModelPorts(
        StubReranker(), StubClassifier(), StubEntailment(), StubEmbedder()
    )


def stub_decision_models() -> DecisionModelPorts:
    return DecisionModelPorts(
        AsyncStubReranker(),
        AsyncStubClassifier(),
        AsyncStubEntailment(),
        AsyncStubEmbedder(),
    )
