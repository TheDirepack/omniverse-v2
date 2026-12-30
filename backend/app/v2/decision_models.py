"""HTTP adapters for local and hosted ML decision models.

Rerank uses cross-encoder `/v1/rerank`. Classification and NLI use encoder
`/v1/classify` or `/v1/score`. Bi-encoder embeddings are only for first-stage
recall. Autoregressive chat completions are never used as decision models.
"""

# Adapter diagnostics stay explicit at the HTTP boundary.
# ruff: noqa: TRY003

from __future__ import annotations

import math
from typing import Any

import httpx

from app.kernel.ml.bands import RERANK_ACCEPT, RERANK_REJECT, DecisionBand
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
_CHAT_PATHS = (
    "/v1/chat/completions",
    "/chat/completions",
    "/api/chat",
    "/v1/completions",
)


class DecisionModelError(RuntimeError):
    pass


def _cosine(
    left: list[float] | tuple[float, ...],
    right: list[float] | tuple[float, ...],
) -> float:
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


def _unwrap_classification_payload(payload: dict[str, Any]) -> dict[str, Any]:
    classifications = payload.get("classifications")
    if isinstance(classifications, list) and classifications:
        first = classifications[0]
        if isinstance(first, dict):
            return first
    data = payload.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return payload


def parse_classification(
    payload: dict[str, Any], labels: tuple[str, ...]
) -> Classification:
    body = _unwrap_classification_payload(payload)
    label = str(
        body.get("label")
        or body.get("prediction")
        or (labels[0] if labels else "")
    )
    raw_scores = body.get("scores") or body.get("labels") or {}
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
    probs = body.get("probs")
    if not scores and isinstance(probs, list) and labels:
        for name, raw in zip(labels, probs, strict=False):
            if isinstance(raw, (int, float)):
                scores.append((name, float(raw)))
    if scores:
        label, score = max(scores, key=lambda item: (item[1], item[0]))
        return Classification(label=label, score=score, scores=tuple(scores))
    try:
        score = float(body.get("score", 0.0))
    except (TypeError, ValueError):
        score = 0.0
    return Classification(label=label, score=score, scores=((label, score),))


def parse_entailment(payload: dict[str, Any]) -> EntailmentScore:
    body = _unwrap_classification_payload(payload)
    raw_scores = body.get("scores") or body.get("labels") or {}
    if isinstance(raw_scores, list):
        raw_scores = {
            str(item.get("label", item.get("name", ""))).upper(): item.get("score")
            for item in raw_scores
            if isinstance(item, dict)
        }
    if not isinstance(raw_scores, dict):
        raw_scores = {}
    mapped = {str(key).upper(): value for key, value in raw_scores.items()}
    probs = body.get("probs")
    if not mapped and isinstance(probs, list) and len(probs) >= 3:
        mapped = {
            "ENTAILMENT": probs[0],
            "CONTRADICTION": probs[1],
            "NEUTRAL": probs[2],
        }
    scores = {}
    for label in _ENTAILMENT_LABELS:
        raw = body.get(label.lower(), mapped.get(label))
        if raw is None:
            raw = payload.get(label.lower())
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise DecisionModelError("missing or invalid entailment score")
        score = float(raw)
        if not math.isfinite(score) or not 0.0 <= score <= 1.0:
            raise DecisionModelError("entailment score outside probability range")
        scores[label] = score
    top = max(scores.values())
    winners = [label for label, score in scores.items() if score == top]
    label = winners[0] if len(winners) == 1 else "NEUTRAL"
    supplied = body.get("label") or body.get("prediction") or payload.get("label")
    if supplied is not None and str(supplied).upper() not in winners:
        raise DecisionModelError("entailment label disagrees with scores")
    return EntailmentScore(
        label, scores["ENTAILMENT"], scores["CONTRADICTION"], scores["NEUTRAL"]
    )


def parse_pair_score(payload: dict[str, Any]) -> float:
    raw = payload.get("score")
    if raw is None:
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            raw = data[0].get("score")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise DecisionModelError("missing or invalid pair score")
    score = float(raw)
    if not math.isfinite(score) or not 0.0 <= score <= 1.0:
        raise DecisionModelError("pair score outside probability range")
    return score


