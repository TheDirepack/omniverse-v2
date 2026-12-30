# Role contracts stay compact and validation errors are stable workflow diagnostics.
# ruff: noqa: E501, SIM105, TRY003

from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)
from app.kernel.ml.bands import DecisionBand
from app.v2.acquisition import AcquisitionPolicy
from app.v2.bootstrap import BUILTIN_POLICIES
from app.v2.contracts import PlannerOutput
from app.v2.domain import RunStatus, StepKind
from app.v2.gateway import StructuredModelGateway, StructuredOutputError
from app.v2.logging import redact
from app.v2.models import (
    CanonNode,
    CanonNodeRevision,
    ClaimConflict,
    EvidenceFragment,
    ModelCall,
    ModelStepEffect,
    PolicyDefinition,
    ResearchGapRecord,
    ResearchWorkspace,
    Run,
    RunTarget,
    SearchLead,
    WorkspaceKnowledgePublication,
    World,
)
from app.v2.prompts import (
    PLANNER_RESEARCH_CAPABILITIES,
    PROMPTS,
)
from app.v2.providers import ErrorClass, ProviderError
from app.v2.research_pipeline import ResearchPipelineMixin
from app.v2.research_runs import ResearchRunKernel
from app.v2.search import SearchError, normalize_candidates
from app.v2.wiki import WikiResearchFoundation
from app.v2.workflow_support import (
    AgentOutputError,
    _stable,
)


class SimulatedCrashError(RuntimeError):
    pass


