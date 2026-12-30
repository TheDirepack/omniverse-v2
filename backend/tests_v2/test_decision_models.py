"""Contract and pipeline tests for the 3-way model split."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest

from app.kernel.ml.stub import StubClassifier, StubEntailment, StubReranker
from app.kernel.ml.types import RerankCandidate
from app.kernel.research.kernel import ResearchKernel
from app.kernel.research.ports import (
    AcquiredSource,
    EvidenceFragment,
    PlannedQuestion,
    ResearchBrief,
    ResearchScope,
    SourceCandidate,
)
from app.v2.config import V2Config
from app.v2.decision_models import (
    DecisionModelError,
    HostedDecisionModelAdapter,
    LocalDecisionModelAdapter,
    build_decision_models,
    contradicted,
    parse_entailment,
    rerank_selected_passages,
)
from app.v2.preprocessing import preprocess_document


def test_stub_reranker_classifier_and_entailment_are_deterministic() -> None:
    ranked = StubReranker().rerank(
        "fusion engine output",
        (
            RerankCandidate("body", "The fusion engine produces 40 MW."),
            RerankCandidate("heading", "Cookbook"),
        ),
    )
    assert ranked[0].candidate_id == "body"
    classified = StubClassifier().classify(
        "This claim is from an alternate continuity.",
        ("IN_SCOPE", "OUT_OF_SCOPE", "LEAD_ONLY"),
        context="prime",
    )
    assert classified.label == "OUT_OF_SCOPE"
    entailed = StubEntailment().score(
        "The engine produces 40 MW of output.",
        "The engine produces 40 MW of output.",
    )
    assert entailed.label == "ENTAILMENT"
    assert entailed.band.value == "ACCEPT"
    contradicted_score = StubEntailment().score(
        "The engine does not produce 40 MW of output.",
        "The engine does produce 40 MW of output.",
    )
    assert contradicted(contradicted_score)


@pytest.mark.asyncio
async def test_local_adapter_uses_embeddings_only_for_recall() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        payload = json.loads(request.content.decode())
        assert request.url.path != "/v1/chat/completions"
        if request.url.path == "/v1/embeddings":
            return httpx.Response(404, json={"error": "missing"})
        assert request.url.path == "/api/embed"
        assert payload["model"] == "embed"
        return httpx.Response(
            200,
            json={
                "embeddings": [
                    [1.0, 0.0],
                    [0.9, 0.1],
                    [0.0, 1.0],
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = LocalDecisionModelAdapter(
        base_url="http://127.0.0.1:11434",
        client=client,
        runtime="ollama",
        embed_model="embed",
    )
    recalled = await adapter.recall(
        "old gate",
        (
            RerankCandidate("gate", "Old Gate history"),
            RerankCandidate("cook", "Cookbook"),
        ),
        top_k=1,
    )
    await client.aclose()
    assert calls == ["/v1/embeddings", "/api/embed"]
    assert recalled == ("gate",)


@pytest.mark.asyncio
async def test_local_rerank_does_not_fall_back_to_embeddings() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(404, json={"error": "missing"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = LocalDecisionModelAdapter(
        base_url="http://127.0.0.1:8000",
        client=client,
        runtime="vllm",
    )
    with pytest.raises(DecisionModelError):
        await adapter.rerank(
            "old gate",
            (RerankCandidate("gate", "Old Gate history"),),
        )
    await client.aclose()
    assert calls == ["/v1/rerank"]


@pytest.mark.asyncio
async def test_local_adapter_accepts_vllm_rerank_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/rerank":
            return httpx.Response(404, json={"error": "missing"})
        payload = json.loads(request.content.decode())
        assert payload["model"] == "bge-reranker"
        documents = payload["documents"]
        results = [
            {
                "index": index,
                "relevance_score": 0.91 if "40 MW" in document else 0.12,
            }
            for index, document in enumerate(documents)
        ]
        return httpx.Response(200, json={"results": results})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = LocalDecisionModelAdapter(
        base_url="http://127.0.0.1:8000",
        client=client,
        runtime="vllm",
        rerank_model="bge-reranker",
    )
    ranked = await adapter.rerank(
        "fusion output",
        (
            RerankCandidate("heading", "Fusion Engine"),
            RerankCandidate("body", "The fusion engine produces 40 MW."),
        ),
    )
    await client.aclose()
    assert ranked[0].candidate_id == "body"
    assert ranked[0].band.value == "ACCEPT"
    assert ranked[1].band.value == "REJECT"


@pytest.mark.asyncio
async def test_local_adapter_classifies_and_scores_without_chat() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        payload = json.loads(request.content.decode())
        assert request.url.path != "/v1/chat/completions"
        if request.url.path == "/v1/classify":
            labels = payload["labels"]
            if labels == ["ENTAILMENT", "CONTRADICTION", "NEUTRAL"]:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "label": "ENTAILMENT",
                                "probs": [0.86, 0.05, 0.09],
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "label": "IN_SCOPE",
                    "scores": {"IN_SCOPE": 0.91, "OUT_OF_SCOPE": 0.09},
                },
            )
        return httpx.Response(404, json={"error": "missing"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = LocalDecisionModelAdapter(
        base_url="http://127.0.0.1:8000",
        client=client,
        runtime="vllm",
        classify_model="deberta-nli",
        entailment_model="deberta-nli",
    )
    classified = await adapter.classify(
        "The fusion engine produces 40 MW.",
        ("IN_SCOPE", "OUT_OF_SCOPE"),
    )
    entailed = await adapter.score(
        "The fusion engine produces 40 MW.",
        "The fusion engine produces 40 MW.",
    )
    await client.aclose()
    assert classified.label == "IN_SCOPE"
    assert classified.band.value == "ACCEPT"
    assert entailed.label == "ENTAILMENT"
    assert entailed.band.value == "ACCEPT"
    assert calls == ["/v1/classify", "/v1/classify"]


@pytest.mark.asyncio
async def test_hosted_adapter_posts_cohere_jina_rerank_and_classify() -> None:
    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        calls.append((request.url.path, payload))
        assert request.headers["Authorization"] == "Bearer hosted-key"
        if request.url.path == "/v1/rerank":
            return httpx.Response(
                200,
                json={"results": [{"index": 0, "relevance_score": 0.77}]},
            )
        if request.url.path == "/v1/classify":
            labels = payload.get("labels", [])
            if labels == ["ENTAILMENT", "CONTRADICTION", "NEUTRAL"]:
                return httpx.Response(
                    200,
                    json={
                        "classifications": [
                            {
                                "prediction": "ENTAILMENT",
                                "scores": {
                                    "ENTAILMENT": 0.81,
                                    "CONTRADICTION": 0.07,
                                    "NEUTRAL": 0.12,
                                },
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "classifications": [
                        {
                            "prediction": "IN_SCOPE",
                            "scores": {"IN_SCOPE": 0.8, "OUT_OF_SCOPE": 0.2},
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"error": "missing"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = HostedDecisionModelAdapter(
        base_url="https://api.cohere.com",
        client=client,
        api_key="hosted-key",
        rerank_model="rerank-english-v3.0",
    )
    ranked = await adapter.rerank(
        "old gate",
        (RerankCandidate("gate", "The old gate opened in 1897."),),
    )
    classified = await adapter.classify(
        "The old gate opened in 1897.",
        ("IN_SCOPE", "OUT_OF_SCOPE"),
    )
    entailed = await adapter.score(
        "The old gate opened in 1897.",
        "The old gate opened in 1897.",
    )
    await client.aclose()
    assert ranked[0].score == 0.77
    assert classified.label == "IN_SCOPE"
    assert entailed.label == "ENTAILMENT"
    assert entailed.band.value == "ACCEPT"
    assert [path for path, _payload in calls] == [
        "/v1/rerank",
        "/v1/classify",
        "/v1/classify",
    ]


@pytest.mark.asyncio
async def test_passage_rerank_prefers_body_text_over_headings() -> None:
    document = preprocess_document(
        "# Fusion Engine\n\nIt produces 40 MW of continuous output.",
        "text/plain",
        keywords=("fusion",),
        max_selected_passages=2,
    )
    reranked = await rerank_selected_passages(
        document,
        "fusion engine output",
        StubRerankerAdapter(),
    )
    assert reranked.selected_passages
    assert all(
        passage.kind not in {"title", "heading"}
        for passage in reranked.selected_passages
    )
    assert "40 MW" in reranked.selected_passages[0].text


class StubRerankerAdapter:
    async def rerank(self, query, candidates):
        return StubReranker().rerank(query, candidates)


def test_kernel_filters_classifier_and_nli_before_synthesis() -> None:
    brief = ResearchBrief(
        brief_id="brief-ml",
        scope=ResearchScope(
            world_id="w1",
            subject_ids=("engine",),
            continuity="primary",
            era_or_timepoint="standard",
        ),
        objective="Record evidenced output.",
        wiki_qualified=True,
        wiki_discovery_attempted=True,
        max_gap_loops=0,
    )

    class Ports:
        def inventory(self, brief):
            return ()

        def plan(self, brief, inventory):
            return (
                PlannedQuestion("q-output", "What is the output?", ("engine output",)),
            )

        def pending_wiki_pages(self, brief):
            return 1

        def discover(self, brief, questions):
            return (
                SourceCandidate(
                    "src-1", "https://example.test/engine", "PRIMARY", "manual"
                ),
            )

        def acquire(self, brief, questions, candidates):
            return (
                AcquiredSource(
                    "src-1",
                    "https://example.test/engine",
                    "PRIMARY",
                    "manual",
                    "The engine produces 40 MW. Alternate continuity output is 9 MW.",
                ),
            )

        def extract(self, brief, questions, sources):
            scope = brief.scope
            return (
                EvidenceFragment(
                    "frag-ok",
                    "q-output",
                    "src-1",
                    "The engine produces 40 MW.",
                    "SUPPORTS",
                    scope.world_id,
                    scope.subject_ids,
                    scope.continuity,
                    scope.era_or_timepoint,
                    scope.branch_id,
                    scope.conditions,
                ),
                EvidenceFragment(
                    "frag-scope",
                    "q-output",
                    "src-1",
                    "Alternate continuity output is 9 MW.",
                    "SUPPORTS",
                    scope.world_id,
                    scope.subject_ids,
                    scope.continuity,
                    scope.era_or_timepoint,
                    scope.branch_id,
                    scope.conditions,
                ),
            )

        def synthesize(self, brief, fragments):
            assert tuple(item.fragment_id for item in fragments) == ("frag-ok",)
            return ()

        def audit(self, brief, proposals, fragments):
            return ()

    result = ResearchKernel().run(brief, Ports())
    assert result.outcome == "PARTIAL"
    assert result.canon == ()


def test_default_decision_model_runtime_is_offline_stub(monkeypatch) -> None:
    monkeypatch.delenv("OMNIVERSE_V2_DECISION_MODEL_RUNTIME", raising=False)
    config = V2Config.from_env()
    assert config.decision_model_runtime == "stub"
    models = build_decision_models(config, httpx.AsyncClient())
    assert models.reranker is not None


def test_entailment_without_label_uses_scores() -> None:
    result = parse_entailment(
        {"entailment": 0.05, "contradiction": 0.9, "neutral": 0.05}
    )
    assert contradicted(result)


def test_entailment_tie_abstains() -> None:
    result = parse_entailment(
        {"entailment": 0.5, "contradiction": 0.5, "neutral": 0.0}
    )
    assert result.ambiguous


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"entailment": float("nan"), "contradiction": 0.9, "neutral": 0.1},
        {"entailment": 2.0, "contradiction": 0.0, "neutral": 0.0},
        {
            "label": "ENTAILMENT",
            "entailment": 0.1,
            "contradiction": 0.8,
            "neutral": 0.1,
        },
    ],
)
def test_invalid_entailment_response_is_rejected(payload: dict) -> None:
    with pytest.raises(DecisionModelError):
        parse_entailment(payload)


@pytest.mark.asyncio
async def test_local_nli_uses_separate_model_and_abstains_on_failure() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(503, json={"error": "unavailable"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        config = V2Config.from_env()
        config = replace(
            config,
            decision_model_runtime="local",
            decision_model_entailment_model="dedicated-nli",
        )
        models = build_decision_models(config, client)
        result = await models.entailment.score("The engine runs.", "The engine runs.")
    assert result.ambiguous
    assert result.entailment == 0.0
    assert calls
    assert all(path != "/v1/chat/completions" for path, _payload in calls)
    assert calls[0][0] == "/v1/classify"
    assert calls[0][1]["model"] == "dedicated-nli"
