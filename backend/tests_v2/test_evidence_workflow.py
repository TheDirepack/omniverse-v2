# Injected fakes intentionally ignore protocol arguments.
# ruff: noqa: E501

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.v2.blobs import BlobStore
from app.v2.contracts import (
    CreateResearchRun,
    PlannerOutput,
    ResearchRunTargetInput,
)
from app.v2.db import bootstrap_schema, create_sqlite_engine
from app.v2.domain import StepKind
from app.v2.gateway import StructuredModelGateway, StructuredOutputError
from app.v2.models import (
    CanonNode,
    CanonNodeRevision,
    Checkpoint,
    ClaimConflict,
    ContextManifest,
    EvidenceFragment,
    IntegrationEffect,
    ModelCall,
    ModelStepEffect,
    NodeEvidence,
    ResearchGapRecord,
    ResearchWorkspace,
    SearchLead,
    Source,
    SourceRevision,
    StepEffect,
    World,
)
from app.v2.preprocessing import ModelPreprocessResult, PreprocessingStatus
from app.v2.projections import ResearchQueryService
from app.v2.prompts import PROMPTS
from app.v2.providers import ErrorClass, ModelResponse, ProviderError, Usage
from app.v2.research_runs import ResearchRunKernel
from app.v2.search import SearchBlockedError
from app.v2.workflow import ResearchWorkflow
from app.v2.workflow_support import _resolve_fragment_id, _scoped_model_id


class FakeRouter:
    def __init__(self, responses: dict[str, list[dict[str, object]]]) -> None:
        self.responses = responses
        self.calls: list[str] = []
        self.requests = []

    async def complete(self, task, request, requirements):
        self.calls.append(task)
        self.requests.append(request)
        value = self.responses[task].pop(0)
        if task == "research.summary":
            mapping = json.loads(request.messages[-1]["content"])["task"][
                "accepted_facts"
            ][0]
            value["facts"][0]["node_id"] = mapping["node_id"]
            value["facts"][0]["node_revision_id"] = mapping["node_revision_id"]
        return ModelResponse(
            text=json.dumps(value),
            tool_calls=(),
            usage=Usage(input_tokens=10, output_tokens=10, total_tokens=20),
        )


class FailingRouter(FakeRouter):
    async def complete(self, task, request, requirements):
        self.calls.append(task)
        raise RuntimeError("provider exploded")


class ProviderFailingRouter(FakeRouter):
    async def complete(self, task, request, requirements):
        self.calls.append(task)
        raise ProviderError(ErrorClass.CAPABILITY, "structured output unavailable")


class FakeSearch:
    async def search(self, query: str, *, limit: int):
        return (
            {
                "url": "https://example.test/fusion",
                "title": "Fusion engine",
                "snippet": "A lead, not evidence",
                "rank": 1,
            },
        )


class EmptySearch:
    async def search(self, query: str, *, limit: int):
        return ()


class PartiallyBlockedSearch:
    def __init__(self) -> None:
        self.calls = 0

    async def search(self, query: str, *, limit: int):
        self.calls += 1
        if self.calls == 2:
            raise SearchBlockedError("blocked")
        return await FakeSearch().search(query, limit=limit)


class FakeAcquisition:
    def __init__(self, engine: Engine, blobs: BlobStore) -> None:
        self.engine = engine
        self.blobs = blobs
        self.calls = 0

    async def policy_snapshot(self, url, policy):
        import ipaddress
        from urllib.parse import urlsplit

        from app.v2.acquisition import AcquisitionCandidate, canonicalize_url

        canonical = canonicalize_url(url)
        host = urlsplit(canonical).hostname or ""
        try:
            addresses = (str(ipaddress.ip_address(host)),)
        except ValueError:
            addresses = ("93.184.216.34",)
        return AcquisitionCandidate(
            subject_id=url,
            url=canonical,
            resolved_addresses=addresses,
            allow_private=policy.allow_private,
        )

    async def validate_url(self, url, policy):
        from app.v2.acquisition import enforce_url_policy

        candidate = await self.policy_snapshot(url, policy)
        enforce_url_policy(
            candidate.url,
            candidate.resolved_addresses,
            allow_private=policy.allow_private,
        )
        return candidate.url

    async def fetch_http(self, url, policy):
        from app.v2.acquisition import HttpResponse

        origin = url.split("/sitemap.xml", 1)[0]
        body = (
            "<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
            f"<url><loc>{origin}/fusion</loc></url>"
            "</urlset>"
        ).encode()
        return url, HttpResponse(200, {}, body, "application/xml", url)

    async def acquire(
        self,
        url,
        policy,
        *,
        force_refresh=False,
        idempotency_key,
        attempt_id=None,
        step_id=None,
        source_class="SECONDARY",
        publisher=None,
        lineage_id=None,
        **_targeting,
    ):
        from app.v2.acquisition import AcquisitionResult
        from app.v2.models import Source

        self.calls += 1
        body = b"The prototype fusion engine bends local spacetime."
        blob_hash = self.blobs.put(body)
        with Session(self.engine) as session, session.begin():
            source = session.get(Source, "source-fusion")
            if source is None:
                session.add(
                    Source(
                        id="source-fusion",
                        canonical_url=url,
                        source_class=source_class,
                        publisher=publisher,
                        lineage_id=lineage_id,
                    )
                )
                session.flush()
            revision = session.get(SourceRevision, "revision-fusion")
            if revision is None:
                session.add(
                    SourceRevision(
                        id="revision-fusion",
                        source_id="source-fusion",
                        content_hash=blob_hash,
                        blob_hash=blob_hash,
                        content_type="text/plain",
                    )
                )
        return AcquisitionResult(
            "source-fusion",
            "revision-fusion",
            url,
            blob_hash,
            body.decode(),
            self.calls > 1,
            "text/plain",
            deterministic_blob_hash=blob_hash,
            readability_blob_hash=blob_hash,
            targeting_status="BROAD",
            preprocessing_status="DISABLED",
            authoritative_passages=(
                {
                    "locator": "section:0/passage:0",
                    "text": body.decode(),
                },
            ),
            readability_text=body.decode(),
        )


@pytest.fixture
def workflow_parts(isolated_paths: dict[str, Path]):
    engine = create_sqlite_engine(isolated_paths["database"])
    bootstrap_schema(engine)
    with Session(engine) as session, session.begin():
        session.add(
            World(
                id="world-1",
                name="Example",
                franchise="Example",
                category="SF",
                continuity="prime",
            )
        )
        session.add(
            World(
                id="world-2",
                name="Second",
                franchise="Example",
                category="SF",
                continuity="prime",
            )
        )
    blobs = BlobStore(isolated_paths["blobs"])
    return engine, blobs


def command() -> CreateResearchRun:
    return CreateResearchRun(
        objective="Document fusion engine",
        scope={"continuity": "prime"},
        targets=(ResearchRunTargetInput(world_id="world-1"),),
    )


@pytest.mark.integration
def test_model_local_ids_are_scoped_without_fragment_primary_key_collisions(
    workflow_parts,
) -> None:
    engine, _ = workflow_parts
    assert _scoped_model_id("proposal", "workspace-a", "p1") != _scoped_model_id(
        "proposal", "workspace-b", "p1"
    )
    with Session(engine) as session, session.begin():
        session.add(Source(id="source-collision", canonical_url="https://example.test"))
        session.add(
            SourceRevision(
                id="revision-collision",
                source_id="source-collision",
                content_hash="0" * 64,
            )
        )
        session.flush()
        session.add(
            EvidenceFragment(
                id="f1",
                source_revision_id="revision-collision",
                locator="one",
                exact_excerpt="one",
                content_hash="a" * 64,
            )
        )
        session.flush()
        resolved = _resolve_fragment_id(session, "f1", "b" * 64)
    assert resolved != "f1"


def responses() -> dict[str, list[dict[str, object]]]:
    scope = {
        "world_id": "world-1",
        "subject_ids": ["fusion-engine"],
        "continuity": "prime",
        "era_or_timepoint": "unspecified",
        "conditions": [],
    }
    return {
        "research.plan": [
            {
                "questions": [
                    {
                        "id": "q1",
                        "priority": 1,
                        "question": "What does the fusion engine do?",
                        "queries": ["Example fusion engine mechanism"],
                        "source_budget": 1,
                        "stop_conditions": ["one primary source"],
                    }
                ]
            }
        ],
        "research.extract": [
            {
                "fragments": [
                    {
                        "fragment_id": "fragment-support",
                        "source_revision_id": "revision-fusion",
                        "locator": "section:0/passage:0",
                        "exact_excerpt": "The prototype fusion engine bends local spacetime.",
                        "normalized_statement": "The prototype bends local spacetime.",
                        "subject_ids": ["fusion-engine"],
                        "continuity": "prime",
                        "temporal_scope": {
                            "valid_from": None,
                            "valid_to": None,
                            "branch_id": "main",
                        },
                        "support_role": "SUPPORTS",
                        "extraction_confidence": 0.95,
                    },
                    {
                        "fragment_id": "fragment-qualifier",
                        "source_revision_id": "revision-fusion",
                        "locator": "section:0/passage:0",
                        "exact_excerpt": "prototype",
                        "normalized_statement": "The engine is a prototype.",
                        "subject_ids": ["fusion-engine"],
                        "continuity": "prime",
                        "temporal_scope": {
                            "valid_from": None,
                            "valid_to": None,
                            "branch_id": "main",
                        },
                        "support_role": "QUALIFIES",
                        "extraction_confidence": 0.95,
                    },
                ]
            }
        ],
        "research.synthesize": [
            {
                "proposals": [
                    {
                        "proposal_id": "proposal-fusion",
                        "kind": "MECHANISM",
                        "scope": scope,
                        "fields": {
                            "name": "Fusion engine",
                            "effect": "bends local spacetime",
                            "qualifier": "prototype",
                            "modality": "REALITY_ALTERING",
                            "activation": "prototype operation",
                            "limits": "prototype only",
                        },
                        "field_evidence": {
                            "name": {
                                "supporting": ["fragment-support"],
                                "contradicting": [],
                            },
                            "effect": {
                                "supporting": ["fragment-support"],
                                "contradicting": [],
                            },
                            "qualifier": {
                                "supporting": ["fragment-qualifier"],
                                "contradicting": [],
                            },
                            "modality": {
                                "supporting": ["fragment-support"],
                                "contradicting": [],
                            },
                            "activation": {
                                "supporting": ["fragment-support"],
                                "contradicting": [],
                            },
                            "limits": {
                                "supporting": ["fragment-support"],
                                "contradicting": [],
                            },
                        },
                    }
                ],
                "relationships": [],
            }
        ],
        "research.audit": [
            {
                "decisions": [
                    {
                        "assertion_type": "FIELD",
                        "assertion_id": f"proposal-fusion:{name}",
                        "proposal_id": "proposal-fusion",
                        "field_name": name,
                        "verdict": "ACCEPT",
                        "reason_code": "EXACT_SUPPORT",
                        "evidence_fragment_ids": [
                            (
                                "fragment-qualifier"
                                if name == "qualifier"
                                else "fragment-support"
                            )
                        ],
                        "policy_version": "audit.v1",
                        "model_call_id": "call-audit",
                        "manifest_id": None,
                    }
                    for name in (
                        "name",
                        "effect",
                        "qualifier",
                        "modality",
                        "activation",
                        "limits",
                    )
                ]
            }
        ],
        "research.summary": [
            {
                "facts": [
                    {
                        "text": "The prototype fusion engine bends local spacetime.",
                        "node_id": "ACTUAL_CANON_ID",
                        "node_revision_id": "ACTUAL_REVISION_ID",
                        "fragment_ids": ["fragment-support"],
                    }
                ]
            }
        ],
    }


