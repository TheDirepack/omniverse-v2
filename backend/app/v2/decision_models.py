"""HTTP adapters for local and hosted ML decision models."""

# Adapter diagnostics stay explicit at the HTTP boundary.
# ruff: noqa: TRY003

from __future__ import annotations

import math
from typing import Any

import httpx

from app.kernel.ml.ports import DecisionModelPorts
from app.kernel.ml.stub import stub_decision_models
from app.kernel.ml.types import (
    Classification,
    EntailmentScore,
    RerankCandidate,
    RerankScore,
)
from app.v2.config import V2Config
from app.v2.preprocessing import DocumentPreprocessResult

_ENTAILMENT_LABELS = ("ENTAILMENT", "CONTRADICTION", "NEUTRAL")


class DecisionModelError(RuntimeError):
    pass


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / (left_norm * right_norm)


def _rank_scores(pairs: list[tuple[str, float]]) -> tuple[RerankScore, ...]:
    ordered = sorted(pairs, key=lambda item: (-item[1], item[0]))
    return tuple(
        RerankScore(candidate_id=candidate_id, score=score, rank=index)
        for index, (candidate_id, score) in enumerate(ordered, 1)
    )


def _as_vector(value: object) -> list[float]:
    if not isinstance(value, list):
        return []
    vector: list[float] = []
    for item in value:
        if not isinstance(item, (int, float)):
            return []
        vector.append(float(item))
    return vector