def _entailment_from_payload(payload: dict[str, Any]) -> EntailmentScore:
    try:
        return parse_entailment(payload)
    except DecisionModelError:
        classification = parse_classification(payload, _ENTAILMENT_LABELS)
        mapped = {label.upper(): score for label, score in classification.scores}
        if not all(label in mapped for label in _ENTAILMENT_LABELS):
            raise
        return parse_entailment(
            {
                "label": classification.label,
                "entailment": mapped["ENTAILMENT"],
                "contradiction": mapped["CONTRADICTION"],
                "neutral": mapped["NEUTRAL"],
            }
        )


def entailment_from_consistency(score: float) -> EntailmentScore:
    if score >= RERANK_ACCEPT:
        return EntailmentScore("ENTAILMENT", score, 1.0 - score, 0.0)
    if score <= RERANK_REJECT:
        return EntailmentScore("CONTRADICTION", score, 1.0 - score, 0.0)
    return EntailmentScore("NEUTRAL", score / 2.0, (1.0 - score) / 2.0, 0.5)


def _nli_input(premise: str, hypothesis: str) -> str:
    return f"{premise}</s></s>{hypothesis}"


class _HttpDecisionAdapter:
    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.AsyncClient,
        timeout_seconds: float,
        api_key: str | None = None,
        embed_base_url: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.embed_base_url = (embed_base_url or base_url).rstrip("/")
        self.client = client
        self.timeout_seconds = timeout_seconds
        self.api_key = api_key

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def _post(
        self, path: str, payload: dict[str, Any], *, base_url: str | None = None
    ) -> dict[str, Any]:
        if path in _CHAT_PATHS:
            raise DecisionModelError(
                "chat completions cannot be used as a decision model"
            )
        response = await self.client.post(
            f"{(base_url or self.base_url).rstrip('/')}{path}",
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

    async def _post_first(
        self, paths: tuple[str, ...], payload: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            return await self._post(paths[0], payload)
        except (DecisionModelError, httpx.HTTPError):
            if len(paths) == 1:
                raise
        return await self._post(paths[1], payload)


class LocalDecisionModelAdapter(_HttpDecisionAdapter):
    """vLLM / llama.cpp / Ollama cross-encoder, classifier, NLI, and embed adapter."""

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
        entailment_model: str = "nli",
        api_key: str | None = None,
        embed_base_url: str | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            client=client,
            timeout_seconds=timeout_seconds,
            api_key=api_key,
            embed_base_url=embed_base_url,
        )
        self.runtime = runtime
        self.rerank_model = rerank_model
        self.embed_model = embed_model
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

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        if not texts:
            return ()
        vectors: list[list[float]] = []
        try:
            payload = await self._post(
                "/v1/embeddings",
                {"model": self.embed_model, "input": list(texts)},
                base_url=self.embed_base_url,
            )
            vectors = parse_embedding_vectors(payload)
        except (DecisionModelError, httpx.HTTPError):
            if self.runtime != "ollama":
                raise
        if not vectors:
            payload = await self._post(
                "/api/embed",
                {"model": self.embed_model, "input": list(texts)},
                base_url=self.embed_base_url,
            )
            vectors = parse_embedding_vectors(payload)
        if len(vectors) != len(texts) or any(not vector for vector in vectors):
            raise DecisionModelError("local embedding response was empty")
        return tuple(tuple(vector) for vector in vectors)

    async def recall(
        self,
        query: str,
        candidates: tuple[RerankCandidate, ...],
        *,
        top_k: int = 32,
    ) -> tuple[str, ...]:
        if not candidates:
            return ()
        vectors = await self.embed((query, *[item.text for item in candidates]))
        if len(vectors) != len(candidates) + 1:
            raise DecisionModelError("embedding response size mismatch")
        query_vector = vectors[0]
        ranked = sorted(
            (
                (
                    candidate.candidate_id,
                    _cosine(query_vector, vectors[index + 1]),
                )
                for index, candidate in enumerate(candidates)
            ),
            key=lambda item: (-item[1], item[0]),
        )
        return tuple(candidate_id for candidate_id, _score in ranked[: max(1, top_k)])

    async def classify(
        self,
        text: str,
        labels: tuple[str, ...],
        *,
        context: str = "",
    ) -> Classification:
        query = text if not context else f"{context}\n{text}"
        payload = await self._post_first(
            ("/v1/classify", "/classify"),
            {
                "model": self.classify_model,
                "input": query,
                "labels": list(labels),
            },
        )
        return parse_classification(payload, labels)

    async def score(self, premise: str, hypothesis: str) -> EntailmentScore:
        try:
            payload = await self._post_first(
                ("/v1/classify", "/classify"),
                {
                    "model": self.entailment_model,
                    "input": _nli_input(premise, hypothesis),
                    "labels": list(_ENTAILMENT_LABELS),
                },
            )
            return _entailment_from_payload(payload)
        except (DecisionModelError, httpx.HTTPError):
            payload = await self._post_first(
                ("/v1/score", "/score"),
                {
                    "model": self.entailment_model,
                    "text_1": premise,
                    "text_2": hypothesis,
                },
            )
            return entailment_from_consistency(parse_pair_score(payload))


class HostedDecisionModelAdapter(_HttpDecisionAdapter):
    """Cohere/Jina-compatible hosted rerank, classify, score, and embed adapter."""

    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.AsyncClient,
        api_key: str | None,
        timeout_seconds: float = 15.0,
        rerank_model: str = "rerank-english-v3.0",
        embed_model: str = "embed-english-v3.0",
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
        self.embed_model = embed_model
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

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        if not texts:
            return ()
        try:
            payload = await self._post(
                "/v1/embeddings",
                {"model": self.embed_model, "input": list(texts)},
            )
        except (DecisionModelError, httpx.HTTPError):
            payload = await self._post(
                "/v1/embed",
                {"model": self.embed_model, "texts": list(texts)},
            )
        vectors = parse_embedding_vectors(payload)
        if len(vectors) != len(texts) or any(not vector for vector in vectors):
            raise DecisionModelError("hosted embedding response was empty")
        return tuple(tuple(vector) for vector in vectors)

    async def recall(
        self,
        query: str,
        candidates: tuple[RerankCandidate, ...],
        *,
        top_k: int = 32,
    ) -> tuple[str, ...]:
        if not candidates:
            return ()
        vectors = await self.embed((query, *[item.text for item in candidates]))
        query_vector = vectors[0]
        ranked = sorted(
            (
                (
                    candidate.candidate_id,
                    _cosine(query_vector, vectors[index + 1]),
                )
                for index, candidate in enumerate(candidates)
            ),
            key=lambda item: (-item[1], item[0]),
        )
        return tuple(candidate_id for candidate_id, _score in ranked[: max(1, top_k)])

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
        return parse_classification(payload, labels)

    async def score(self, premise: str, hypothesis: str) -> EntailmentScore:
        try:
            payload = await self._post(
                "/v1/classify",
                {
                    "model": self.entailment_model,
                    "inputs": [_nli_input(premise, hypothesis)],
                    "labels": list(_ENTAILMENT_LABELS),
                },
            )
            return _entailment_from_payload(payload)
        except (DecisionModelError, httpx.HTTPError):
            payload = await self._post(
                "/v1/score",
                {
                    "model": self.entailment_model,
                    "text_1": premise,
                    "text_2": hypothesis,
                },
            )
            return entailment_from_consistency(parse_pair_score(payload))


class FallbackDecisionModels:
    """Live adapters; NLI failures abstain instead of inventing a verdict."""

    def __init__(
        self, primary: DecisionModelPorts, fallback: DecisionModelPorts
    ) -> None:
        self.primary = primary
        self._fallback = fallback
        self.reranker = primary.reranker
        self.classifier = primary.classifier
        self.entailment = _AbstainingEntailment(primary.entailment)
        self.embedder = primary.embedder


class _AbstainingEntailment:
    def __init__(self, primary) -> None:
        self.primary = primary

    async def score(self, premise, hypothesis):
        try:
            return await self.primary.score(premise, hypothesis)
        except (DecisionModelError, httpx.HTTPError, ValueError):
            return EntailmentScore("NEUTRAL", 0.0, 0.0, 1.0)


def build_decision_models(
    config: V2Config, client: httpx.AsyncClient
) -> DecisionModelPorts | FallbackDecisionModels:
    runtime = (config.decision_model_runtime or "stub").casefold()
    if runtime == "stub":
        return stub_decision_models()
    if runtime == "local":
        adapter = LocalDecisionModelAdapter(
            base_url=config.decision_model_base_url,
            client=client,
            timeout_seconds=config.decision_model_timeout_seconds,
            runtime=config.decision_model_local_runtime,
            rerank_model=config.decision_model_rerank_model,
            embed_model=config.decision_model_embed_model,
            classify_model=config.decision_model_classify_model,
            entailment_model=config.decision_model_entailment_model,
            api_key=config.decision_model_api_key,
        )
        return FallbackDecisionModels(
            DecisionModelPorts(adapter, adapter, adapter, adapter),
            stub_decision_models(),
        )
    if runtime == "hosted":
        adapter = HostedDecisionModelAdapter(
            base_url=config.decision_model_base_url,
            client=client,
            api_key=config.decision_model_api_key,
            timeout_seconds=config.decision_model_timeout_seconds,
            rerank_model=config.decision_model_rerank_model,
            embed_model=config.decision_model_embed_model,
            classify_model=config.decision_model_classify_model,
            entailment_model=config.decision_model_entailment_model,
        )
        return FallbackDecisionModels(
            DecisionModelPorts(adapter, adapter, adapter, adapter),
            stub_decision_models(),
        )
    raise ValueError("decision model runtime must be stub, local, or hosted")


SCOPE_LABELS = ("IN_SCOPE", "OUT_OF_SCOPE", "LEAD_ONLY")


async def recall_then_rerank(
    models,
    query: str,
    candidates: tuple[RerankCandidate, ...],
    *,
    top_k: int = 32,
) -> tuple[RerankScore, ...]:
    """Bi-encoder recall, then cross-encoder rerank of the shortlist."""

    if not candidates:
        return ()
    pool = candidates
    embedder = getattr(models, "embedder", None)
    if embedder is not None:
        recalled = await embedder.recall(query, candidates, top_k=top_k)
        recalled_ids = set(recalled)
        shortened = tuple(
            candidate
            for candidate in candidates
            if candidate.candidate_id in recalled_ids
        )
        if shortened:
            pool = shortened
    return await models.reranker.rerank(query, pool)


def keep_ranked(
    candidates: tuple,
    ranked: tuple[RerankScore, ...],
    *,
    id_of,
) -> tuple:
    kept_ids = {
        item.candidate_id for item in ranked if item.band is not DecisionBand.REJECT
    }
    if not kept_ids:
        kept_ids = {item.candidate_id for item in ranked}
    order = {item.candidate_id: item.rank for item in ranked}
    selected = tuple(item for item in candidates if id_of(item) in kept_ids)
    return tuple(
        sorted(
            selected,
            key=lambda item: (order.get(id_of(item), 10_000), id_of(item)),
        )
    )


async def rerank_selected_passages(
    result: DocumentPreprocessResult,
    query: str,
    reranker,
    embedder=None,
) -> DocumentPreprocessResult:
    """Recall, then cross-encoder rerank passages; prefer body text over headings."""

    if not query.strip() or not result.selected_passages or reranker is None:
        return result
    body = tuple(
        passage
        for passage in result.selected_passages
        if passage.kind not in {"title", "heading"}
    )
    pool = body or result.selected_passages
    candidates = tuple(
        RerankCandidate(passage.locator, passage.text) for passage in pool
    )
    if embedder is not None:
        recalled = await embedder.recall(query, candidates)
        recalled_ids = set(recalled)
        shortened = tuple(
            passage for passage in pool if passage.locator in recalled_ids
        )
        if shortened:
            pool = shortened
            candidates = tuple(
                RerankCandidate(passage.locator, passage.text) for passage in pool
            )
    ranked = await reranker.rerank(query, candidates)
    selected = keep_ranked(pool, ranked, id_of=lambda passage: passage.locator)
    if not selected:
        selected = pool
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
    return score.band is DecisionBand.REJECT


def scope_rejected(classification: Classification) -> str | None:
    if classification.band is not DecisionBand.ACCEPT:
        return None
    if classification.label == "OUT_OF_SCOPE":
        return "SCOPE_CLASSIFIER"
    if classification.label == "LEAD_ONLY":
        return "LEAD_ONLY_NOT_EVIDENCE"
    return None