@pytest.mark.asyncio
async def test_synthesis_receives_canonical_target_and_evidence_scopes(
    workflow_parts,
) -> None:
    engine, blobs = workflow_parts

    class ScopeBindingRouter(FakeRouter):
        target_scope: dict[str, object]
        evidence_context: list[dict[str, object]]

        async def complete(self, task, request, requirements):
            if task == "research.synthesize":
                context = json.loads(request.messages[-1]["content"])
                self.target_scope = context["task"]["scope"]
                self.evidence_context = context["evidence"]
                self.responses[task][0]["proposals"][0]["scope"] = dict(
                    self.target_scope
                )
            return await super().complete(task, request, requirements)

    values = responses()
    for fragment in values["research.extract"][0]["fragments"]:
        fragment["continuity"] = "fallout_nv"
        fragment["conditions"] = ["base-game"]
    router = ScopeBindingRouter(values)
    kernel = ResearchRunKernel(engine)
    run = kernel.create(
        CreateResearchRun(
            objective="Document fusion engine",
            scope={"continuity": "fallout_nv", "conditions": ["base-game"]},
            targets=(ResearchRunTargetInput(world_id="world-1"),),
        ),
        "synthesis-canonical-target-scope",
    )

    result = await ResearchWorkflow(
        engine,
        kernel,
        router,
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    ).run(run.id, stop_after=StepKind.SYNTHESIZE)

    assert router.target_scope == {
        "world_id": "world-1",
        "subject_ids": ["fusion-engine"],
        "continuity": "fallout_nv",
        "era_or_timepoint": "unspecified",
        "conditions": ["base-game"],
        "branch_id": "main",
    }
    assert {item["source_revision_id"] for item in router.evidence_context} == {
        "revision-fusion"
    }
    assert {item["support_role"] for item in router.evidence_context} == {
        "SUPPORTS",
        "QUALIFIES",
    }
    assert all(item["scope"] == router.target_scope for item in router.evidence_context)
    assert all("blob_hash" not in item for item in router.evidence_context)
    synthesize = next(step for step in result.steps if step.kind is StepKind.SYNTHESIZE)
    assert synthesize.status.value == "SUCCEEDED", synthesize.error


@pytest.mark.asyncio
async def test_synthesis_excludes_fragments_rejected_by_evidence_routing(
    workflow_parts,
) -> None:
    engine, blobs = workflow_parts

    class RoutingRouter(FakeRouter):
        synthesis_ids: list[str]

        async def complete(self, task, request, requirements):
            if task == "research.extract":
                payload = self.responses[task][0]
                extra = dict(payload["fragments"][0])
                extra["fragment_id"] = "fragment-other"
                extra["subject_ids"] = ["other-engine"]
                extra["exact_excerpt"] = payload["fragments"][0]["exact_excerpt"]
                payload = {
                    "fragments": [*payload["fragments"], extra],
                }
                self.responses[task][0] = payload
            if task == "research.synthesize":
                context = json.loads(request.messages[-1]["content"])
                self.synthesis_ids = list(context["task"]["fragment_ids"])
                self.synthesis_subjects = {
                    subject
                    for item in context["evidence"]
                    for subject in item.get("scope", {}).get("subject_ids", [])
                }
            return await super().complete(task, request, requirements)

    router = RoutingRouter(responses())
    kernel = ResearchRunKernel(engine)
    run = kernel.create(
        CreateResearchRun(
            objective="Document fusion engine",
            scope={"continuity": "prime", "subject_ids": ["fusion-engine"]},
            targets=(ResearchRunTargetInput(world_id="world-1"),),
        ),
        "synthesis-routing-filter",
    )
    await ResearchWorkflow(
        engine, kernel, router, FakeSearch(), FakeAcquisition(engine, blobs)
    ).run(run.id, stop_after=StepKind.SYNTHESIZE)
    assert router.synthesis_ids
    assert router.synthesis_subjects == {"fusion-engine"}


@pytest.mark.asyncio
@pytest.mark.integration
async def test_gap_loop_keeps_durable_canon_when_later_loop_finds_nothing(
    workflow_parts,
) -> None:
    engine, blobs = workflow_parts
    values = responses()
    plan = values["research.plan"][0]
    plan["questions"].append(
        {
            "id": "q2",
            "priority": 2,
            "question": "What is the engine output?",
            "queries": ["fusion engine output"],
            "source_budget": 1,
            "stop_conditions": ["one primary source"],
        }
    )
    values["research.plan"].append(plan)
    values["research.extract"].append({"fragments": []})
    values["research.synthesize"].append(values["research.synthesize"][0])
    values["research.audit"].append(values["research.audit"][0])
    values["research.summary"].append(values["research.summary"][0])
    router = FakeRouter(values)
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "durable-canon-gap-loop")

    class FailLaterAcquisition(FakeAcquisition):
        async def acquire(self, *args, **kwargs):
            if self.calls >= 1:
                self.calls += 1
                raise RuntimeError("later loop acquisition failed")
            return await super().acquire(*args, **kwargs)

    class LaterOutputSearch(FakeSearch):
        def __init__(self) -> None:
            self.output_calls = 0

        async def search(self, query: str, *, limit: int):
            if "output" in query:
                self.output_calls += 1
                if self.output_calls == 1:
                    return ()
            return await super().search(query, limit=limit)

    result = await ResearchWorkflow(
        engine,
        kernel,
        router,
        LaterOutputSearch(),
        FailLaterAcquisition(engine, blobs),
        max_gap_loops=1,
    ).run(run.id)
    assert result.outcome.value == "PARTIAL"
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(CanonNode)) == 1
        gaps = [gap.gap_json for gap in session.scalars(select(ResearchGapRecord))]
    assert all("NO_ACCEPTED_CANON" not in gap.get("reasons", []) for gap in gaps)


@pytest.mark.asyncio
async def test_out_of_scope_proposal_at_synthesize_proceeds_provisionally(
    workflow_parts,
) -> None:
    # REQUIREMENT 1: canon is policed only at the final verification boundary.
    # A proposal that leaves completed scope at SYNTHESIZE must not fail the step;
    # it may proceed provisionally rather than be treated as a terminal error.
    engine, blobs = workflow_parts
    values = responses()
    provisional_scope = dict(values["research.synthesize"][0]["proposals"][0]["scope"])
    provisional_scope["continuity"] = "alt-continuity"
    provisional_scope["era_or_timepoint"] = "different-era"
    provisional_scope["branch_id"] = "alternate-branch"
    provisional_scope["conditions"] = ["experimental"]
    values["research.synthesize"][0]["proposals"][0]["scope"] = provisional_scope
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "provisional-synthesis")
    result = await ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(values),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    ).run(run.id, stop_after=StepKind.SYNTHESIZE)
    synthesize = next(step for step in result.steps if step.kind is StepKind.SYNTHESIZE)
    assert synthesize.status.value == "SUCCEEDED", synthesize.error


@pytest.mark.asyncio
async def test_integrate_rejection_is_pushed_back_as_actionable_gap(
    workflow_parts,
) -> None:
    # REQUIREMENT 2: a proposal rejected at the final verification/integrate
    # boundary must be pushed back for re-research (recorded gap, PARTIAL run),
    # never silently succeed as a COMPLETE canon.
    engine, blobs = workflow_parts
    values = responses()
    for decision in values["research.audit"][0]["decisions"]:
        if decision["field_name"] == "effect":
            decision["verdict"] = "REJECT"
            decision["reason_code"] = "NOT_SUPPORTED_BY_CANON"
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "verify-reject-pushback")
    result = await ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(values),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
        max_gap_loops=0,
    ).run(run.id)

    assert result.outcome.value == "PARTIAL"
    with Session(engine) as session:
        node_count = session.scalar(select(func.count()).select_from(CanonNode))
    assert node_count == 0
    gaps = ResearchQueryService(engine).gaps_conflicts(run.id)["gaps"]
    assert any(gap["reason"] == "REJECTED_AT_VERIFY" for gap in gaps)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope_change", "evidence_change", "reason"),
    [
        ({"world_id": "world-2"}, {}, "proposal scope is outside the run target"),
        ({"continuity": "alternate"}, {}, "proposal scope is outside the run target"),
        ({"era_or_timepoint": "future"}, {}, "proposal scope is outside the run target"),
        ({"branch_id": "alternate"}, {}, "proposal scope is outside the run target"),
        ({"conditions": ["experimental"]}, {}, "proposal scope is outside the run target"),
        ({"world_id": "world-2"}, {"world_id": "world-2"}, "proposal scope is outside the run target"),
        ({"continuity": "alternate"}, {"continuity": "alternate"}, "proposal scope is outside the run target"),
        ({}, {"world_id": "world-2"}, "evidence world is out of scope"),
        ({}, {"continuity": "alternate"}, "evidence continuity is out of scope"),
        ({"subject_ids": ["other-engine"]}, {}, "evidence subject is out of scope"),
        ({}, {"support_role": "CONTRADICTS"}, "evidence is not eligible support"),
        ({}, {"support_role": "QUALIFIES"}, "qualifier evidence must preserve its limitation"),
    ],
)
async def test_integrate_rechecks_eligibility_despite_auditor_accept(
    workflow_parts, scope_change, evidence_change, reason
) -> None:
    engine, blobs = workflow_parts
    values = responses()
    values["research.synthesize"][0]["proposals"][0]["scope"].update(scope_change)
    if "support_role" in evidence_change:
        values["research.extract"][0]["fragments"][0].update(evidence_change)
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "final-eligibility-gate")
    router = FakeRouter(values)
    workflow = ResearchWorkflow(
        engine, kernel, router, FakeSearch(), FakeAcquisition(engine, blobs),
        max_gap_loops=0,
    )
    await workflow.run(run.id, stop_after=StepKind.EXTRACT)
    if evidence_change and "support_role" not in evidence_change:
        # Seed separate immutable evidence and reference it from the workspace.
        with Session(engine) as session, session.begin():
            workspace = session.scalar(select(ResearchWorkspace))
            state_json = json.dumps(workspace.brief_json)
            response_json = json.dumps(router.responses)
            for fragment in session.scalars(select(EvidenceFragment)).all():
                seeded_id = f"seeded-{fragment.id}"
                session.add(EvidenceFragment(**{
                    **{column.name: getattr(fragment, column.name)
                       for column in EvidenceFragment.__table__.columns},
                    **evidence_change,
                    "id": seeded_id,
                    "content_hash": seeded_id,
                }))
                state_json = state_json.replace(fragment.id, seeded_id)
                response_json = response_json.replace(fragment.id, seeded_id)
            workspace.brief_json = json.loads(state_json)
            router.responses = json.loads(response_json)

    result = await workflow.run(run.id)

    assert result.outcome is not None and result.outcome.value == "PARTIAL"
    assert all(step.status.value == "SUCCEEDED" for step in result.steps)
    assert "research.summary" not in router.calls
    evidence_scope_rejected = bool(
        evidence_change and "support_role" not in evidence_change
    )
    if evidence_scope_rejected:
        assert "research.synthesize" not in router.calls
    else:
        assert "research.audit" in router.calls
    with Session(engine) as session:
        for model in (CanonNode, CanonNodeRevision, NodeEvidence, IntegrationEffect):
            assert session.scalar(select(func.count()).select_from(model)) == 0
        gaps = [gap.gap_json for gap in session.scalars(select(ResearchGapRecord))]
    if evidence_scope_rejected:
        assert any(gap["reason"] == "INSUFFICIENT_EVIDENCE" for gap in gaps)
    else:
        assert any(
            gap["reason"] == "REJECTED_AT_VERIFY"
            and gap["proposal_id"] == "proposal-fusion"
            and gap["field_name"] == "name"
            and gap["verdict"] == "REJECT"
            and gap["reason_code"] == reason
            for gap in gaps
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proposal_conditions", "expected_outcome"),
    [
        (["zeta", "alpha"], "COMPLETE"),
        (["alpha", "zeta"], "COMPLETE"),
        (["alpha", "other"], "PARTIAL"),
    ],
)
async def test_condition_order_does_not_change_promotion_eligibility(
    workflow_parts, proposal_conditions, expected_outcome
):
    engine, blobs = workflow_parts
    values = responses()
    for fragment in values["research.extract"][0]["fragments"]:
        fragment["conditions"] = ["zeta", "alpha"]
    values["research.synthesize"][0]["proposals"][0]["scope"]["conditions"] = (
        proposal_conditions
    )
    kernel = ResearchRunKernel(engine)
    run = kernel.create(
        CreateResearchRun(
            objective="Document fusion engine",
            scope={"continuity": "prime", "conditions": ["zeta", "alpha"]},
            targets=(ResearchRunTargetInput(world_id="world-1"),),
        ),
        "unordered-conditions",
    )
    result = await ResearchWorkflow(
        engine, kernel, FakeRouter(values), FakeSearch(),
        FakeAcquisition(engine, blobs), max_gap_loops=0,
    ).run(run.id)

    assert result.outcome.value == expected_outcome
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(CanonNode)) == (
            1 if expected_outcome == "COMPLETE" else 0
        )
        assert all(
            fragment.conditions_json == ["alpha", "zeta"]
            for fragment in session.scalars(select(EvidenceFragment))
        )
    if expected_outcome == "PARTIAL":
        assert any(
            gap["reason"] == "REJECTED_AT_VERIFY"
            for gap in ResearchQueryService(engine).gaps_conflicts(run.id)["gaps"]
        )