def parse_rerank_response(
    payload: dict[str, Any], candidates: tuple[RerankCandidate, ...]
) -> tuple[RerankScore, ...]:
    rows = payload.get("results") or payload.get("data") or []
    scores: dict[str, float] = {candidate.candidate_id: 0.0 for candidate in candidates}
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            index = row.get("index")
            raw = row.get("relevance_score", row.get("score", 0.0))
            try:
                score = float(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(index, int) and 0 <= index < len(candidates):
                scores[candidates[index].candidate_id] = score
    return _rank_scores(list(scores.items()))


def parse_embedding_vectors(payload: dict[str, Any]) -> list[list[float]]:
    if isinstance(payload.get("embeddings"), list):
        return [_as_vector(item) for item in payload["embeddings"]]
    data = payload.get("data")
    if isinstance(data, list):
        ordered = sorted(
            (item for item in data if isinstance(item, dict)),
            key=lambda item: int(item.get("index", 0)),
        )
        return [_as_vector(item.get("embedding")) for item in ordered]
    embedding = payload.get("embedding")
    if isinstance(embedding, list) and embedding and isinstance(embedding[0], list):
        return [_as_vector(item) for item in embedding]
    if isinstance(embedding, list):
        return [_as_vector(embedding)]
    return []


def parse_classification(
    payload: dict[str, Any], labels: tuple[str, ...]
) -> Classification:
    label = str(
        payload.get("label")
        or payload.get("prediction")
        or (labels[0] if labels else "")
    )
    raw_scores = payload.get("scores") or payload.get("labels") or {}
    scores: list[tuple[str, float]] = []
    if isinstance(raw_scores, dict):
        for key, value in raw_scores.items():
            if isinstance(value, (int, float)):
                scores.append((str(key), float(value)))
    elif isinstance(raw_scores, list):
        for item in raw_scores:
            if isinstance(item, dict):
                name = str(item.get("label") or item.get("name") or "")
                raw = item.get("score", 0.0)
                if isinstance(raw, (int, float)):
                    scores.append((name, float(raw)))
    if scores:
        label, score = max(scores, key=lambda item: (item[1], item[0]))
        return Classification(label=label, score=score, scores=tuple(scores))
    try:
        score = float(payload.get("score", 0.0))
    except (TypeError, ValueError):
        score = 0.0
    return Classification(label=label, score=score, scores=((label, score),))


def parse_entailment(payload: dict[str, Any]) -> EntailmentScore:
    raw_scores = payload.get("scores") or payload.get("labels") or {}
    if isinstance(raw_scores, list):
        raw_scores = {
            str(item.get("label", item.get("name", ""))).upper(): item.get("score")
            for item in raw_scores
            if isinstance(item, dict)
        }
    if not isinstance(raw_scores, dict):
        raise DecisionModelError("invalid entailment scores")
    mapped = {str(key).upper(): value for key, value in raw_scores.items()}
    scores = {}
    for label in _ENTAILMENT_LABELS:
        raw = payload.get(label.lower(), mapped.get(label))
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise DecisionModelError("missing or invalid entailment score")
        score = float(raw)
        if not math.isfinite(score) or not 0.0 <= score <= 1.0:
            raise DecisionModelError("entailment score outside probability range")
        scores[label] = score
    top = max(scores.values())
    winners = [label for label, score in scores.items() if score == top]
    label = winners[0] if len(winners) == 1 else "NEUTRAL"
    supplied = payload.get("label") or payload.get("prediction")
    if supplied is not None and str(supplied).upper() not in winners:
        raise DecisionModelError("entailment label disagrees with scores")
    return EntailmentScore(
        label, scores["ENTAILMENT"], scores["CONTRADICTION"], scores["NEUTRAL"]
    )


class _HttpDecisionAdapter:
    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.AsyncClient,
        timeout_seconds: float,
        api_key: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = client
        self.timeout_seconds = timeout_seconds
        self.api_key = api_key

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        response = await self.client.post(
            f"{self.base_url}{path}",
            json=payload,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        if response.status_code >= 400:
            raise DecisionModelError(
                f"decision model request failed: {response.status_code}"
            )
        data = response.json()
        if not isinstance(data, dict):
            raise DecisionModelError("decision model response must be an object")
        return data


class LocalDecisionModelAdapter(_HttpDecisionAdapter):
    """Ollama / llama.cpp / vLLM rerank, embed, classify, and entailment adapter."""

    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.AsyncClient,
        timeout_seconds: float = 15.0,
        runtime: str = "ollama",
        rerank_model: str = "rerank",
        embed_model: str = "embed",
        classify_model: str = "classify",
        api_key: str | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            client=client,
            timeout_seconds=timeout_seconds,
            api_key=api_key,
        )
        self.runtime = runtime
        self.rerank_model = rerank_model
        self.embed_model = embed_model
        self.classify_model = classify_model

    async def rerank(
        self, query: str, candidates: tuple[RerankCandidate, ...]
    ) -> tuple[RerankScore, ...]:
        if not candidates:
            return ()
        documents = [candidate.text for candidate in candidates]
        try:
            payload = await self._post(
                "/v1/rerank",
                {
                    "model": self.rerank_model,
                    "query": query,
                    "documents": documents,
                    "top_n": len(candidates),
                },
            )
            return parse_rerank_response(payload, candidates)
        except (DecisionModelError, httpx.HTTPError):
            return await self._rerank_with_embeddings(query, candidates)

    async def _rerank_with_embeddings(
        self, query: str, candidates: tuple[RerankCandidate, ...]
    ) -> tuple[RerankScore, ...]:
        vectors = await self._embed([query, *[item.text for item in candidates]])
        if len(vectors) != len(candidates) + 1:
            raise DecisionModelError("embedding response size mismatch")
        query_vector = vectors[0]
        return _rank_scores(
            [
                (candidate.candidate_id, _cosine(query_vector, vectors[index + 1]))
                for index, candidate in enumerate(candidates)
            ]
        )

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        try:
            payload = await self._post(
                "/v1/embeddings",
                {"model": self.embed_model, "input": texts},
            )
            vectors = parse_embedding_vectors(payload)
            if vectors:
                return vectors
        except (DecisionModelError, httpx.HTTPError):
            if self.runtime != "ollama":
                raise
        payload = await self._post(
            "/api/embed",
            {"model": self.embed_model, "input": texts},
        )
        vectors = parse_embedding_vectors(payload)
        if not vectors:
            raise DecisionModelError("local embedding response was empty")
        return vectors

    async def classify(
        self,
        text: str,
        labels: tuple[str, ...],
        *,
        context: str = "",
    ) -> Classification:
        query = text if not context else f"{context}\n{text}"
        try:
            payload = await self._post(
                "/v1/classify",
                {
                    "model": self.classify_model,
                    "input": query,
                    "labels": list(labels),
                },
            )
            return parse_classification(payload, labels)
        except (DecisionModelError, httpx.HTTPError):
            ranked = await self.rerank(
                query,
                tuple(
                    RerankCandidate(label, label.replace("_", " "))
                    for label in labels
                ),
            )
            scores = tuple((item.candidate_id, item.score) for item in ranked)
            if not scores:
                return Classification(labels[0] if labels else "", 0.0)
            label, score = scores[0]
            return Classification(label=label, score=score, scores=scores)

    async def score(self, premise: str, hypothesis: str) -> EntailmentScore:
        try:
            payload = await self._post(
                "/v1/entailment",
                {
                    "model": self.classify_model,
                    "premise": premise,
                    "hypothesis": hypothesis,
                },
            )
            return parse_entailment(payload)
        except (DecisionModelError, httpx.HTTPError):
            classification = await self.classify(
                f"Premise: {premise}\nHypothesis: {hypothesis}",
                _ENTAILMENT_LABELS,
            )
            mapped = dict(classification.scores)
            return EntailmentScore(
                classification.label
                if classification.label in _ENTAILMENT_LABELS
                else "NEUTRAL",
                mapped.get("ENTAILMENT", 0.0),
                mapped.get("CONTRADICTION", 0.0),
                mapped.get("NEUTRAL", 0.0),
            )


class HostedDecisionModelAdapter(_HttpDecisionAdapter):
    """Cohere/Jina-compatible hosted rerank and classify adapter."""

    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.AsyncClient,
        api_key: str | None,
        timeout_seconds: float = 15.0,
        rerank_model: str = "rerank-english-v3.0",
        classify_model: str = "classify",
        entailment_model: str = "nli",
    ) -> None:
        super().__init__(
            base_url=base_url,
            client=client,
            timeout_seconds=timeout_seconds,
            api_key=api_key,
        )
        self.rerank_model = rerank_model
        self.classify_model = classify_model
        self.entailment_model = entailment_model

    async def rerank(
        self, query: str, candidates: tuple[RerankCandidate, ...]
    ) -> tuple[RerankScore, ...]:
        if not candidates:
            return ()
        payload = await self._post(
            "/v1/rerank",
            {
                "model": self.rerank_model,
                "query": query,
                "documents": [candidate.text for candidate in candidates],
                "top_n": len(candidates),
            },
        )
        return parse_rerank_response(payload, candidates)

    async def classify(
        self,
        text: str,
        labels: tuple[str, ...],
        *,
        context: str = "",
    ) -> Classification:
        payload = await self._post(
            "/v1/classify",
            {
                "model": self.classify_model,
                "inputs": [text if not context else f"{context}\n{text}"],
                "labels": list(labels),
            },
        )
        classifications = payload.get("classifications")
        if isinstance(classifications, list) and classifications:
            first = classifications[0]
            if isinstance(first, dict):
                return parse_classification(first, labels)
        return parse_classification(payload, labels)

    async def score(self, premise: str, hypothesis: str) -> EntailmentScore:
        try:
            payload = await self._post(
                "/v1/entailment",
                {
                    "model": self.entailment_model,
                    "premise": premise,
                    "hypothesis": hypothesis,
                },
            )
            return parse_entailment(payload)
        except (DecisionModelError, httpx.HTTPError):
            classification = await self.classify(
                hypothesis,
                _ENTAILMENT_LABELS,
                context=premise,
            )
            mapped = {label.upper(): score for label, score in classification.scores}
            label = classification.label.upper()
            return EntailmentScore(
                label if label in _ENTAILMENT_LABELS else "NEUTRAL",
                mapped.get("ENTAILMENT", 0.0),
                mapped.get("CONTRADICTION", 0.0),
                mapped.get("NEUTRAL", 0.0),
            )