class ResearchWorkflow(ResearchPipelineMixin):
    def __init__(
        self,
        engine,
        kernel: ResearchRunKernel,
        router,
        search_provider,
        acquisition_service,
        *,
        max_gap_loops: int = 1,
        context_window: int = 40_000,
        acquisition_policy: AcquisitionPolicy | None = None,
        preprocessor=None,
        wiki_foundation: WikiResearchFoundation | None = None,
        clock=None,
        logger=None,
        decision_models=None,
    ) -> None:
        self.engine = engine
        self.kernel = kernel
        self.logger = logger
        self.gateway = StructuredModelGateway(engine, router, logger=logger)
        self.search = search_provider
        self.acquisition = acquisition_service
        self.max_gap_loops = max_gap_loops
        self.context_window = context_window
        self.acquisition_policy = acquisition_policy or AcquisitionPolicy()
        self.preprocessor = preprocessor
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.decision_models = decision_models
        self.wiki = wiki_foundation or WikiResearchFoundation(
            engine,
            acquisition_service,
            clock=self.clock,
            decision_models=decision_models,
        )
        if wiki_foundation is not None and decision_models is not None:
            self.wiki.decision_models = decision_models
        self.crash_after_effect_for: StepKind | None = None
        self.crash_after_model_call_for: StepKind | None = None

    def _log(
        self, lease, event_type: str, message: str, *, level="INFO", data=None
    ) -> None:
        if self.logger is None:
            return
        try:
            self.logger.log_agent(
                "research-workflow",
                event_type,
                message=message,
                level=level,
                data=redact(
                    {
                        "step_kind": lease.kind.value,
                        "attempt_number": lease.attempt_number,
                        **(data or {}),
                    }
                ),
                run_id=lease.run_id,
                target_id=lease.target_id,
                step_id=lease.step_id,
                world_id=lease.world_id,
                attempt_number=lease.attempt_number,
                step_kind=lease.kind.value,
            )
        except Exception:
            pass

    def _policy(self, policy_type: str) -> dict[str, Any]:
        with Session(self.engine) as session:
            stored = session.scalar(
                select(PolicyDefinition)
                .where(
                    PolicyDefinition.policy_type == policy_type,
                    PolicyDefinition.active.is_(True),
                )
                .order_by(PolicyDefinition.version.desc())
            )
        if stored is not None:
            return dict(stored.definition_json)
        return dict(
            next(
                item.definition_json
                for item in BUILTIN_POLICIES
                if item.policy_type == policy_type
            )
        )

    def _freshness_scope(self, lease) -> dict[str, str]:
        scope = self._scope(lease)
        return {
            "continuity": str(scope.get("continuity", "unspecified")),
            "era_or_timepoint": str(scope.get("era_or_timepoint", "unspecified")),
            "branch_id": str(scope.get("branch_id", "main")),
            "conditions_key": json.dumps(
                sorted(scope.get("conditions", ())), separators=(",", ":")
            ),
        }

    async def run(self, run_id: str, *, stop_after: StepKind | None = None):
        projection = self.kernel.get(run_id)
        if projection.outcome is not None:
            return projection
        completed_before = {
            step.id for step in projection.steps if step.status is RunStatus.SUCCEEDED
        }
        while await self.run_next(run_id):
            projection = self.kernel.get(run_id)
            newly_completed = [
                step
                for step in projection.steps
                if step.id not in completed_before
                and step.status is RunStatus.SUCCEEDED
            ]
            completed_before.update(step.id for step in newly_completed)
            if stop_after is not None and any(
                step.kind is stop_after for step in newly_completed
            ):
                return projection
        return self.kernel.get(run_id)

    async def run_next(self, run_id: str) -> bool:
        projection = self.kernel.get(run_id)
        if projection.outcome is not None:
            return False
        lease = self.kernel.lease_next(
            "research-workflow", self.clock(), timedelta(minutes=10), run_id=run_id
        )
        if lease is None:
            return False
        self._log(lease, "step.started", "Workflow step started")
        if self.kernel.get(run_id).status is RunStatus.CANCELLING:
            self.kernel.cancel_at_safe_boundary(lease, self.clock())
            self._log(lease, "step.cancelled", "Workflow step cancelled")
            return True
        try:
            state = await self._execute(lease)
            self._raise_simulated_crash(lease.kind)
            self.kernel.checkpoint_success(
                lease,
                effect_key=f"workflow:{lease.step_id}:v2",
                output_refs=tuple(str(value) for value in state.get("output_refs", ())),
                state=state,
                now=self.clock(),
            )
            self._log(lease, "step.succeeded", "Workflow step succeeded")
        except SimulatedCrashError as error:
            self._log(
                lease,
                "step.crashed",
                "Workflow simulated crash",
                level="CRITICAL",
                data={"error_class": type(error).__name__, "error_message": str(error)},
            )
            raise
        except Exception as error:  # Every leased failure must become inspectable.
            transient = isinstance(error, ProviderError) and error.error_class in {
                ErrorClass.RATE_LIMIT,
                ErrorClass.TRANSIENT,
            }
            retryable = transient and lease.attempt_number < self._max_attempts(lease)
            retry_seconds = (
                error.retry_after if isinstance(error, ProviderError) else None
            )
            message = f"{type(error).__name__}: {error}"
            recoverable = isinstance(
                error, (ProviderError, StructuredOutputError, AgentOutputError)
            )
            if recoverable and not retryable:
                self.kernel.checkpoint_partial(
                    lease,
                    message,
                    workspace_id=self._workspace_id(lease.target_id),
                    gap={
                        "reason": "AGENT_UNAVAILABLE",
                        "step_kind": lease.kind.value,
                        "error_class": type(error).__name__,
                        "error_message": str(error),
                        "attempt_count": lease.attempt_number,
                    },
                    now=self.clock(),
                )
                self._log(
                    lease,
                    "step.partial",
                    "Workflow step degraded to partial outcome",
                    level="WARNING",
                    data={"error_class": type(error).__name__, "error_message": str(error)},
                )
            else:
                self.kernel.checkpoint_failure(
                    lease,
                    message,
                    retryable=retryable,
                    retry_at=(
                        self.clock() + timedelta(seconds=retry_seconds or 30)
                        if retryable
                        else None
                    ),
                    now=self.clock(),
                )
                self._log(
                    lease,
                    "step.failed",
                    "Workflow step failed",
                    level="ERROR",
                    data={
                        "error_class": type(error).__name__,
                        "error_message": str(error),
                        "retryable": retryable,
                    },
                )
            if retryable:
                self._log(
                    lease,
                    "step.retry_scheduled",
                    "Workflow step retry scheduled",
                    level="WARNING",
                    data={"retry_after_seconds": retry_seconds or 30},
                )
        return True

    def _raise_simulated_crash(self, kind: StepKind) -> None:
        if self.crash_after_effect_for is kind:
            raise SimulatedCrashError("simulated crash after effect commit")

    def _max_attempts(self, lease) -> int:
        if self.engine is None:
            # Logging-only test doubles do not own durable run state.
            return lease.attempt_number + 1
        with Session(self.engine) as session:
            run = session.get(Run, lease.run_id)
            if run is None:
                raise LookupError(lease.run_id)
            return run.max_attempts

    async def _execute(self, lease) -> dict[str, Any]:
        handlers = {
            StepKind.INVENTORY: self._inventory,
            StepKind.PLAN: self._plan,
            StepKind.SCOUT: self._scout,
            StepKind.ACQUIRE: self._acquire,
            StepKind.EXTRACT: self._extract,
            StepKind.SYNTHESIZE: self._synthesize,
            StepKind.AUDIT: self._audit,
            StepKind.INTEGRATE: self._integrate,
            StepKind.SUMMARIZE: self._summarize,
            StepKind.COMPLETE: self._complete,
        }
        return await handlers[lease.kind](lease)

    def _target(self, lease):
        return next(
            target
            for target in self.kernel.get(lease.run_id).targets
            if target.id == lease.target_id
        )

    def _run_context(self, lease) -> tuple[str, dict[str, Any]]:
        with Session(self.engine) as session:
            run = session.get(Run, lease.run_id)
            target = session.get(RunTarget, lease.target_id)
            if run is None or target is None or target.run_id != lease.run_id:
                raise LookupError(lease.target_id)
            return run.objective, {**run.scope_json, **target.scope_json}

    def _objective(self, lease) -> str:
        return self._run_context(lease)[0]

    def _scope(self, lease) -> dict[str, Any]:
        return self._run_context(lease)[1]

    @staticmethod
    def _workspace_id(target_id: str) -> str:
        return f"workspace:{target_id}"

    def _workspace(self, session: Session, lease) -> ResearchWorkspace:
        workspace_id = self._workspace_id(lease.target_id)
        workspace = session.get(ResearchWorkspace, workspace_id)
        if workspace is None:
            workspace = ResearchWorkspace(
                id=workspace_id,
                run_id=lease.run_id,
                target_id=lease.target_id,
                world_id=lease.world_id,
                continuity=str(self._scope(lease).get("continuity", "unspecified")),
                era_or_timepoint=self._freshness_scope(lease)["era_or_timepoint"],
                branch_id=self._freshness_scope(lease)["branch_id"],
                conditions_key=self._freshness_scope(lease)["conditions_key"],
                brief_json={
                    "objective": self._objective(lease),
                    "scope": self._scope(lease),
                },
                status="ACTIVE",
            )
            session.add(workspace)
            session.flush()
        return workspace

    def _state(self, lease) -> dict[str, Any]:
        with Session(self.engine) as session:
            workspace = session.get(
                ResearchWorkspace, self._workspace_id(lease.target_id)
            )
            return dict(workspace.brief_json) if workspace else {}

    def _save(self, lease, **values: Any) -> dict[str, Any]:
        with Session(self.engine) as session, session.begin():
            workspace = self._workspace(session, lease)
            state = dict(workspace.brief_json)
            state.update(values)
            workspace.brief_json = state
            return state

    def _shared_research_context(
        self, lease, *, exclude_ids: set[str] | None = None
    ) -> list[dict[str, str]]:
        """Return compact, cited workspace knowledge without making it answer evidence."""

        scope = self._scope(lease)
        freshness = self._freshness_scope(lease)
        excluded = exclude_ids or set()
        with Session(self.engine) as session:
            rows = session.execute(
                select(WorkspaceKnowledgePublication, EvidenceFragment)
                .join(
                    ResearchWorkspace,
                    ResearchWorkspace.id == WorkspaceKnowledgePublication.workspace_id,
                )
                .join(
                    EvidenceFragment,
                    EvidenceFragment.id
                    == WorkspaceKnowledgePublication.evidence_fragment_id,
                )
                .where(
                    ResearchWorkspace.world_id == lease.world_id,
                    ResearchWorkspace.continuity == freshness["continuity"],
                    ResearchWorkspace.era_or_timepoint
                    == freshness["era_or_timepoint"],
                    ResearchWorkspace.branch_id == freshness["branch_id"],
                    ResearchWorkspace.conditions_key == freshness["conditions_key"],
                    EvidenceFragment.world_id == lease.world_id,
                    EvidenceFragment.continuity == freshness["continuity"],
                    EvidenceFragment.era_or_timepoint
                    == freshness["era_or_timepoint"],
                    EvidenceFragment.branch_id == freshness["branch_id"],
                    EvidenceFragment.conditions_json
                    == sorted(scope.get("conditions", ())),
                )
                .order_by(
                    WorkspaceKnowledgePublication.published_at,
                    EvidenceFragment.id,
                )
            ).all()
        context: list[dict[str, str]] = []
        seen: set[str] = set()
        for _publication, fragment in rows:
            if fragment.id in excluded or fragment.id in seen:
                continue
            seen.add(fragment.id)
            if not fragment.exact_excerpt.strip():
                continue
            context.append(
                {
                    "fragment_id": fragment.id,
                    "source_revision_id": fragment.source_revision_id,
                    "exact_excerpt": fragment.exact_excerpt[:600],
                }
            )
            if len(context) >= 20:
                break
        return context

    @staticmethod
    def _usable_research_passage(source: dict[str, Any], excerpt: str) -> bool:
        compact_excerpt = " ".join(excerpt.split())
        if len(compact_excerpt) < 16:
            return False
        source_title = " ".join(str(source.get("title", "")).split()).casefold()
        for passage in source.get("authoritative_passages", []):
            text = " ".join(str(passage.get("text", "")).split())
            if not text or text.casefold() == source_title:
                continue
            if excerpt in str(passage.get("text", "")):
                return True
        return False

    async def _model_call(self, lease, *, effect_suffix: str = "main", **kwargs):
        effect_key = f"model:{lease.step_id}:{effect_suffix}"
        output_type = kwargs["output_type"]
        with Session(self.engine) as session:
            existing = session.get(ModelStepEffect, effect_key)
            if existing is not None:
                return output_type.model_validate_json(
                    json.dumps(existing.output_json), strict=True
                )
            model_call = session.get(ModelCall, effect_key)
            if model_call is not None:
                output = output_type.model_validate_json(
                    json.dumps(model_call.response_json), strict=True
                )
            else:
                output = None
        if output is None:
            output = await self.gateway.call(
                run_id=lease.run_id,
                target_id=lease.target_id,
                world_id=lease.world_id,
                attempt_number=lease.attempt_number,
                step_kind=lease.kind.value,
                model_call_id=effect_key,
                step_id=lease.step_id,
                **kwargs,
            )
            if self.crash_after_model_call_for is lease.kind:
                raise SimulatedCrashError("simulated crash after model call commit")
        with Session(self.engine) as session, session.begin():
            if session.get(ModelStepEffect, effect_key) is None:
                model_call = session.get(ModelCall, effect_key)
                session.add(
                    ModelStepEffect(
                        effect_key=effect_key,
                        step_id=lease.step_id,
                        task=kwargs["task"],
                        prompt_version=kwargs["role_prompt"].split(":", 1)[0],
                        schema_version=output_type.__name__,
                        output_json=output.model_dump(mode="json"),
                        manifest_id=model_call.manifest_id if model_call else None,
                        model_call_id=effect_key,
                    )
                )
        return output

    async def _inventory(self, lease) -> dict[str, Any]:
        target = self._target(lease)
        scope = self._scope(lease)
        continuity = str(scope.get("continuity", "unspecified"))
        freshness = self._freshness_scope(lease)
        workspace_id = self._workspace_id(lease.target_id)
        with Session(self.engine) as session:
            world = session.get(World, target.world_id)
            if world is None:
                raise LookupError(target.world_id)
            gaps = session.scalars(
                select(ResearchGapRecord)
                .join(ResearchWorkspace)
                .where(
                    ResearchWorkspace.world_id == target.world_id,
                    ResearchWorkspace.continuity == continuity,
                    ResearchWorkspace.era_or_timepoint == freshness["era_or_timepoint"],
                    ResearchWorkspace.branch_id == freshness["branch_id"],
                    ResearchWorkspace.conditions_key == freshness["conditions_key"],
                )
            ).all()
            conflicts = session.scalars(
                select(ClaimConflict)
                .join(ResearchWorkspace)
                .where(
                    ResearchWorkspace.world_id == target.world_id,
                    ResearchWorkspace.continuity == continuity,
                    ResearchWorkspace.era_or_timepoint == freshness["era_or_timepoint"],
                    ResearchWorkspace.branch_id == freshness["branch_id"],
                    ResearchWorkspace.conditions_key == freshness["conditions_key"],
                )
            ).all()
            revisions = session.scalars(
                select(EvidenceFragment.source_revision_id).where(
                    EvidenceFragment.world_id == target.world_id,
                    EvidenceFragment.continuity == continuity,
                    EvidenceFragment.era_or_timepoint == freshness["era_or_timepoint"],
                    EvidenceFragment.branch_id == freshness["branch_id"],
                    EvidenceFragment.conditions_json
                    == sorted(scope.get("conditions", ())),
                )
            ).all()
            accepted_revisions = session.execute(
                select(CanonNode.id, CanonNodeRevision.scope_json)
                .join(CanonNodeRevision)
                .where(CanonNode.world_id == target.world_id)
            ).all()
            accepted_nodes = [
                node_id
                for node_id, revision_scope in accepted_revisions
                if str(revision_scope.get("continuity", "unspecified"))
                == freshness["continuity"]
                and str(revision_scope.get("era_or_timepoint", "unspecified"))
                == freshness["era_or_timepoint"]
                and str(revision_scope.get("branch_id", "main"))
                == freshness["branch_id"]
                and json.dumps(
                    sorted(revision_scope.get("conditions", ())),
                    separators=(",", ":"),
                )
                == freshness["conditions_key"]
            ]
            prior_workspaces = session.scalars(
                select(ResearchWorkspace).where(
                    ResearchWorkspace.world_id == target.world_id,
                    ResearchWorkspace.id != workspace_id,
                    ResearchWorkspace.continuity == continuity,
                    ResearchWorkspace.era_or_timepoint == freshness["era_or_timepoint"],
                    ResearchWorkspace.branch_id == freshness["branch_id"],
                    ResearchWorkspace.conditions_key == freshness["conditions_key"],
                )
            ).all()
            reusable = bool(accepted_nodes) and any(
                workspace.brief_json.get("objective") == self._objective(lease)
                and workspace.brief_json.get("scope") == scope
                for workspace in prior_workspaces
            )
        inventory = {
            "world": {
                "id": world.id,
                "name": world.name,
                "continuity": world.continuity,
            },
            "gap_ids": [gap.id for gap in gaps],
            "conflict_ids": [
                conflict.id for conflict in conflicts if conflict.status != "RESOLVED"
            ],
            "source_revision_ids": list(revisions),
            "accepted_node_ids": list(accepted_nodes),
            "reusable_accepted_node_ids": list(accepted_nodes) if reusable else [],
        }
        return self._save(lease, inventory=inventory, output_refs=[workspace_id])

    async def _plan(self, lease) -> dict[str, Any]:
        state = self._state(lease)
        if (
            state["inventory"]["reusable_accepted_node_ids"]
            and not state["inventory"]["gap_ids"]
        ):
            return self._save(lease, plan={"questions": []})
        scope = self._scope(lease)
        profile = self.wiki.profile_for_scope(lease.world_id, scope)
        output = await self._model_call(
            lease,
            task="research.plan",
            role_prompt=PROMPTS[StepKind.PLAN],
            payload={
                "inventory": state["inventory"],
                "focus": self._objective(lease),
                "scope": scope,
                "targeting": {
                    "keywords": list(scope.get("keywords", ())),
                    "phrases": list(scope.get("phrases", ())),
                    "section_hints": list(scope.get("section_hints", ())),
                },
                "research_capabilities": PLANNER_RESEARCH_CAPABILITIES,
                "approved_wiki_inventory": self.wiki.approved_inventory(
                    profile.id if profile is not None else None
                ),
                "cumulative_research_context": self._shared_research_context(lease),
            },
            output_type=PlannerOutput,
            context_window=self.context_window,
        )
        ids: set[str] = set()
        text: set[str] = set()
        queries: set[str] = set()
        priorities: set[int] = set()
        for item in output.questions:
            key = item.question.casefold().strip()
            if item.id in ids or key in text:
                raise AgentOutputError("duplicate plan item")
            if item.priority in priorities:
                raise AgentOutputError("duplicate plan priority")
            normalized_queries = {query.casefold().strip() for query in item.queries}
            if (
                len(normalized_queries) != len(item.queries)
                or normalized_queries & queries
            ):
                raise AgentOutputError("duplicate plan query")
            ids.add(item.id)
            priorities.add(item.priority)
            text.add(key)
            queries.update(normalized_queries)
        return self._save(lease, plan=output.model_dump(mode="json"))

    async def _rerank_leads(
        self, leads: list[dict[str, Any]], questions: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        from app.kernel.ml.types import RerankCandidate

        by_question = {str(item["id"]): item for item in questions}
        grouped: dict[str, list[dict[str, Any]]] = {}
        for lead in leads:
            grouped.setdefault(str(lead["question_id"]), []).append(lead)
        reranked: list[dict[str, Any]] = []
        for question_id, items in grouped.items():
            question = by_question.get(question_id, {})
            query = " ".join(
                (
                    str(question.get("question", "")),
                    *[str(value) for value in question.get("queries", ())],
                )
            )
            candidates = tuple(
                RerankCandidate(
                    str(item["id"]),
                    " ".join(
                        (
                            str(item.get("title", "")),
                            str(item.get("url", "")),
                        )
                    ),
                )
                for item in items
            )
            embedder = getattr(self.decision_models, "embedder", None)
            pool = candidates
            if embedder is not None:
                recalled = set(await embedder.recall(query, candidates))
                shortened = tuple(
                    candidate
                    for candidate in candidates
                    if candidate.candidate_id in recalled
                )
                if shortened:
                    pool = shortened
            ranked = await self.decision_models.reranker.rerank(query, pool)
            kept = {
                item.candidate_id
                for item in ranked
                if item.band is not DecisionBand.REJECT
            } or {item.candidate_id for item in ranked}
            order = {item.candidate_id: item.rank for item in ranked}
            ordered = sorted(
                (item for item in items if str(item["id"]) in kept),
                key=lambda item: (order.get(str(item["id"]), 10_000), item["url"]),
            )
            reranked.extend(ordered or items)
        return reranked

    async def _scout(self, lease) -> dict[str, Any]:
        state = self._state(lease)
        questions = state.get("plan", {}).get("questions", [])
        workspace_id = self._workspace_id(lease.target_id)
        scope = self._scope(lease)
        profile = self.wiki.profile_for_scope(lease.world_id, scope)
        discovery_misses: list[dict[str, str]] = []
        discovery_attempted = bool(state.get("wiki_discovery_attempted", False))
        qualified_this_scout = False
        if profile is None and not discovery_attempted:
            discovery_attempted = True
            with Session(self.engine) as session:
                world = session.get(World, lease.world_id)
            if world is None:
                raise LookupError(lease.world_id)
            discovery_query = f"{world.name} wiki"
            search = self.search.search
            parameters = inspect.signature(search).parameters
            try:
                if "run_id" in parameters or any(
                    item.kind is inspect.Parameter.VAR_KEYWORD
                    for item in parameters.values()
                ):
                    values = await search(
                        discovery_query,
                        limit=3,
                        run_id=lease.run_id,
                        target_id=lease.target_id,
                        step_id=lease.step_id,
                        world_id=lease.world_id,
                        attempt_number=lease.attempt_number,
                        step_kind=lease.kind.value,
                    )
                else:
                    values = await search(discovery_query, limit=3)
            except SearchError as error:
                discovery_misses.append(
                    {"query": discovery_query, "reason": type(error).__name__}
                )
                values = ()
            for candidate in normalize_candidates(tuple(values), 3):
                profile = await self.wiki.qualify_candidate(
                    world_id=lease.world_id,
                    scope=scope,
                    candidate=candidate,
                    policy=self.acquisition_policy,
                )
                if profile is not None:
                    qualified_this_scout = True
                    self._log(
                        lease,
                        "wiki.qualification.succeeded",
                        "Qualified target-level wiki",
                        data={"profile_id": profile.id, "canonical_url": profile.canonical_url},
                    )
                    break
            if profile is None:
                self._log(
                    lease,
                    "wiki.qualification.failed",
                    "No target-level search candidate qualified as a wiki",
                    level="WARNING",
                    data={"query": discovery_query},
                )
        elif profile is None:
            self._log(
                lease,
                "wiki.external.deferred",
                "Skipped repeated target-level wiki discovery for this workspace",
                data={"reason": "WIKI_DISCOVERY_ALREADY_ATTEMPTED"},
            )
        selections = ()
        cache_hit: bool | None = None
        if profile is not None:
            if qualified_this_scout:
                cache_hit = False
                page_count = len(self.wiki.approved_inventory(profile.id))
            else:
                refreshed = await self.wiki.refresh_inventory(
                    profile.id, self.acquisition_policy
                )
                profile = refreshed.profile
                cache_hit = refreshed.cache_hit
                page_count = refreshed.page_count
            self._log(
                lease,
                "wiki.sitemap.cache_hit" if cache_hit else "wiki.sitemap.cache_miss",
                "Wiki sitemap inventory cache lookup completed",
                data={
                    "profile_id": profile.id,
                    "page_count": page_count,
                    "sitemap_url": profile.sitemap_url,
                },
            )
            rerank_scores = await self.wiki.rerank_scores_for_questions(
                profile_id=profile.id,
                questions=tuple(questions),
            )
            selections = self.wiki.select_and_enqueue(
                profile_id=profile.id,
                workspace_id=workspace_id,
                questions=tuple(questions),
                rerank_scores=rerank_scores or None,
            )
            self._log(
                lease,
                "wiki.inventory.selected",
                "Selected approved wiki inventory pages",
                data={
                    "profile_id": profile.id,
                    "selection_count": len(selections),
                    "queue_ids": [item.queue_id for item in selections],
                },
            )
        pending_wiki_pages = self.wiki.pending_queue_count(workspace_id)
        strategy = decide_source_strategy(
            SourceStrategyInputs(
                wiki_qualified=profile is not None,
                pending_wiki_pages=pending_wiki_pages,
                wiki_discovery_attempted=discovery_attempted,
                external_recovery_allowed=False,
            )
        )
        defer_external = strategy.outcome == "USE_WIKI_INVENTORY"
        if defer_external:
            self._log(
                lease,
                "wiki.external.deferred",
                "Deferred external discovery while relevant wiki pages remain",
                data={"reason": "RELEVANT_WIKI_QUEUE", "queue_count": len(selections)},
            )
        elif questions:
            self._log(
                lease,
                "wiki.external.deferred",
                "External recovery is disabled without an explicit configured policy",
                data={
                    "reason": "NO_EXTERNAL_RECOVERY_POLICY",
                    "strategy": strategy.outcome,
                },
            )
        with Session(self.engine) as session, session.begin():
            self._workspace(session, lease)
            for rank, selection in enumerate(selections, 1):
                for question_id in selection.question_ids:
                    lead_id = _stable(
                        "lead", workspace_id, question_id, selection.canonical_url
                    )
                    if session.get(SearchLead, lead_id) is not None:
                        continue
                    session.add(
                        SearchLead(
                            id=lead_id,
                            workspace_id=workspace_id,
                            question_id=question_id,
                            query=f"wiki-inventory:{profile.id if profile else ''}",
                            canonical_url=selection.canonical_url,
                            title=selection.title,
                            snippet="",
                            rank=rank,
                            source_class=(
                                profile.source_class if profile is not None else "SECONDARY"
                            ),
                            publisher=profile.publisher if profile is not None else None,
                            lineage_id=profile.lineage_id if profile is not None else None,
                        )
                    )
            leads = session.scalars(
                select(SearchLead)
                .where(
                    SearchLead.workspace_id == workspace_id,
                    SearchLead.question_id.in_([item["id"] for item in questions]),
                )
                .order_by(SearchLead.rank, SearchLead.canonical_url)
            ).all()
            payload = [
                {
                    "id": lead.id,
                    "url": lead.canonical_url,
                    "question_id": lead.question_id,
                    "source_class": lead.source_class,
                    "publisher": lead.publisher,
                    "lineage_id": lead.lineage_id,
                    "support_role": "LEAD_ONLY",
                    "title": lead.title,
                    "wiki_queue_id": next(
                        (
                            item.queue_id
                            for item in selections
                            if item.canonical_url == lead.canonical_url
                        ),
                        None,
                    ),
                    "inventory_page_id": next(
                        (
                            item.inventory_page_id
                            for item in selections
                            if item.canonical_url == lead.canonical_url
                        ),
                        None,
                    ),
                }
                for lead in leads
            ]
        if self.decision_models is not None and payload:
            payload = await self._rerank_leads(payload, questions)
        return self._save(
            lease,
            leads=payload,
            search_misses=discovery_misses,
            wiki_profile_id=profile.id if profile is not None else None,
            wiki_inventory_cache_hit=cache_hit,
            external_work_deferred=defer_external,
            wiki_discovery_attempted=discovery_attempted,
        )

    async def _snapshot_acquisition_url(
        self, url: str
    ) -> tuple[object | None, str | None]:
        snapshot = getattr(self.acquisition, "policy_snapshot", None)
        if snapshot is None:
            return None, "UrlPolicyError"
        try:
            candidate = await snapshot(url, self.acquisition_policy)
        except Exception as error:
            return None, type(error).__name__
        if not getattr(candidate, "resolved_addresses", ()):
            return None, "UrlPolicyError"
        return candidate, None

    async def _acquisition_placements(
        self, urls: tuple[str, ...]
    ) -> tuple[set[str], dict[str, str]]:
        fetch_ids: set[str] = set()
        failures: dict[str, str] = {}
        validate = getattr(self.acquisition, "validate_url", None)
        for url in urls:
            if validate is None:
                failures[url] = "UrlPolicyError"
                continue
            try:
                await validate(url, self.acquisition_policy)
            except Exception as error:
                failures[url] = type(error).__name__
                continue
            fetch_ids.add(url)
        return fetch_ids, failures

    async def _acquire(self, lease) -> dict[str, Any]:
        acquired = []
        misses = []
        scope = self._scope(lease)
        results_by_url = {}
        failures_by_url = {}
        queue_statuses: dict[str, str] = {}
        leads = self._state(lease).get("leads", [])
        unique_urls = tuple(dict.fromkeys(lead["url"] for lead in leads))
        fetch_ids, blocked = await self._acquisition_placements(unique_urls)
        failures_by_url.update(blocked)
        for lead in leads:
            url = lead["url"]
            if url not in fetch_ids:
                failures_by_url.setdefault(url, "UrlPolicyError")
            if url not in results_by_url and url not in failures_by_url:
                try:
                    results_by_url[url] = await self.acquisition.acquire(
                        url,
                        self.acquisition_policy,
                        idempotency_key=f"{lease.target_id}:{lead['id']}",
                        attempt_id=str(lease.attempt_number),
                        step_id=lease.step_id,
                        run_id=lease.run_id,
                        target_id=lease.target_id,
                        world_id=lease.world_id,
                        attempt_number=lease.attempt_number,
                        step_kind=lease.kind.value,
                        source_class=lead["source_class"],
                        publisher=lead.get("publisher"),
                        lineage_id=lead.get("lineage_id"),
                        keywords=tuple(scope.get("keywords", ())),
                        exact_phrases=tuple(scope.get("phrases", ())),
                        section_hints=tuple(scope.get("section_hints", ())),
                    )
                except Exception as error:
                    failures_by_url[url] = type(error).__name__
            if url in failures_by_url:
                if lead.get("wiki_queue_id"):
                    queue_statuses[str(lead["wiki_queue_id"])] = "ACQUISITION_FAILED"
                misses.append(
                    {
                        "lead_id": lead["id"],
                        "question_id": lead["question_id"],
                        "status": "ACQUISITION_FAILED",
                        "reason": failures_by_url[url],
                    }
                )
                continue
            result = results_by_url[url]
            if result.targeting_status == "NO_RELEVANT_PASSAGE":
                if lead.get("wiki_queue_id"):
                    queue_statuses[str(lead["wiki_queue_id"])] = "NO_RELEVANT_PASSAGE"
                misses.append(
                    {
                        "lead_id": lead["id"],
                        "question_id": lead["question_id"],
                        "status": "NO_RELEVANT_PASSAGE",
                        "reason": "NO_RELEVANT_PASSAGE",
                        "revision_id": result.revision_id,
                    }
                )
                continue
            if lead.get("wiki_queue_id"):
                queue_statuses[str(lead["wiki_queue_id"])] = "ACQUIRED"
            acquired.append(
                {
                    "lead_id": lead["id"],
                    "question_id": lead["question_id"],
                    "source_id": result.source_id,
                    "revision_id": result.revision_id,
                    "blob_hash": result.blob_hash,
                    "content_type": result.content_type,
                    "extract": result.extract,
                    "deterministic_blob_hash": result.deterministic_blob_hash,
                    "readability_blob_hash": result.readability_blob_hash,
                    "targeting_status": result.targeting_status,
                    "preprocessing_status": result.preprocessing_status,
                    "authoritative_passages": list(result.authoritative_passages),
                    "readability_text": result.readability_text,
                    "title": lead.get("title", ""),
                    "inventory_page_id": lead.get("inventory_page_id"),
                }
            )
        if queue_statuses:
            self.wiki.mark_queue_terminal(queue_statuses)
        return self._save(lease, acquired=acquired, acquisition_misses=misses)