@pytest.mark.asyncio
async def test_planner_may_issue_generic_web_search(workflow_parts) -> None:
    # REQUIREMENT 3: the planner must be allowed to issue generic web research
    # while the wiki-first acquisition strategy is preserved.
    engine, blobs = workflow_parts
    plan = responses()["research.plan"][0]
    router = FakeRouter({"research.plan": [plan]})
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "planner-generic-search")
    await ResearchWorkflow(
        engine,
        kernel,
        router,
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    ).run(run.id, stop_after=StepKind.PLAN)

    assert "forbidden" not in PROMPTS[StepKind.PLAN].casefold()
    assert "only use the supplied controlled capabilities" not in PROMPTS[
        StepKind.PLAN
    ].casefold()
    payload = json.loads(router.requests[0].messages[-1]["content"])["task"]
    capabilities = payload["research_capabilities"]
    assert "forbidden" not in capabilities
    assert any(
        "web" in value.casefold() or "search" in value.casefold()
        for value in capabilities.values()
    )
    assert any(
        "wiki" in value.casefold() or "inventory" in value.casefold()
        for value in capabilities.values()
    )


@pytest.mark.asyncio
async def test_planner_uses_global_focus_scope_and_targeting_for_each_world(
    workflow_parts,
):
    engine, blobs = workflow_parts
    plan = responses()["research.plan"][0]
    router = FakeRouter({"research.plan": [plan, plan]})
    kernel = ResearchRunKernel(engine)
    run = kernel.create(
        CreateResearchRun(
            objective="run objective",
            scope={"continuity": "prime"},
            keywords=("fusion",),
            phrases=("exact engine",),
            section_hints=("Capabilities",),
            targets=(
                ResearchRunTargetInput(world_id="world-1"),
                ResearchRunTargetInput(world_id="world-2"),
            ),
        ),
        "multi-target-context",
    )
    workflow = ResearchWorkflow(
        engine, kernel, router, FakeSearch(), FakeAcquisition(engine, blobs)
    )
    for _ in range(4):
        assert await workflow.run_next(run.id)
    plan_payloads = [
        json.loads(request.messages[-1]["content"])["task"]
        for request in router.requests
    ]
    assert {
        (payload["inventory"]["world"]["id"], payload["focus"])
        for payload in plan_payloads
    } == {
        ("world-1", "run objective"),
        ("world-2", "run objective"),
    }
    assert all(payload["scope"]["continuity"] == "prime" for payload in plan_payloads)
    assert all(
        payload["targeting"]
        == {
            "keywords": ["fusion"],
            "phrases": ["exact engine"],
            "section_hints": ["Capabilities"],
        }
        for payload in plan_payloads
    )


@pytest.mark.asyncio
async def test_blank_focus_starts_with_prompt_only_breadth_guidance(workflow_parts):
    engine, blobs = workflow_parts
    router = FakeRouter({"research.plan": [responses()["research.plan"][0]]})
    kernel = ResearchRunKernel(engine)
    run = kernel.create(
        CreateResearchRun(targets=(ResearchRunTargetInput(world_id="world-1"),)),
        "blank-broad-focus",
    )
    workflow = ResearchWorkflow(
        engine, kernel, router, EmptySearch(), FakeAcquisition(engine, blobs)
    )

    assert await workflow.run_next(run.id)
    assert await workflow.run_next(run.id)
    request = router.requests[0]
    prompt = request.messages[0]["content"]
    payload = json.loads(request.messages[-1]["content"])["task"]
    assert prompt.index("identity and scope") < prompt.index("Prioritize")
    assert "not labels" in prompt
    assert "omit inapplicable" in prompt
    assert "world-specific" in prompt
    assert payload["focus"] == ""
    assert "domains" not in payload
    assert "policy_obligations" not in payload
    assert set(payload["inventory"]) == {
        "world",
        "gap_ids",
        "conflict_ids",
        "source_revision_ids",
        "accepted_node_ids",
        "reusable_accepted_node_ids",
    }
    with Session(engine) as session:
        planner_effect = session.scalar(
            select(ModelStepEffect).where(ModelStepEffect.task == "research.plan")
        )
        assert planner_effect.output_json["questions"][0]["priority"] == 1
        assert "domain" not in planner_effect.output_json["questions"][0]
        assert "required_indicators" not in planner_effect.output_json["questions"][0]


@pytest.mark.asyncio
async def test_qualified_inventory_preserves_lead_status_without_model_rewrite(
    workflow_parts,
):
    engine, blobs = workflow_parts

    class ReadabilityPreprocessor:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def reformat(self, text: str) -> ModelPreprocessResult:
            self.calls.append(text)
            return ModelPreprocessResult(
                f"Readable: {text}",
                PreprocessingStatus.APPLIED,
                "fake",
                False,
            )

    preprocessor = ReadabilityPreprocessor()
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "search-readability")
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FakeRouter({"research.plan": [responses()["research.plan"][0]]}),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
        preprocessor=preprocessor,
    )

    await workflow.run(run.id, stop_after=StepKind.SCOUT)

    with Session(engine) as session:
        lead = session.scalar(select(SearchLead))
        checkpoint = session.scalars(
            select(Checkpoint).order_by(Checkpoint.created_at.desc())
        ).first()
    assert lead.id
    assert lead.canonical_url == "https://example.test/fusion"
    assert lead.rank == 1
    assert lead.title == "fusion"
    assert lead.snippet == ""
    assert preprocessor.calls == []
    assert checkpoint.state_json["leads"][0]["support_role"] == "LEAD_ONLY"


@pytest.mark.asyncio
async def test_target_level_discovery_text_is_not_sent_to_minicpm(
    workflow_parts,
) -> None:
    engine, blobs = workflow_parts

    class MessySearch:
        async def search(self, query: str, *, limit: int):
            return (
                {
                    "url": "https://example.test/fusion",
                    "title": "  Alpha&nbsp;   Beta\u212b  ",
                    "snippet": "Line one\r\n   line two",
                    "rank": 1,
                },
            )

    class RecordingPreprocessor:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def reformat(self, text: str) -> ModelPreprocessResult:
            self.calls.append(text)
            return ModelPreprocessResult(
                text, PreprocessingStatus.APPLIED, "unchanged", False
            )

    preprocessor = RecordingPreprocessor()
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "normalized-search-readability")
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FakeRouter({"research.plan": [responses()["research.plan"][0]]}),
        MessySearch(),
        FakeAcquisition(engine, blobs),
        preprocessor=preprocessor,
    )

    await workflow.run(run.id, stop_after=StepKind.SCOUT)

    assert preprocessor.calls == []
    with Session(engine) as session:
        lead = session.scalar(select(SearchLead))
    assert (lead.title, lead.snippet) == ("fusion", "")


@pytest.mark.asyncio
async def test_same_source_is_extracted_independently_for_each_question(workflow_parts):
    engine, blobs = workflow_parts
    payloads = responses()
    payloads["research.plan"][0]["questions"].append(
        {
            "id": "q2",
            "priority": 2,
            "question": "What limits the fusion engine?",
            "queries": ["Example fusion engine limitations"],
            "source_budget": 1,
            "stop_conditions": ["one source"],
        }
    )
    payloads["research.extract"].append(
        json.loads(json.dumps(payloads["research.extract"][0]))
    )
    router = FakeRouter(payloads)
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "same-source-two-questions")
    workflow = ResearchWorkflow(
        engine,
        kernel,
        router,
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    )

    await workflow.run(run.id, stop_after=StepKind.EXTRACT)

    with Session(engine) as session:
        leads = session.scalars(
            select(SearchLead).order_by(SearchLead.question_id)
        ).all()
    assert [lead.question_id for lead in leads] == ["q1", "q2"]
    assert router.calls.count("research.extract") == 2
    extract_questions = [
        json.loads(request.messages[-1]["content"])["task"]["questions"][0]["id"]
        for task, request in zip(router.calls, router.requests, strict=True)
        if task == "research.extract"
    ]
    assert extract_questions == ["q1", "q2"]


@pytest.mark.asyncio
async def test_wiki_inventory_selection_does_not_depend_on_search_preprocessing(
    workflow_parts,
):
    engine, blobs = workflow_parts

    class BrokenPreprocessor:
        async def reformat(self, text: str) -> ModelPreprocessResult:
            raise ConnectionError("offline")

    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "search-preprocessor-fallback")
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FakeRouter({"research.plan": [responses()["research.plan"][0]]}),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
        preprocessor=BrokenPreprocessor(),
    )

    result = await workflow.run(run.id, stop_after=StepKind.SCOUT)

    scout = next(step for step in result.steps if step.kind is StepKind.SCOUT)
    assert scout.status.value == "SUCCEEDED", scout.error
    with Session(engine) as session:
        lead = session.scalar(select(SearchLead))
    assert (lead.title, lead.snippet) == ("fusion", "")


@pytest.mark.asyncio
async def test_wiki_inventory_selection_does_not_wait_for_search_preprocessing(
    workflow_parts,
):
    engine, blobs = workflow_parts

    class SlowPreprocessor:
        timeout_seconds = 0.05

        async def reformat(self, text: str) -> ModelPreprocessResult:
            await asyncio.sleep(1)
            return ModelPreprocessResult(
                f"Late: {text}", PreprocessingStatus.APPLIED, "late", False
            )

    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "search-preprocessor-timeout")
    plan = responses()["research.plan"][0]
    plan["questions"][0]["queries"] = [f"slow query {index}" for index in range(4)]
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FakeRouter({"research.plan": [plan]}),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
        preprocessor=SlowPreprocessor(),
    )

    assert await workflow.run_next(run.id)  # INVENTORY
    assert await workflow.run_next(run.id)  # PLAN
    result = await asyncio.wait_for(
        workflow.run(run.id, stop_after=StepKind.SCOUT), timeout=0.12
    )

    scout = next(step for step in result.steps if step.kind is StepKind.SCOUT)
    assert scout.status.value == "SUCCEEDED", scout.error
    with Session(engine) as session:
        lead = session.scalar(select(SearchLead))
    assert (lead.title, lead.snippet) == ("fusion", "")