class FallbackDecisionModels:
    """Use the configured adapter, then the offline stub if the adapter fails."""

    def __init__(
        self, primary: DecisionModelPorts, fallback: DecisionModelPorts
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.reranker = _FallbackReranker(primary.reranker, fallback.reranker)
        self.classifier = _FallbackClassifier(primary.classifier, fallback.classifier)
        self.entailment = _FallbackEntailment(primary.entailment, fallback.entailment)


class _FallbackReranker:
    def __init__(self, primary, fallback) -> None:
        self.primary = primary
        self.fallback = fallback

    async def rerank(self, query, candidates):
        try:
            return await self.primary.rerank(query, candidates)
        except Exception:
            return await self.fallback.rerank(query, candidates)


class _FallbackClassifier:
    def __init__(self, primary, fallback) -> None:
        self.primary = primary
        self.fallback = fallback

    async def classify(self, text, labels, *, context=""):
        try:
            return await self.primary.classify(text, labels, context=context)
        except Exception:
            return await self.fallback.classify(text, labels, context=context)


class _FallbackEntailment:
    def __init__(self, primary, fallback) -> None:
        self.primary = primary
        self.fallback = fallback

    async def score(self, premise, hypothesis):
        try:
            return await self.primary.score(premise, hypothesis)
        except Exception:
            return await self.fallback.score(premise, hypothesis)


def build_decision_models(
    config: V2Config, client: httpx.AsyncClient
) -> DecisionModelPorts | FallbackDecisionModels:
    runtime = (config.decision_model_runtime or "stub").casefold()
    stub = stub_decision_models()
    if runtime == "stub":
        return stub
    if runtime == "local":
        adapter = LocalDecisionModelAdapter(
            base_url=config.decision_model_base_url,
            client=client,
            timeout_seconds=config.decision_model_timeout_seconds,
            runtime=config.decision_model_local_runtime,
            rerank_model=config.decision_model_rerank_model,
            embed_model=config.decision_model_embed_model,
            classify_model=config.decision_model_classify_model,
            api_key=config.decision_model_api_key,
        )
        return FallbackDecisionModels(
            DecisionModelPorts(adapter, adapter, adapter), stub
        )
    if runtime == "hosted":
        adapter = HostedDecisionModelAdapter(
            base_url=config.decision_model_base_url,
            client=client,
            api_key=config.decision_model_api_key,
            timeout_seconds=config.decision_model_timeout_seconds,
            rerank_model=config.decision_model_rerank_model,
            classify_model=config.decision_model_classify_model,
            entailment_model=config.decision_model_entailment_model,
        )
        return FallbackDecisionModels(
            DecisionModelPorts(adapter, adapter, adapter), stub
        )
    raise ValueError("decision model runtime must be stub, local, or hosted")


SCOPE_LABELS = ("IN_SCOPE", "OUT_OF_SCOPE", "LEAD_ONLY")
CONTRADICTION_THRESHOLD = 0.55


async def rerank_selected_passages(
    result: DocumentPreprocessResult,
    query: str,
    reranker,
) -> DocumentPreprocessResult:
    """Rerank selected passages and prefer body text over headings."""

    if not query.strip() or not result.selected_passages or reranker is None:
        return result
    body = tuple(
        passage
        for passage in result.selected_passages
        if passage.kind not in {"title", "heading"}
    )
    pool = body or result.selected_passages
    ranked = await reranker.rerank(
        query,
        tuple(RerankCandidate(passage.locator, passage.text) for passage in pool),
    )
    order = {item.candidate_id: item.rank for item in ranked}
    selected = tuple(
        sorted(
            pool,
            key=lambda passage: (
                order.get(passage.locator, 10_000),
                passage.passage_index,
            ),
        )
    )
    return DocumentPreprocessResult(
        result.cleaned_text,
        result.sections,
        result.passages,
        selected,
        result.targeting_status,
        result.transform_version,
        result.transform_hash,
    )


async def classify_scope(text: str, context: str, classifier) -> Classification:
    return await classifier.classify(text, SCOPE_LABELS, context=context)


async def score_entailment(
    premise: str, hypothesis: str, entailment
) -> EntailmentScore:
    return await entailment.score(premise, hypothesis)


def contradicted(score: EntailmentScore) -> bool:
    return (
        score.label == "CONTRADICTION"
        and score.contradiction >= CONTRADICTION_THRESHOLD
    )