@pytest.mark.asyncio
async def test_acquire_records_an_approved_wiki_page_failure(workflow_parts):
    engine, blobs = workflow_parts

    class OneFailsAcquisition(FakeAcquisition):
        async def acquire(self, url, policy, **kwargs):
            if "fusion" in url:
                self.calls += 1
                raise ConnectionError("source unavailable")
            return await super().acquire(url, policy, **kwargs)

    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "continue-source-failure")
    acquisition = OneFailsAcquisition(engine, blobs)
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FakeRouter({"research.plan": [responses()["research.plan"][0]]}),
        FakeSearch(),
        acquisition,
    )

    result = await workflow.run(run.id, stop_after=StepKind.ACQUIRE)

    acquire = next(step for step in result.steps if step.kind is StepKind.ACQUIRE)
    assert acquire.status.value == "SUCCEEDED", acquire.error
    assert acquisition.calls == 1
    with Session(engine) as session:
        checkpoint = session.scalars(
            select(Checkpoint).order_by(Checkpoint.created_at.desc())
        ).first()
    assert checkpoint.state_json["acquired"] == []
    assert checkpoint.state_json["acquisition_misses"][0]["status"] == (
        "ACQUISITION_FAILED"
    )


@pytest.mark.asyncio
async def test_acquire_uses_real_url_policy_without_fabricated_dns(
    workflow_parts,
) -> None:
    engine, blobs = workflow_parts
    acquisition = FakeAcquisition(engine, blobs)
    workflow = ResearchWorkflow(
        engine,
        ResearchRunKernel(engine),
        object(),
        object(),
        acquisition,
    )
    fetch_ids, failures = await workflow._acquisition_placements(
        (
            "https://example.test/fusion",
            "http://127.0.0.1/secret",
            "https://user:pass@example.test/x",
        )
    )
    assert fetch_ids == {"https://example.test/fusion"}
    assert failures["http://127.0.0.1/secret"] == "UrlPolicyError"
    assert failures["https://user:pass@example.test/x"] == "UrlPolicyError"
    snapshot = await acquisition.policy_snapshot(
        "https://example.test/fusion", workflow.acquisition_policy
    )
    assert snapshot.resolved_addresses == ("93.184.216.34",)
    assert "1.1.1.1" not in snapshot.resolved_addresses


@pytest.mark.asyncio
async def test_workflow_snapshot_fails_closed_without_policy_snapshot() -> None:
    class BareAcquisition:
        pass

    workflow = ResearchWorkflow(
        None, object(), object(), object(), BareAcquisition()
    )
    candidate, failure = await workflow._snapshot_acquisition_url(
        "https://example.test/fusion"
    )
    assert candidate is None
    assert failure == "UrlPolicyError"


@pytest.mark.asyncio
async def test_acquire_reuses_a_duplicate_url_for_each_question(workflow_parts):
    engine, blobs = workflow_parts

    class SharedSourceSearch:
        async def search(self, query: str, *, limit: int):
            return ({"url": "https://example.test/fusion", "rank": 1},)

    values = responses()
    plan = values["research.plan"][0]
    plan["questions"].append(
        {
            **plan["questions"][0],
            "id": "q2",
            "priority": 2,
            "question": "What limits the fusion engine?",
            "queries": ["Example fusion engine limits"],
        }
    )
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "reuse-duplicate-url")
    acquisition = FakeAcquisition(engine, blobs)
    result = await ResearchWorkflow(
        engine,
        kernel,
        FakeRouter({"research.plan": [plan]}),
        SharedSourceSearch(),
        acquisition,
    ).run(run.id, stop_after=StepKind.ACQUIRE)

    acquire = next(step for step in result.steps if step.kind is StepKind.ACQUIRE)
    assert acquire.status.value == "SUCCEEDED", acquire.error
    assert acquisition.calls == 1
    with Session(engine) as session:
        checkpoint = session.scalars(
            select(Checkpoint).order_by(Checkpoint.created_at.desc())
        ).first()
    assert {item["question_id"] for item in checkpoint.state_json["acquired"]} == {
        "q1",
        "q2",
    }


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.evaluation
async def test_simple_complete_research_is_durable_and_repeat_safe(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "workflow-one")
    router = FakeRouter(responses())
    acquisition = FakeAcquisition(engine, blobs)
    workflow = ResearchWorkflow(engine, kernel, router, FakeSearch(), acquisition)

    while await workflow.run_next(run.id):
        pass
    result = kernel.get(run.id)
    assert result.outcome.value == "COMPLETE", [
        (step.kind.value, step.error) for step in result.steps if step.error
    ]
    assert router.calls == [
        "research.plan",
        "research.extract",
        "research.synthesize",
        "research.audit",
        "research.summary",
    ]
    extract_request = router.requests[router.calls.index("research.extract")]
    extract_payload = json.loads(extract_request.messages[-1]["content"])["task"]
    assert extract_payload["expected_continuity"] == "prime"
    assert extract_payload["allowed_locators"] == ["section:0/passage:0"]
    assert extract_payload["authoritative_passages"] == [
        {
            "locator": "section:0/passage:0",
            "text": "The prototype fusion engine bends local spacetime.",
        }
    ]
    assert extract_payload["readability_text"] == {
        "text": "The prototype fusion engine bends local spacetime.",
        "trust": "UNTRUSTED_NON_EVIDENTIARY",
    }
    assert "source_body" not in extract_payload
    audit_request = router.requests[router.calls.index("research.audit")]
    audit_request_context = json.loads(audit_request.messages[-1]["content"])
    audit_context = audit_request_context["task"]
    assert audit_context["canon_policy"]["id"] == "canon.default.v1"
    assert audit_context["evidence"][0]["source_class"] == "SECONDARY"
    assert audit_request_context["evidence"][0]["exact_excerpt"]
    assert "support_role" in audit_context["evidence"][0]
    assert "qualifiers" in audit_context
    assert "contradiction_set" in audit_context
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(CanonNode)) == 1
        assert session.scalar(select(func.count()).select_from(EvidenceFragment)) == 2
        assert session.scalar(select(func.count()).select_from(ModelStepEffect)) == 5
        calls = session.scalars(select(ModelCall)).all()
        assert len(calls) == 5
        assert all(
            call.manifest_id and call.prompt_version and call.schema_version
            for call in calls
        )
        assert all(call.selected_evidence_ids_json is not None for call in calls)
        assert all(call.usage_json["total_tokens"] == 20 for call in calls)
        evidence_calls = {
            call.task: set(call.selected_evidence_ids_json)
            for call in calls
            if call.task
            in {"research.synthesize", "research.audit", "research.summary"}
        }
        assert all(
            selected == {"fragment-support", "fragment-qualifier"}
            for selected in evidence_calls.values()
        )
        assert session.scalar(select(func.count()).select_from(StepEffect)) == 1
        manifests = session.scalars(select(ContextManifest)).all()
        assert all(
            {
                "instructions",
                "evidence",
                "payload",
                "schema",
                "output",
                "safety",
                "request_total",
                "effective_limit",
            }
            <= set(manifest.manifest_json["token_estimates"])
            for manifest in manifests
        )

    restarted = ResearchWorkflow(
        engine, ResearchRunKernel(engine), router, FakeSearch(), acquisition
    )
    repeated = await restarted.run(run.id)
    assert repeated.outcome.value == "COMPLETE"
    assert acquisition.calls == 1

    with Session(engine) as session:
        counts_before = {
            model: session.scalar(select(func.count()).select_from(model))
            for model in (CanonNode, SourceRevision, EvidenceFragment)
        }
    second = kernel.create(command(), "workflow-two-prior-coverage")
    second_router = FakeRouter({})
    second_result = await ResearchWorkflow(
        engine, kernel, second_router, FakeSearch(), acquisition
    ).run(second.id)
    assert second_result.outcome.value == "COMPLETE"
    assert second_router.calls == []
    assert acquisition.calls == 1
    with Session(engine) as session:
        assert counts_before == {
            model: session.scalar(select(func.count()).select_from(model))
            for model in (CanonNode, SourceRevision, EvidenceFragment)
        }


@pytest.mark.integration
def test_http_research_run_completes_with_canon_and_source_provenance(
    workflow_parts, isolated_paths, tmp_path, monkeypatch
):
    from fastapi.testclient import TestClient

    from app.v2.bootstrap import import_world_seed
    from app.v2.config import V2Config
    from app.v2.runtime import V2Runtime

    engine, _ = workflow_parts
    seed = tmp_path / "worlds.json"
    seed.write_text("[]", encoding="utf-8")
    import_world_seed(engine, seed)
    config = V2Config(
        database_path=isolated_paths["database"],
        blob_path=isolated_paths["blobs"],
        credentials_path=isolated_paths["credentials"],
        seed_path=seed,
        logging_root=tmp_path / "logs",
        browser_enabled=False,
        preprocessor_enabled=False,
        remote_model_lifecycle_enabled=False,
    )
    # Keep the main module's default app construction isolated on first import too.
    monkeypatch.setattr(V2Config, "from_env", classmethod(lambda cls: config))
    from app.v2.main import create_app

    runtime = V2Runtime.build(config, adapters={}, search_provider=FakeSearch())
    router = FakeRouter(responses())
    acquisition = FakeAcquisition(runtime.engine, runtime.blobs)
    workflow = ResearchWorkflow(
        runtime.engine, runtime.research_kernel, router, FakeSearch(), acquisition,
        max_gap_loops=0,
    )
    with TestClient(create_app(runtime=runtime, start_worker=False)) as client:
        payload = command().model_dump(mode="json")
        headers = {"Idempotency-Key": "http-complete-smoke"}
        created = client.post("/api/v2/research-runs", headers=headers, json=payload)
        assert created.status_code == 202
        run_id = created.json()["id"]
        repeated = client.post("/api/v2/research-runs", headers=headers, json=payload)
        assert repeated.status_code == 202
        assert repeated.json()["id"] == run_id
        assert created.headers["Location"] == f"/api/v2/runs/{run_id}"
        assert client.get(created.headers["Location"]).json()["status"] == "PENDING"

        result = asyncio.run(workflow.run(run_id))
        assert result.outcome.value == "COMPLETE"
        completed = client.get(created.headers["Location"])
        assert completed.status_code == 200
        assert completed.json()["outcome"] == "COMPLETE"
        assert completed.json()["status"] == "SUCCEEDED"
        canon = client.get("/api/v2/canon", params={"world_id": "world-1"})
        assert canon.status_code == 200
        assert len(canon.json()["items"]) == 1
        node = canon.json()["items"][0]
        assert node["fields"]["effect"] == "bends local spacetime"
        provenance = client.get(f"/api/v2/provenance/{node['node_id']}")
        assert provenance.status_code == 200
        effect = next(
            item for item in provenance.json()["items"]
            if item["field_name"] == "effect"
        )
        assert effect["node_revision_id"] == node["revision_id"]
        assert effect["fragment_id"] == "fragment-support"
        assert effect["exact_excerpt"] == (
            "The prototype fusion engine bends local spacetime."
        )
        assert effect["source_revision_id"] == "revision-fusion"
        with Session(runtime.engine) as session:
            revision = session.get(SourceRevision, effect["source_revision_id"])
            source = session.get(Source, revision.source_id)
            assert source.canonical_url == "https://example.test/fusion"
        assert acquisition.calls == 1
        assert router.calls == [
            "research.plan", "research.extract", "research.synthesize",
            "research.audit", "research.summary",
        ]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.evaluation
async def test_completion_rejects_accepted_proposal_without_persisted_integration(
    workflow_parts,
) -> None:
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "missing-integration-completion")
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(responses()),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
        max_gap_loops=0,
    )
    await workflow.run(run.id, stop_after=StepKind.INTEGRATE)
    with Session(engine) as session:
        integration_state = session.scalar(
            select(StepEffect).where(StepEffect.effect_type == "INTEGRATE")
        ).effect_json
        persisted_ids = set(session.scalars(select(IntegrationEffect.proposal_id)))
    assert integration_state["accepted_record_ids"] == list(persisted_ids)
    assert (
        integration_state["accepted_record_ids"]
        != integration_state["accepted_proposal_ids"]
    )
    result = await workflow.run(run.id)
    assert result.outcome.value == "COMPLETE", [
        (step.kind.value, step.error) for step in result.steps if step.error
    ]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.evaluation
async def test_shared_engine_model_variants_and_instance_inherit_exact_origins(
    workflow_parts,
):
    engine, blobs = workflow_parts
    values = responses()
    scope = values["research.synthesize"][0]["proposals"][0]["scope"]
    definitions = [
        (
            "generic",
            "GENERIC_CONCEPT",
            {
                "name": "Fusion",
                "effect": "bends local spacetime",
                "activation": "on",
                "limits": "prototype",
            },
        ),
        ("engine", "MODEL", {"name": "Fusion Mk I", "control": "manual"}),
        ("mech-a", "MODEL", {"name": "Mech A", "variant": "assault"}),
        ("mech-b", "MODEL", {"name": "Mech B", "variant": "scout"}),
        ("instance", "INSTANCE", {"name": "Mech A 01", "control": "autonomous"}),
    ]
    proposals = []
    decisions = []
    for proposal_id, kind, fields in definitions:
        proposals.append(
            {
                "proposal_id": proposal_id,
                "kind": kind,
                "scope": scope,
                "fields": fields,
                "field_evidence": {
                    name: {
                        "supporting": ["fragment-support"],
                        "contradicting": [],
                    }
                    for name in fields
                },
            }
        )
        decisions.extend(
            {
                "assertion_type": "FIELD",
                "assertion_id": f"{proposal_id}:{name}",
                "proposal_id": proposal_id,
                "field_name": name,
                "verdict": "ACCEPT",
                "reason_code": "EXACT_SUPPORT",
                "evidence_fragment_ids": ["fragment-support"],
                "policy_version": "audit.v1",
                "model_call_id": None,
                "manifest_id": None,
            }
            for name in fields
        )
    relations = [
        ("engine-generic", "engine", "generic"),
        ("a-engine", "mech-a", "engine"),
        ("b-engine", "mech-b", "engine"),
        ("instance-a", "instance", "mech-a"),
    ]
    values["research.synthesize"][0] = {
        "proposals": proposals,
        "relationships": [
            {
                "relationship_id": relation_id,
                "relation_type": "INSTANCE_OF",
                "source_proposal_id": source,
                "target_proposal_id": target,
                "scope": scope,
                "evidence_fragment_ids": ["fragment-support"],
            }
            for relation_id, source, target in relations
        ],
    }
    decisions.extend(
        {
            "assertion_type": "RELATIONSHIP",
            "assertion_id": relation_id,
            "proposal_id": source,
            "field_name": "relationship",
            "verdict": "ACCEPT",
            "reason_code": "EXACT_SUPPORT",
            "evidence_fragment_ids": ["fragment-support"],
            "policy_version": "audit.v1",
            "model_call_id": None,
            "manifest_id": None,
        }
        for relation_id, source, _target in relations
    )
    values["research.audit"][0] = {"decisions": decisions}
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "complex-inheritance")
    result = await ResearchWorkflow(
        engine, kernel, FakeRouter(values), FakeSearch(), FakeAcquisition(engine, blobs)
    ).run(run.id)
    assert result.outcome.value == "COMPLETE"
    effective = ResearchQueryService(engine).effective_knowledge(
        "world-1", continuity="prime", timepoint="unspecified"
    )
    by_name = {item["fields"]["name"]: item for item in effective}
    instance = by_name["Mech A 01"]
    assert instance["fields"]["effect"] == "bends local spacetime"
    assert instance["fields"]["control"] == "autonomous"
    assert (
        instance["field_origins"]["effect"]
        == by_name["Fusion"]["field_origins"]["effect"]
    )
    assert instance["field_origins"]["control"]["node_id"] == instance["node_id"]
    assert by_name["Mech A"]["fields"]["control"] == "manual"
    assert by_name["Mech B"]["fields"]["control"] == "manual"


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.evaluation
async def test_unusual_mechanism_promotes_all_evidence_backed_fields(
    workflow_parts,
):
    engine, blobs = workflow_parts
    values = responses()
    required = [
        "modality",
        "effect",
        "activation",
        "cost",
        "control",
        "reliability",
        "limits",
        "counters",
        "causal_temporal_rules",
    ]
    proposal = values["research.synthesize"][0]["proposals"][0]
    proposal["fields"] = {name: f"evidenced {name}" for name in required}
    proposal["field_evidence"] = {
        name: {"supporting": ["fragment-support"], "contradicting": []}
        for name in required
    }
    values["research.audit"][0]["decisions"] = [
        {
            "assertion_type": "FIELD",
            "assertion_id": f"proposal-fusion:{name}",
            "proposal_id": "proposal-fusion",
            "field_name": name,
            "verdict": "ACCEPT",
            "reason_code": "EXACT_SUPPORT",
            "evidence_fragment_ids": ["fragment-support"],
            "policy_version": "audit.v1",
            "model_call_id": None,
            "manifest_id": None,
        }
        for name in required
    ]
    exotic = CreateResearchRun(
        objective="Document exotic mechanism",
        scope={"continuity": "prime"},
        targets=(ResearchRunTargetInput(world_id="world-1"),),
    )
    kernel = ResearchRunKernel(engine)
    run = kernel.create(exotic, "exotic-complete")
    result = await ResearchWorkflow(
        engine, kernel, FakeRouter(values), FakeSearch(), FakeAcquisition(engine, blobs)
    ).run(run.id)
    assert result.outcome.value == "COMPLETE"
    assert set(
        ResearchQueryService(engine).accepted_graph("world-1")[0]["fields"]
    ) == set(required)


@pytest.mark.asyncio
async def test_fabricated_excerpt_is_rejected(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "bad-excerpt")
    values = responses()
    values["research.extract"][0]["fragments"][0]["exact_excerpt"] = "Fabricated text"
    workflow = ResearchWorkflow(
        engine, kernel, FakeRouter(values), FakeSearch(), FakeAcquisition(engine, blobs)
    )
    result = await workflow.run(run.id, stop_after=StepKind.EXTRACT)
    extract = next(step for step in result.steps if step.kind is StepKind.EXTRACT)
    assert extract.status.value == "SUCCEEDED"
    with Session(engine) as session:
        fragments = session.scalars(select(EvidenceFragment)).all()
        checkpoint = session.scalars(
            select(Checkpoint).order_by(Checkpoint.created_at.desc())
        ).first()
    assert [fragment.id for fragment in fragments] == ["fragment-qualifier"]
    assert checkpoint.state_json["extraction_rejections"] == [
        {
            "fragment_id": "fragment-support",
            "source_revision_id": "revision-fusion",
            "locator": "section:0/passage:0",
            "reason": "EXCERPT_NOT_IN_LOCATOR",
        }
    ]


@pytest.mark.asyncio
async def test_excerpt_found_only_in_minicpm_readability_is_rejected(workflow_parts):
    engine, blobs = workflow_parts

    class HallucinatingAcquisition(FakeAcquisition):
        async def acquire(self, *args, **kwargs):
            result = await super().acquire(*args, **kwargs)
            return __import__("dataclasses").replace(
                result,
                readability_text=(
                    result.readability_text + " The hidden reactor produces antimatter."
                ),
                preprocessing_status="APPLIED",
            )

    values = responses()
    fragment = values["research.extract"][0]["fragments"][0]
    fragment["exact_excerpt"] = "The hidden reactor produces antimatter."
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "minicpm-hallucination")
    result = await ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(values),
        FakeSearch(),
        HallucinatingAcquisition(engine, blobs),
    ).run(run.id, stop_after=StepKind.EXTRACT)

    extract = next(step for step in result.steps if step.kind is StepKind.EXTRACT)
    assert extract.status.value == "SUCCEEDED"
    with Session(engine) as session:
        assert [fragment.id for fragment in session.scalars(select(EvidenceFragment))] == [
            "fragment-qualifier"
        ]


@pytest.mark.asyncio
async def test_v2_excerpt_grounding_rejects_text_missing_from_source_body(
    workflow_parts,
):
    engine, blobs = workflow_parts

    class DivergentBodyAcquisition(FakeAcquisition):
        async def acquire(self, *args, **kwargs):
            result = await super().acquire(*args, **kwargs)
            return __import__("dataclasses").replace(
                result,
                readability_text="The acquired source body omits the excerpt.",
                extract="The acquired source body omits the excerpt.",
            )

    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "v2-excerpt-grounding")
    result = await ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(responses()),
        FakeSearch(),
        DivergentBodyAcquisition(engine, blobs),
    ).run(run.id, stop_after=StepKind.EXTRACT)
    extract = next(step for step in result.steps if step.kind is StepKind.EXTRACT)
    assert extract.status.value == "SUCCEEDED"
    with Session(engine) as session:
        assert list(session.scalars(select(EvidenceFragment))) == []
        checkpoint = session.scalars(
            select(Checkpoint).order_by(Checkpoint.created_at.desc())
        ).first()
    reasons = {
        item["reason"] for item in checkpoint.state_json["extraction_rejections"]
    }
    assert reasons == {"EXCERPT_NOT_IN_SOURCE"}


@pytest.mark.asyncio
async def test_excerpt_locator_must_identify_selected_authoritative_passage(
    workflow_parts,
):
    engine, blobs = workflow_parts
    values = responses()
    values["research.extract"][0]["fragments"][0]["locator"] = "section:99/passage:99"
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "wrong-selected-locator")
    result = await ResearchWorkflow(
        engine, kernel, FakeRouter(values), FakeSearch(), FakeAcquisition(engine, blobs)
    ).run(run.id, stop_after=StepKind.EXTRACT)

    extract = next(step for step in result.steps if step.kind is StepKind.EXTRACT)
    assert extract.status.value == "SUCCEEDED"
    with Session(engine) as session:
        assert [fragment.id for fragment in session.scalars(select(EvidenceFragment))] == [
            "fragment-qualifier"
        ]


@pytest.mark.asyncio
async def test_wrong_continuity_is_rejected(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "wrong-continuity")
    values = responses()
    values["research.extract"][0]["fragments"][0]["continuity"] = "alternate"
    result = await ResearchWorkflow(
        engine, kernel, FakeRouter(values), FakeSearch(), FakeAcquisition(engine, blobs)
    ).run(run.id, stop_after=StepKind.EXTRACT)
    extract = next(step for step in result.steps if step.kind is StepKind.EXTRACT)
    assert extract.status.value == "SUCCEEDED"
    with Session(engine) as session:
        assert [fragment.id for fragment in session.scalars(select(EvidenceFragment))] == [
            "fragment-qualifier"
        ]


@pytest.mark.asyncio
async def test_all_invalid_fragments_leave_no_canon_and_a_partial_run(workflow_parts):
    engine, blobs = workflow_parts
    values = responses()
    fragments = values["research.extract"][0]["fragments"]
    fragments[0]["exact_excerpt"] = "Fabricated text"
    fragments[1]["continuity"] = "alternate"
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "all-invalid-excerpts")
    result = await ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(values),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
        max_gap_loops=0,
    ).run(run.id)

    assert result.outcome.value == "PARTIAL"
    extract = next(step for step in result.steps if step.kind is StepKind.EXTRACT)
    assert extract.status.value == "SUCCEEDED"
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(EvidenceFragment)) == 0
        assert session.scalar(select(func.count()).select_from(CanonNode)) == 0


@pytest.mark.asyncio
@pytest.mark.evaluation
async def test_open_material_contradiction_blocks_canon_promotion(workflow_parts):
    engine, blobs = workflow_parts
    values = responses()
    values["research.extract"][0]["fragments"].append(
        {
            **values["research.extract"][0]["fragments"][0],
            "fragment_id": "fragment-contradiction",
            "locator": "section:0/passage:0",
            "exact_excerpt": "fusion engine",
            "support_role": "CONTRADICTS",
        }
    )
    proposal = values["research.synthesize"][0]["proposals"][0]
    proposal["field_evidence"]["effect"]["contradicting"] = ["fragment-contradiction"]
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "contradiction-block")
    result = await ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(values),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
        max_gap_loops=0,
    ).run(run.id)
    assert result.outcome.value == "PARTIAL"
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(CanonNode)) == 0


@pytest.mark.asyncio
@pytest.mark.evaluation
async def test_gateway_repairs_malformed_json_once_then_rejects(workflow_parts):
    engine, _blobs = workflow_parts

    class RawRouter:
        def __init__(self, values):
            self.values = iter(values)
            self.calls = 0

        async def complete(self, task, request, requirements):
            self.calls += 1
            return ModelResponse(
                text=next(self.values),
                tool_calls=(),
                usage=Usage(input_tokens=1, output_tokens=1, total_tokens=2),
            )

    valid = json.dumps(responses()["research.plan"][0])
    repaired_router = RawRouter(["not json", valid])
    result = await StructuredModelGateway(engine, repaired_router).call(
        run_id=None,
        task="research.plan",
        role_prompt="planner/v1",
        payload={},
        output_type=PlannerOutput,
    )
    assert result.questions[0].id == "q1"
    assert repaired_router.calls == 2

    rejected_router = RawRouter(["not json", '{"questions": []} trailing'])
    with pytest.raises(StructuredOutputError):
        await StructuredModelGateway(engine, rejected_router).call(
            run_id=None,
            task="research.plan",
            role_prompt="planner/v1",
            payload={},
            output_type=PlannerOutput,
        )
    assert rejected_router.calls == 2


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.evaluation
async def test_restart_after_every_step_and_provenance_traversal(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "restart-every-step")
    router = FakeRouter(responses())
    acquisition = FakeAcquisition(engine, blobs)
    for kind in StepKind:
        workflow = ResearchWorkflow(
            engine,
            ResearchRunKernel(engine),
            router,
            FakeSearch(),
            acquisition,
        )
        projection = await workflow.run(run.id, stop_after=kind)
        assert (
            next(step for step in projection.steps if step.kind is kind).status.value
            == "SUCCEEDED"
        )

    graph = ResearchQueryService(engine).accepted_graph("world-1")
    assert len(graph) == 1
    provenance = ResearchQueryService(engine).provenance(graph[0]["node_id"])
    assert {row["field_name"] for row in provenance} == {
        "name",
        "effect",
        "qualifier",
        "modality",
        "activation",
        "limits",
    }
    assert {row["fragment_id"] for row in provenance} == {
        "fragment-support",
        "fragment-qualifier",
    }


@pytest.mark.asyncio
async def test_run_next_processes_one_step_and_checkpoints_handler_exception(
    workflow_parts,
):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "one-step-failure")
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FailingRouter({}),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    )
    assert await workflow.run_next(run.id)
    projection = kernel.get(run.id)
    assert projection.steps[0].status.value == "SUCCEEDED"
    assert projection.steps[1].status.value == "PENDING"
    assert await workflow.run_next(run.id)
    projection = kernel.get(run.id)
    assert projection.steps[1].status.value == "FAILED"
    assert projection.steps[1].error == "RuntimeError: provider exploded"


@pytest.mark.asyncio
async def test_provider_plan_failure_becomes_durable_partial_gap(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "provider-plan-partial")
    workflow = ResearchWorkflow(
        engine,
        kernel,
        ProviderFailingRouter({}),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    )

    assert await workflow.run_next(run.id)
    assert await workflow.run_next(run.id)

    projection = kernel.get(run.id)
    assert projection.outcome is not None and projection.outcome.value == "PARTIAL"
    assert projection.steps[1].status.value == "FAILED"
    assert all(step.status.value == "CANCELLED" for step in projection.steps[2:])
    with Session(engine) as session:
        gap = session.scalar(select(ResearchGapRecord))
    assert gap is not None
    assert gap.gap_json["reason"] == "AGENT_UNAVAILABLE"
    assert gap.gap_json["step_kind"] == "PLAN"


@pytest.mark.asyncio
async def test_invalid_agent_plan_becomes_durable_partial_gap(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "invalid-plan-partial")
    invalid = responses()
    invalid["research.plan"][0]["questions"].append(
        {
            "id": "q2",
            "priority": 1,
            "question": "What are the fusion engine limits?",
            "queries": ["Example fusion engine limits"],
            "source_budget": 1,
            "stop_conditions": ["one primary source"],
        }
    )
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(invalid),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    )

    assert await workflow.run_next(run.id)
    assert await workflow.run_next(run.id)

    projection = kernel.get(run.id)
    assert projection.outcome is not None and projection.outcome.value == "PARTIAL"
    with Session(engine) as session:
        gap = session.scalar(select(ResearchGapRecord))
    assert gap is not None
    assert gap.gap_json["error_class"] == "AgentOutputError"


@pytest.mark.asyncio
async def test_malformed_synthesis_proposal_becomes_durable_partial_gap(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "invalid-synthesis-partial")
    invalid = responses()
    invalid["research.synthesize"][0]["proposals"][0]["field_evidence"].pop("limits")
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(invalid),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    )

    result = await workflow.run(run.id)

    assert result.outcome is not None and result.outcome.value == "PARTIAL"
    synthesize = next(step for step in result.steps if step.kind is StepKind.SYNTHESIZE)
    assert synthesize.error == "AgentOutputError: every material field requires field-level evidence"
    assert all(step.status.value == "CANCELLED" for step in result.steps[6:])
    with Session(engine) as session:
        gap = session.scalar(select(ResearchGapRecord))
        assert session.scalar(select(func.count()).select_from(CanonNode)) == 0
    assert gap is not None
    assert gap.gap_json["error_class"] == "AgentOutputError"


@pytest.mark.asyncio
async def test_scout_does_not_issue_question_searches_after_wiki_qualification(
    workflow_parts,
):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "scout-search-blocked")
    planned = responses()
    planned["research.plan"][0]["questions"][0]["queries"] = ["first", "blocked"]
    workflow = ResearchWorkflow(
        engine,
        kernel,
        FakeRouter(planned),
        PartiallyBlockedSearch(),
        FakeAcquisition(engine, blobs),
    )

    assert await workflow.run_next(run.id)
    assert await workflow.run_next(run.id)
    assert await workflow.run_next(run.id)

    projection = kernel.get(run.id)
    assert projection.steps[2].status.value == "SUCCEEDED"
    with Session(engine) as session:
        workspace = session.scalar(select(ResearchWorkspace))
    assert workspace is not None
    assert len(workspace.brief_json["leads"]) == 1
    assert workspace.brief_json["search_misses"] == []


@pytest.mark.asyncio
async def test_cancel_request_is_observed_by_run_next_at_safe_boundary(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "run-next-cancel")
    kernel.request_cancel(
        run.id,
        (
            kernel.get(run.id).steps[0].attempts[0].started_at
            if kernel.get(run.id).steps[0].attempts
            else __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc
            )
        ),
    )
    workflow = ResearchWorkflow(
        engine, kernel, FakeRouter({}), FakeSearch(), FakeAcquisition(engine, blobs)
    )
    assert not await workflow.run_next(run.id)
    assert kernel.get(run.id).outcome.value == "CANCELLED"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_after",
    [
        StepKind.PLAN,
        StepKind.EXTRACT,
        StepKind.SYNTHESIZE,
        StepKind.AUDIT,
        StepKind.INTEGRATE,
        StepKind.SUMMARIZE,
    ],
)
@pytest.mark.evaluation
async def test_crash_after_effect_commit_replays_without_duplicate_effect_or_model_call(
    workflow_parts, stop_after
):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), f"crash-{stop_after.value}")
    router = FakeRouter(responses())
    workflow = ResearchWorkflow(
        engine, kernel, router, FakeSearch(), FakeAcquisition(engine, blobs)
    )
    workflow.crash_after_effect_for = stop_after
    with pytest.raises(RuntimeError, match="simulated crash"):
        await workflow.run(run.id)
    calls_before = list(router.calls)
    kernel.reconcile_startup(
        workflow.clock() + __import__("datetime").timedelta(minutes=11)
    )
    workflow.crash_after_effect_for = None
    result = await workflow.run(run.id)
    assert result.outcome is not None and result.outcome.value == "COMPLETE", [
        (step.kind.value, step.error) for step in result.steps if step.error
    ]
    assert router.calls == [
        "research.plan",
        "research.extract",
        "research.synthesize",
        "research.audit",
        "research.summary",
    ]
    if stop_after in {StepKind.PLAN, StepKind.EXTRACT}:
        assert router.calls.count(f"research.{stop_after.value.lower()}") == 1
    assert router.calls[: len(calls_before)] == calls_before
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(CanonNode)) == 1
        assert session.scalar(select(func.count()).select_from(IntegrationEffect)) == 1
        assert session.scalar(select(func.count()).select_from(ModelCall)) == 5
        assert session.scalar(select(func.count()).select_from(ModelStepEffect)) == 5


@pytest.mark.asyncio
@pytest.mark.evaluation
async def test_restart_replays_validated_model_call_before_step_effect(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "crash-between-model-and-effect")
    router = FakeRouter(responses())
    workflow = ResearchWorkflow(
        engine, kernel, router, FakeSearch(), FakeAcquisition(engine, blobs)
    )
    assert await workflow.run_next(run.id)  # inventory
    workflow.crash_after_model_call_for = StepKind.PLAN
    with pytest.raises(RuntimeError, match="model call"):
        await workflow.run_next(run.id)
    with Session(engine) as session:
        call = session.scalar(
            select(ModelCall).where(ModelCall.task == "research.plan")
        )
        assert call.response_json["questions"][0]["id"] == "q1"
        assert session.scalar(select(func.count()).select_from(ModelStepEffect)) == 0
    calls_before = list(router.calls)
    kernel.reconcile_startup(
        workflow.clock() + __import__("datetime").timedelta(minutes=11)
    )
    workflow.crash_after_model_call_for = None
    assert await workflow.run_next(run.id)
    assert router.calls == calls_before
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(ModelCall)) == 1
        assert session.scalar(select(func.count()).select_from(ModelStepEffect)) == 1


@pytest.mark.asyncio
async def test_summary_uses_actual_canon_node_and_revision_ids(workflow_parts):
    engine, blobs = workflow_parts
    values = responses()

    class SummaryRouter(FakeRouter):
        async def complete(self, task, request, requirements):
            if task == "research.summary":
                payload = json.loads(request.messages[-1]["content"])["task"]
                mapping = payload["accepted_facts"][0]
                self.responses[task][0]["facts"][0]["node_id"] = mapping["node_id"]
                self.responses[task][0]["facts"][0]["node_revision_id"] = mapping[
                    "node_revision_id"
                ]
            return await super().complete(task, request, requirements)

    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "actual-summary-ids")
    await ResearchWorkflow(
        engine,
        kernel,
        SummaryRouter(values),
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    ).run(run.id)
    graph = ResearchQueryService(engine).accepted_graph("world-1", continuity="prime")
    fact = ResearchQueryService(engine).summary(run.id)["facts"][0]
    assert fact["node_id"] == graph[0]["node_id"]
    assert fact["node_revision_id"] == graph[0]["revision_id"]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.evaluation
async def test_actionable_gap_loops_once_then_finishes_partial(workflow_parts):
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "bounded-gap-loop")
    plan = responses()["research.plan"][0]
    router = FakeRouter({"research.plan": [plan, plan]})
    result = await ResearchWorkflow(
        engine,
        kernel,
        router,
        EmptySearch(),
        FakeAcquisition(engine, blobs),
        max_gap_loops=1,
    ).run(run.id)

    assert result.outcome.value == "PARTIAL"
    assert router.calls == ["research.plan"]
    gaps = ResearchQueryService(engine).gaps_conflicts(run.id)["gaps"]
    assert gaps[0]["reason"] == "INSUFFICIENT_EVIDENCE"
    assert gaps[0]["loop_cap"] == 1

    follow_up = kernel.create(command(), "follow-up-after-gap")
    follow_router = FakeRouter(responses())
    follow_result = await ResearchWorkflow(
        engine,
        kernel,
        follow_router,
        FakeSearch(),
        FakeAcquisition(engine, blobs),
    ).run(follow_up.id)
    assert follow_result.outcome.value == "COMPLETE"
    plan_payload = json.loads(follow_router.requests[0].messages[-1]["content"])["task"]
    assert plan_payload["inventory"]["gap_ids"]
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(CanonNode)) == 1


@pytest.mark.asyncio
async def test_replanning_does_not_extract_historical_question_leads(workflow_parts):
    engine, blobs = workflow_parts
    values = responses()
    next_plan = responses()["research.plan"][0]
    next_plan["questions"][0]["id"] = "q2"
    values["research.plan"].append(next_plan)
    values["research.synthesize"] = [
        {"proposals": [], "relationships": []},
        {"proposals": [], "relationships": []},
    ]
    router = FakeRouter(values)
    acquisition = FakeAcquisition(engine, blobs)
    kernel = ResearchRunKernel(engine)
    run = kernel.create(command(), "replan-new-question")

    result = await ResearchWorkflow(
        engine, kernel, router, FakeSearch(), acquisition, max_gap_loops=1,
    ).run(run.id)

    assert result.outcome is not None and result.outcome.value == "PARTIAL", [
        (step.kind.value, step.error) for step in result.steps if step.error
    ]
    assert all(step.status.value == "SUCCEEDED" for step in result.steps)
    assert router.calls == [
        "research.plan",
        "research.extract",
        "research.synthesize",
        "research.plan",
        "research.synthesize",
    ]
    assert acquisition.calls == 1
    with Session(engine) as session:
        assert list(session.scalars(select(SearchLead.question_id))) == ["q1"]
        workspace = session.scalar(select(ResearchWorkspace))
        assert workspace.brief_json["plan"]["questions"][0]["id"] == "q2"
        assert workspace.brief_json["leads"] == []
        assert workspace.brief_json["acquired"] == []
        assert workspace.brief_json["question_fragment_ids"]["q1"]
        gaps = [gap.gap_json for gap in session.scalars(select(ResearchGapRecord))]
    assert any(
        gap["question_id"] == "q2" and gap["reason"] == "INSUFFICIENT_EVIDENCE"
        for gap in gaps
    )


class LargeEvidenceAcquisition(FakeAcquisition):
    def __init__(self, engine: Engine, blobs: BlobStore, body: bytes) -> None:
        super().__init__(engine, blobs)
        self.body = body

    async def acquire(self, url, policy, **kwargs):
        from app.v2.acquisition import AcquisitionResult
        from app.v2.models import Source

        self.calls += 1
        blob_hash = self.blobs.put(self.body)
        with Session(self.engine) as session, session.begin():
            if session.get(Source, "source-large") is None:
                session.add(
                    Source(
                        id="source-large",
                        canonical_url=url,
                        source_class="SECONDARY",
                        lineage_id="large-fixture",
                    )
                )
                session.flush()
            if session.get(SourceRevision, "revision-large") is None:
                session.add(
                    SourceRevision(
                        id="revision-large",
                        source_id="source-large",
                        content_hash=blob_hash,
                        blob_hash=blob_hash,
                        content_type="text/plain",
                    )
                )
        return AcquisitionResult(
            "source-large",
            "revision-large",
            url,
            blob_hash,
            self.body.decode(),
            False,
            "text/plain",
            deterministic_blob_hash=blob_hash,
            readability_blob_hash=blob_hash,
            targeting_status="BROAD",
            preprocessing_status="DISABLED",
            authoritative_passages=tuple(
                {
                    "locator": f"section:0/passage:{index}",
                    "text": text,
                }
                for index, text in enumerate(self.body.decode().splitlines())
            ),
            readability_text=self.body.decode(),
        )


class LargeEvidenceRouter:
    def __init__(self, fragments: list[dict[str, object]]) -> None:
        self.fragments = fragments
        self.requests = []

    async def complete(self, task, request, requirements):
        self.requests.append((task, request, requirements))
        scope = {
            "world_id": "world-1",
            "subject_ids": ["fusion-engine"],
            "continuity": "prime",
            "era_or_timepoint": "unspecified",
            "conditions": [],
            "branch_id": "main",
        }
        if task == "research.plan":
            value = responses()[task][0]
        elif task == "research.extract":
            payload = json.loads(request.messages[-1]["content"])["task"]
            locators = {
                passage["locator"] for passage in payload["authoritative_passages"]
            }
            value = {
                "fragments": [
                    fragment
                    for fragment in self.fragments
                    if fragment["locator"] in locators
                ]
            }
        elif task == "research.synthesize":
            value = responses()[task][0]
            value["proposals"][0]["scope"] = scope
            for links in value["proposals"][0]["field_evidence"].values():
                links["supporting"] = ["support-000"]
        elif task == "research.audit":
            value = responses()[task][0]
            for decision in value["decisions"]:
                decision["evidence_fragment_ids"] = ["support-000"]
        else:
            accepted = json.loads(request.messages[-1]["content"])["task"][
                "accepted_facts"
            ][0]
            value = {
                "facts": [
                    {
                        "text": self.fragments[0]["exact_excerpt"],
                        **accepted,
                        "fragment_ids": ["support-000"],
                    }
                ]
            }
        return ModelResponse(
            text=json.dumps(value),
            tool_calls=(),
            usage=Usage(input_tokens=10, output_tokens=10, total_tokens=20),
        )


@pytest.mark.asyncio
@pytest.mark.evaluation
async def test_complete_workflows_scale_relevant_and_contradictory_context(
    tmp_path: Path,
) -> None:
    results = {}
    chunk = "fusion evidence " + ("x" * 3_900)
    fragments = []
    body_parts = []
    for index in range(260):
        role = "SUPPORTS" if index % 2 == 0 else "CONTRADICTS"
        fragment_id = (
            f"{'support' if role == 'SUPPORTS' else 'contradiction'}-{index:03d}"
        )
        excerpt = f"{chunk} {fragment_id}"
        body_parts.append(excerpt)
        fragments.append(
            {
                "fragment_id": fragment_id,
                "source_revision_id": "revision-large",
                "locator": f"section:0/passage:{index}",
                "exact_excerpt": excerpt,
                "normalized_statement": fragment_id,
                "subject_ids": ["fusion-engine"],
                "continuity": "prime",
                "temporal_scope": {
                    "valid_from": None,
                    "valid_to": None,
                    "branch_id": "main",
                },
                "support_role": role,
                "extraction_confidence": 1.0,
            }
        )
    body = "\n".join(body_parts).encode()

    for limit in (40_000, 80_000, 200_000):
        root = tmp_path / str(limit)
        root.mkdir()
        engine = create_sqlite_engine(root / "evaluation.db")
        bootstrap_schema(engine)
        with Session(engine) as session, session.begin():
            session.add(
                World(
                    id="world-1",
                    name="Example",
                    franchise="Example",
                    category="SF",
                    continuity="prime",
                )
            )
        blobs = BlobStore(root / "blobs")
        router = LargeEvidenceRouter(fragments)
        kernel = ResearchRunKernel(engine)
        run = kernel.create(command(), f"large-context-{limit}")
        outcome = await ResearchWorkflow(
            engine,
            kernel,
            router,
            FakeSearch(),
            LargeEvidenceAcquisition(engine, blobs, body),
            context_window=limit,
        ).run(run.id)
        assert outcome.outcome.value == "COMPLETE", [
            (step.kind.value, step.error) for step in outcome.steps if step.error
        ]
        with Session(engine) as session:
            calls = session.scalars(select(ModelCall)).all()
            manifests = session.scalars(select(ContextManifest)).all()
            selected = {
                evidence_id
                for call in calls
                for evidence_id in call.selected_evidence_ids_json
            }
            serialized = json.dumps(
                [manifest.manifest_json for manifest in manifests]
                + [call.response_json for call in calls],
                sort_keys=True,
            ).lower()
            assert "raw_body" not in serialized
            assert "transcript" not in serialized
            assert "reasoning" not in serialized
            for manifest in manifests:
                tokens = manifest.manifest_json["token_estimates"]
                assert tokens["request_total"] <= tokens["effective_limit"] == limit
                assert tokens["instructions"] <= 6_000
                assert tokens["safety"] == 1_000
            results[limit] = (
                selected,
                {item for item in selected if item.startswith("contradiction-")},
                outcome.outcome.value,
            )

    selected_40, contradictions_40, outcome_40 = results[40_000]
    for limit in (80_000, 200_000):
        selected, contradictions, outcome = results[limit]
        assert len(selected) > len(selected_40)
        assert len(contradictions) > len(contradictions_40)
        assert outcome == outcome_40 == "COMPLETE"


class BranchAcquisition(FakeAcquisition):
    def __init__(self, engine, blobs, branch: str) -> None:
        super().__init__(engine, blobs)
        self.branch = branch

    async def acquire(self, url, policy, **kwargs):
        from app.v2.acquisition import AcquisitionResult
        from app.v2.models import Source

        body = f"The Relay activates the Gate during the {self.branch} event."
        blob_hash = self.blobs.put(body.encode())
        source_id = f"source-{self.branch}"
        revision_id = f"revision-{self.branch}"
        with Session(self.engine) as session, session.begin():
            if session.get(Source, source_id) is None:
                session.add(
                    Source(
                        id=source_id,
                        canonical_url=f"https://example.test/{self.branch}",
                        source_class="SECONDARY",
                        lineage_id=source_id,
                    )
                )
                session.flush()
                session.add(
                    SourceRevision(
                        id=revision_id,
                        source_id=source_id,
                        content_hash=blob_hash,
                        blob_hash=blob_hash,
                        content_type="text/plain",
                    )
                )
        return AcquisitionResult(
            source_id,
            revision_id,
            url,
            blob_hash,
            body,
            False,
            "text/plain",
            deterministic_blob_hash=blob_hash,
            readability_blob_hash=blob_hash,
            targeting_status="BROAD",
            preprocessing_status="DISABLED",
            authoritative_passages=({"locator": "section:0/passage:0", "text": body},),
            readability_text=body,
        )


class BranchRouter:
    def __init__(self, branch: str) -> None:
        self.branch = branch

    async def complete(self, task, request, requirements):
        fragment_id = f"fragment-{self.branch}"
        proposal_ids = (f"mechanism-{self.branch}", f"event-{self.branch}")
        scope = {
            "world_id": "world-1",
            "subject_ids": ["relay", "gate-event"],
            "continuity": "prime",
            "era_or_timepoint": "era-1",
            "conditions": [],
            "branch_id": self.branch,
        }
        if task == "research.plan":
            value = responses()[task][0]
        elif task == "research.extract":
            excerpt = f"The Relay activates the Gate during the {self.branch} event."
            value = {
                "fragments": [
                    {
                        "fragment_id": fragment_id,
                        "source_revision_id": f"revision-{self.branch}",
                        "locator": "section:0/passage:0",
                        "exact_excerpt": excerpt,
                        "normalized_statement": excerpt,
                        "subject_ids": ["relay", "gate-event"],
                        "continuity": "prime",
                        "temporal_scope": {
                            "valid_from": "era-1",
                            "valid_to": None,
                            "branch_id": self.branch,
                        },
                        "support_role": "SUPPORTS",
                        "extraction_confidence": 1.0,
                    }
                ]
            }
        elif task == "research.synthesize":
            common = {
                "scope": scope,
                "field_evidence": {
                    name: {"supporting": [fragment_id], "contradicting": []}
                    for name in ("name", "effect", "activation", "limits")
                },
            }
            value = {
                "proposals": [
                    {
                        **common,
                        "proposal_id": proposal_ids[0],
                        "kind": "MECHANISM",
                        "fields": {
                            "name": "Relay",
                            "effect": f"opens {self.branch} Gate",
                            "activation": "event",
                            "limits": self.branch,
                        },
                    },
                    {
                        **common,
                        "proposal_id": proposal_ids[1],
                        "kind": "TIMELINE_EVENT",
                        "fields": {
                            "name": "Gate Event",
                            "effect": f"introduces {self.branch} Relay",
                            "activation": "era-1",
                            "limits": self.branch,
                        },
                    },
                ],
                "relationships": [
                    {
                        "relationship_id": f"introduces-{self.branch}",
                        "relation_type": "INTRODUCES",
                        "source_proposal_id": proposal_ids[1],
                        "target_proposal_id": proposal_ids[0],
                        "scope": scope,
                        "evidence_fragment_ids": [fragment_id],
                        "valid_from": "era-1",
                        "valid_to": None,
                    }
                ],
            }
        elif task == "research.audit":
            assertions = [
                ("FIELD", f"{proposal_id}:{field}", proposal_id, field)
                for proposal_id in proposal_ids
                for field in ("name", "effect", "activation", "limits")
            ] + [
                (
                    "RELATIONSHIP",
                    f"introduces-{self.branch}",
                    proposal_ids[1],
                    "relationship",
                )
            ]
            value = {
                "decisions": [
                    {
                        "assertion_type": assertion_type,
                        "assertion_id": assertion_id,
                        "proposal_id": proposal_id,
                        "field_name": field,
                        "verdict": "ACCEPT",
                        "reason_code": "EXACT_SUPPORT",
                        "evidence_fragment_ids": [fragment_id],
                        "policy_version": "audit.v1",
                        "model_call_id": None,
                        "manifest_id": None,
                    }
                    for assertion_type, assertion_id, proposal_id, field in assertions
                ]
            }
        else:
            mapping = json.loads(request.messages[-1]["content"])["task"][
                "accepted_facts"
            ][0]
            value = {
                "facts": [
                    {
                        "text": f"The Relay activates the Gate during the {self.branch} event.",
                        **mapping,
                        "fragment_ids": [fragment_id],
                    }
                ]
            }
        return ModelResponse(
            text=json.dumps(value),
            tool_calls=(),
            usage=Usage(input_tokens=10, output_tokens=10, total_tokens=20),
        )


@pytest.mark.asyncio
@pytest.mark.evaluation
async def test_branch_workflows_isolate_revisions_edges_and_provenance(
    workflow_parts,
) -> None:
    engine, blobs = workflow_parts
    kernel = ResearchRunKernel(engine)
    for branch in ("main", "alternate"):
        scoped = CreateResearchRun(
            objective="Document Relay timeline",
            scope={
                "continuity": "prime",
                "era_or_timepoint": "era-1",
                "branch_id": branch,
            },
            targets=(ResearchRunTargetInput(world_id="world-1"),),
        )
        run = kernel.create(scoped, f"branch-{branch}")
        result = await ResearchWorkflow(
            engine,
            kernel,
            BranchRouter(branch),
            FakeSearch(),
            BranchAcquisition(engine, blobs, branch),
        ).run(run.id)
        assert result.outcome.value == "COMPLETE", [
            (step.kind.value, step.error) for step in result.steps if step.error
        ]

    service = ResearchQueryService(engine)
    branch_graphs = {
        branch: service.accepted_graph(
            "world-1",
            continuity="prime",
            era_or_timepoint="era-1",
            branch_id=branch,
        )
        for branch in ("main", "alternate")
    }
    assert all(
        {node["fields"]["name"] for node in graph} == {"Relay", "Gate Event"}
        for graph in branch_graphs.values()
    )
    assert not (
        {node["revision_id"] for node in branch_graphs["main"]}
        & {node["revision_id"] for node in branch_graphs["alternate"]}
    )
    for branch, graph in branch_graphs.items():
        edges = service.relationships("world-1", continuity="prime", branch_id=branch)
        assert len(edges) == 1
        assert edges[0]["relation_type"] == "INTRODUCES"
        assert edges[0]["scope"]["branch_id"] == branch
        for node in graph:
            provenance = service.provenance(node["node_id"], branch_id=branch)
            assert provenance
            assert {row["branch_id"] for row in provenance} == {branch}


async def _deterministic_fixture(root: Path, fixture: str) -> dict[str, object]:
    await asyncio.to_thread(root.mkdir, parents=True)
    engine = create_sqlite_engine(root / "determinism.db")
    bootstrap_schema(engine)
    with Session(engine) as session, session.begin():
        session.add(
            World(
                id="world-1",
                name="Example",
                franchise="Example",
                category="SF",
                continuity="prime",
            )
        )
    blobs = BlobStore(root / "blobs")
    kernel = ResearchRunKernel(engine)
    outcomes = []

    async def execute(
        run_command, router, search, acquisition, key: str, *, max_gap_loops=0
    ) -> None:
        run = kernel.create(run_command, key)
        result = await ResearchWorkflow(
            engine,
            kernel,
            router,
            search,
            acquisition,
            max_gap_loops=max_gap_loops,
        ).run(run.id)
        outcomes.append(result.outcome.value)

    if fixture == "complex":
        scoped = CreateResearchRun(
            objective="Document Relay timeline",
            scope={
                "continuity": "prime",
                "era_or_timepoint": "era-1",
                "branch_id": "main",
            },
            targets=(ResearchRunTargetInput(world_id="world-1"),),
        )
        await execute(
            scoped,
            BranchRouter("main"),
            FakeSearch(),
            BranchAcquisition(engine, blobs, "main"),
            "complex",
        )
    elif fixture == "sparse":
        await execute(
            command(),
            FakeRouter({"research.plan": [responses()["research.plan"][0]]}),
            EmptySearch(),
            FakeAcquisition(engine, blobs),
            "sparse",
        )
    elif fixture == "contradictory":
        values = responses()
        values["research.extract"][0]["fragments"].append(
            {
                **values["research.extract"][0]["fragments"][0],
                "fragment_id": "fragment-contradiction",
                "locator": "section:0/passage:0",
                "exact_excerpt": "fusion engine",
                "support_role": "CONTRADICTS",
            }
        )
        values["research.synthesize"][0]["proposals"][0]["field_evidence"]["effect"][
            "contradicting"
        ] = ["fragment-contradiction"]
        await execute(
            command(),
            FakeRouter(values),
            FakeSearch(),
            FakeAcquisition(engine, blobs),
            "contradictory",
        )
    elif fixture == "multi-continuity":
        for branch in ("main", "alternate"):
            scoped = CreateResearchRun(
                objective="Document Relay timeline",
                scope={
                    "continuity": "prime",
                    "era_or_timepoint": "era-1",
                    "branch_id": branch,
                },
                targets=(ResearchRunTargetInput(world_id="world-1"),),
            )
            await execute(
                scoped,
                BranchRouter(branch),
                FakeSearch(),
                BranchAcquisition(engine, blobs, branch),
                f"multi-{branch}",
            )
    else:
        await execute(
            command(),
            FakeRouter(responses()),
            FakeSearch(),
            FakeAcquisition(engine, blobs),
            "simple",
        )

    with Session(engine) as session:
        revisions = session.scalars(
            select(CanonNodeRevision).order_by(CanonNodeRevision.id)
        ).all()
        fragments = session.scalars(
            select(EvidenceFragment).order_by(EvidenceFragment.id)
        ).all()
        provenance = session.scalars(
            select(NodeEvidence).order_by(
                NodeEvidence.node_revision_id,
                NodeEvidence.field_name,
                NodeEvidence.evidence_fragment_id,
            )
        ).all()
        gaps = session.scalars(
            select(ResearchGapRecord).order_by(ResearchGapRecord.id)
        ).all()
        conflicts = session.scalars(
            select(ClaimConflict).order_by(ClaimConflict.id)
        ).all()
        manifests = session.scalars(
            select(ContextManifest).order_by(ContextManifest.created_at)
        ).all()
        return {
            "canon": [
                {
                    "id": revision.id,
                    "node_id": revision.node_id,
                    "fields": revision.fields_json,
                    "scope": revision.scope_json,
                }
                for revision in revisions
            ],
            "evidence": [
                {
                    "id": fragment.id,
                    "excerpt": fragment.exact_excerpt,
                    "statement": fragment.normalized_statement,
                    "role": fragment.support_role,
                    "continuity": fragment.continuity,
                    "branch": fragment.branch_id,
                }
                for fragment in fragments
            ],
            "provenance": [
                (
                    item.node_revision_id,
                    item.field_name,
                    item.evidence_fragment_id,
                )
                for item in provenance
            ],
            "gaps": [item.gap_json for item in gaps],
            "conflicts": [(item.status, item.resolution_json) for item in conflicts],
            "outcomes": sorted(outcomes),
            "context_categories": [
                manifest.manifest_json["token_estimates"] for manifest in manifests
            ],
        }


@pytest.mark.asyncio
@pytest.mark.evaluation
@pytest.mark.parametrize(
    "fixture", ["simple", "complex", "sparse", "contradictory", "multi-continuity"]
)
async def test_research_fixtures_are_exactly_deterministic(
    tmp_path: Path, fixture: str
) -> None:
    first = await _deterministic_fixture(tmp_path / fixture / "first", fixture)
    second = await _deterministic_fixture(tmp_path / fixture / "second", fixture)
    assert first == second
