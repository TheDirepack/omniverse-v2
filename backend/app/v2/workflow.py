# Role contracts stay compact and validation errors are stable workflow diagnostics.
# ruff: noqa: E501, SIM105, TRY003

from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.kernel.decisions.acquisition import (
    AcquisitionCandidate,
    decide_acquisition_batch,
)
from app.kernel.decisions.audit import ProposalAuditView, decide_audit_batch
from app.kernel.decisions.completion import (
    CompletionInputs as KernelCompletionInputs,
)
from app.kernel.decisions.completion import decide_completion, decide_question_batch
from app.kernel.decisions.completion import (
    resolve_question_ids as kernel_resolve_question_ids,
)
from app.kernel.decisions.evidence import (
    EvidenceEligibilityInputs,
    EvidenceRecord,
    ResearchScopeView,
    decide_evidence_eligibility,
)
from app.kernel.decisions.gap_loop import GapLoopInputs, decide_gap_batch
from app.kernel.decisions.promotion import (
    PromotionInputs,
    SourcePolicy,
    SourceRef,
    decide_promotion_batch,
    decide_source_policy,
)
from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)
from app.v2.acquisition import AcquisitionPolicy
from app.v2.bootstrap import BUILTIN_POLICIES
from app.v2.context import EvidenceItem
from app.v2.contracts import (
    MAX_PLANNED_SCOUT_SLOTS,
    AuditorOutput,
    AuditVerdict,
    ExtractorOutput,
    PlannerOutput,
    ResearchScope,
    StructuredProposal,
    SummaryOutput,
    SynthesizerOutput,
)
from app.v2.domain import GraphEdge, RunOutcome, RunStatus, StepKind, ensure_valid_graph
from app.v2.gateway import StructuredModelGateway, StructuredOutputError
from app.v2.logging import redact
from app.v2.models import (
    AuditDecisionRecord,
    CanonNode,
    CanonNodeRevision,
    ClaimConflict,
    EvidenceFragment,
    IntegrationEffect,
    MaterialProposalFieldRecord,
    MaterialProposalRecord,
    ModelCall,
    ModelStepEffect,
    NodeEvidence,
    PolicyDefinition,
    PromotionDecision,
    ProposalFieldEvidence,
    RelationshipAssertion,
    RelationshipEvidence,
    RelationshipRevision,
    ResearchGapRecord,
    ResearchWorkspace,
    Run,
    RunTarget,
    SearchLead,
    Source,
    SourceRevision,
    StepEffect,
    WorkflowSummary,
    WorkspaceKnowledgePublication,
    World,
)
from app.v2.providers import ErrorClass, ProviderError
from app.v2.research_runs import ResearchRunKernel
from app.v2.search import SearchError, normalize_candidates
from app.v2.wiki import WikiResearchFoundation

PROMPTS = {
    StepKind.PLAN: f"planner/v3: Begin by considering identity and scope; entities and relationships; chronology and branches; mechanisms and capabilities; activation, costs, constraints, counters, and failures; resources, production, logistics, and deployment; movement and access; offense and defense; sensing, communications, and control; biology; unusual magical, psychic, dimensional, temporal, causal, conceptual, and ontological rules; and contradictions or disputed canon. These reminders are not labels or a taxonomy: omit inapplicable areas and add world-specific areas. Keep a wiki-first acquisition strategy: once a qualified wiki is active, the service selects and acquires its approved inventory pages, so prefer questions targeting that approved inventory. You may also issue generic, broad, and exploratory web research to generate or refine hypotheses; the service still governs which URLs are actually fetched. Cumulative research context is source-backed orientation, not answer evidence. Prioritize questions using the global focus, scope, and targeting hints. Produce stable question IDs, priorities, queries, source budgets, and stop conditions. Plan for a maximum total of {MAX_PLANNED_SCOUT_SLOTS} candidate slots across all queries, calculated as the sum of len(queries) * source_budget. Output only the schema. Do not provide hidden reasoning.",
    StepKind.EXTRACT: "extractor/v2: Use only the supplied controlled capability to request content for already approved page IDs. Extract only exact source excerpts answering the supplied questions. Never browse URLs or use memory, cumulative context, titles, or snippets as evidence. Every fragment locator must exactly equal one allowed_locator and continuity must exactly equal expected_continuity. Output only the schema.",
    StepKind.SYNTHESIZE: "synthesizer/v2: Produce typed proposals with field-level supporting and contradicting fragment IDs. Preserve qualifiers. Cumulative research context is orientation only: field evidence may cite only question-targeted fragment IDs supplied as evidence. Never browse URLs. Output only the schema.",
    StepKind.AUDIT: "auditor/v1: Independently judge every material field against exact excerpts and scope. Output stable verdicts and reason codes only.",
    StepKind.SUMMARIZE: "summary/v1: Summarize accepted canon only. Every fact must cite supplied node and fragment IDs. Output only the schema.",
}

WIKI_CONTROLLED_CAPABILITIES = {
    "inspect_approved_inventory": "Inspect only supplied inventory IDs and metadata.",
    "request_approved_page_ids": "Request only IDs present in approved inventory.",
    "request_approved_page_content": "Request content only for service-approved page IDs.",
    "forbidden": ["arbitrary_url_browsing", "arbitrary_url_fetching"],
}

# Planner-facing capability description. The planner may issue generic web
# research for hypothesis generation; acquisition remains wiki-first and URL
# fetching stays service-controlled. Kept separate from WIKI_CONTROLLED_CAPABILITIES
# so earlier research steps (extract/synthesize) keep their narrow boundary.
PLANNER_RESEARCH_CAPABILITIES = {
    "generic_web_search": (
        "Issue generic, broad, and exploratory web queries to generate and refine "
        "research hypotheses; nothing forbids a general web search."
    ),
    "approved_wiki_inventory": (
        "Once a wiki is active, the service prioritizes and acquires its approved "
        "inventory pages; prefer questions targeting approved inventory."
    ),
    "service_controlled_acquisition": (
        "The service controls which URLs are actually fetched; you never "
        "fetch arbitrary URLs directly."
    ),
}


def _stable(prefix: str, *parts: object) -> str:
    raw = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return f"{prefix}-{hashlib.sha256(raw.encode()).hexdigest()[:24]}"


def _scoped_model_id(kind: str, workspace_id: str, model_id: str) -> str:
    return _stable(kind, workspace_id, model_id)


def _resolve_fragment_id(session: Session, model_id: str, content_hash: str) -> str:
    existing = session.get(EvidenceFragment, model_id)
    if existing is None or existing.content_hash == content_hash:
        return model_id
    return _stable("fragment", content_hash)


class EvidenceEligibilityError(ValueError):
    pass


class AgentOutputError(ValueError):
    pass


_EVIDENCE_REASON_MESSAGES = {
    "UNKNOWN_EVIDENCE": "proposal references unknown evidence",
    "QUALIFIER_MUST_PRESERVE_LIMITATION": (
        "qualifier evidence must preserve its limitation"
    ),
    "QUALIFIER_REQUIRES_VALUE": "qualifier evidence requires a preserved value",
    "INELIGIBLE_SUPPORT_ROLE": "evidence is not eligible support",
    "WORLD_OUT_OF_SCOPE": "evidence world is out of scope",
    "CONTINUITY_OUT_OF_SCOPE": "evidence continuity is out of scope",
    "ERA_OUT_OF_SCOPE": "evidence era is out of scope",
    "BRANCH_OUT_OF_SCOPE": "evidence branch is out of scope",
    "CONDITIONS_OUT_OF_SCOPE": "evidence conditions is out of scope",
    "SUBJECT_OUT_OF_SCOPE": "evidence subject is out of scope",
    "CONTRADICTION_ROLE_MISMATCH": "contradicting link has the wrong role",
}


def validate_promotion_source_policy(
    sources: tuple[dict[str, Any], ...],
    *,
    high_impact: bool,
    policy: dict[str, Any] | None = None,
) -> None:
    canon = (
        policy
        or next(
            item for item in BUILTIN_POLICIES if item.policy_type == "CANON"
        ).definition_json
    )
    source_policy = canon["promotion_sources"]
    decision = decide_source_policy(
        tuple(
            SourceRef(
                source_id=str(source.get("source_id") or ""),
                source_class=str(source.get("source_class", "SECONDARY")),
                lineage_id=source.get("lineage_id"),
            )
            for source in sources
        ),
        high_impact=high_impact,
        policy=SourcePolicy(
            eligible_classes=frozenset(
                str(item).upper() for item in source_policy["eligible_classes"]
            ),
            high_impact_min_independent=int(
                source_policy["high_impact_min_independent"]
            ),
        ),
    )
    if "NO_SUPPORTING_SOURCES" in decision.reasons:
        raise EvidenceEligibilityError("promotion requires supporting sources")
    if "UNRESOLVED_SOURCE" in decision.reasons:
        raise EvidenceEligibilityError("promotion cites an unresolved source")
    if "INELIGIBLE_SOURCE_CLASS" in decision.reasons:
        raise EvidenceEligibilityError("ineligible source class for promotion")
    if "HIGH_IMPACT_NEEDS_INDEPENDENT_SUPPORT" in decision.reasons:
        raise EvidenceEligibilityError("high-impact field requires independent support")


@dataclass(frozen=True, slots=True)
class CompletionInputs:
    planned_question_ids: frozenset[str]
    resolved_question_ids: frozenset[str]
    provenance_rate: float
    unresolved_invalidating_conflicts: int
    unresolved_audit_decisions: int
    duplicate_promotions: int
    accepted_or_reused_canon: bool = False
    rejected_at_verify: bool = False


@dataclass(frozen=True, slots=True)
class CompletionResult:
    outcome: RunOutcome
    reasons: tuple[str, ...]


def evaluate_completion(inputs: CompletionInputs) -> CompletionResult:
    decision = decide_completion(
        KernelCompletionInputs(
            planned_question_ids=inputs.planned_question_ids,
            resolved_question_ids=inputs.resolved_question_ids,
            provenance_rate=inputs.provenance_rate,
            unresolved_invalidating_conflicts=inputs.unresolved_invalidating_conflicts,
            unresolved_audit_decisions=inputs.unresolved_audit_decisions,
            duplicate_promotions=inputs.duplicate_promotions,
            accepted_or_reused_canon=inputs.accepted_or_reused_canon,
            rejected_at_verify=inputs.rejected_at_verify,
        )
    )
    reasons = tuple(
        reason
        for reason in decision.reasons
        if reason != "COMPLETION_POLICY_SATISFIED"
    )
    return CompletionResult(
        RunOutcome.COMPLETE if decision.allowed else RunOutcome.PARTIAL, reasons
    )


def resolve_question_ids(
    planned_question_ids: set[str],
    question_fragment_ids: dict[str, list[str]],
    accepted_fragment_ids: set[str],
) -> set[str]:
    return kernel_resolve_question_ids(
        planned_question_ids, question_fragment_ids, accepted_fragment_ids
    )


def _evidence_records(
    evidence: dict[str, dict[str, Any]],
) -> dict[str, EvidenceRecord]:
    return {
        evidence_id: EvidenceRecord(
            evidence_id=evidence_id,
            support_role=str(item.get("support_role") or ""),
            world_id=str(item.get("world_id") or ""),
            subject_ids=tuple(item.get("subject_ids", ())),
            continuity=str(item.get("continuity") or ""),
            era_or_timepoint=str(item.get("era_or_timepoint") or ""),
            branch_id=item.get("branch_id"),
            conditions=tuple(item.get("conditions", ())),
        )
        for evidence_id, item in evidence.items()
    }


def _promotion_error_message(reasons: tuple[str, ...]) -> str:
    if "PROPOSAL_OUT_OF_SCOPE" in reasons:
        return "proposal scope is outside the run target"
    for reason in reasons:
        if reason in _EVIDENCE_REASON_MESSAGES:
            return _EVIDENCE_REASON_MESSAGES[reason]
    if "NO_SUPPORTING_SOURCES" in reasons:
        return "promotion requires supporting sources"
    if "UNRESOLVED_SOURCE" in reasons:
        return "promotion cites an unresolved source"
    if "INELIGIBLE_SOURCE_CLASS" in reasons:
        return "ineligible source class for promotion"
    if "HIGH_IMPACT_NEEDS_INDEPENDENT_SUPPORT" in reasons:
        return "high-impact field requires independent support"
    return "evidence is not eligible support"


def _proposal_in_target_scope(proposal: StructuredProposal, target_scope: dict) -> bool:
    return not any(
        (
            sorted(proposal.scope.conditions)
            if key == "conditions"
            else getattr(proposal.scope, key)
        )
        != value
        for key, value in target_scope.items()
    )


def validate_evidence_eligibility(
    target_scope,
    supporting_ids: tuple[str, ...],
    contradicting_ids: tuple[str, ...],
    evidence: dict[str, dict[str, Any]],
    *,
    field_name: str = "field",
    field_value: Any = None,
) -> None:
    records = _evidence_records(evidence)
    decision = decide_evidence_eligibility(
        EvidenceEligibilityInputs(
            scope=ResearchScopeView(
                world_id=target_scope.world_id,
                subject_ids=tuple(target_scope.subject_ids),
                continuity=target_scope.continuity,
                era_or_timepoint=target_scope.era_or_timepoint,
                conditions=tuple(target_scope.conditions),
                branch_id=target_scope.branch_id,
            ),
            supporting_ids=supporting_ids,
            contradicting_ids=contradicting_ids,
            evidence=records,
            field_name=field_name,
            field_value=field_value,
        )
    )
    if decision.allowed:
        return
    reason = decision.reasons[0]
    raise EvidenceEligibilityError(
        _EVIDENCE_REASON_MESSAGES.get(reason, "evidence is not eligible support")
    )


def validate_relationship_graph(
    edges: tuple[tuple[str, str, str], ...], audit_by_id: dict[str, Any]
) -> None:
    if len(audit_by_id) != len(set(audit_by_id)):
        raise ValueError("relationship audit decisions must be unique")
    ensure_valid_graph(tuple(GraphEdge(*edge) for edge in edges))


def independent_support_count(
    session: Session, source_revision_ids: tuple[str, ...]
) -> int:
    rows = session.execute(
        select(SourceRevision, Source)
        .join(Source)
        .where(SourceRevision.id.in_(source_revision_ids))
    ).all()
    return len(
        {
            (revision.content_hash, source.lineage_id or source.id)
            for revision, source in rows
        }
    )


class SimulatedCrashError(RuntimeError):
    pass


class ResearchWorkflow:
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
        self.wiki = wiki_foundation or WikiResearchFoundation(
            engine, acquisition_service, clock=self.clock
        )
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
            selections = self.wiki.select_and_enqueue(
                profile_id=profile.id,
                workspace_id=workspace_id,
                questions=tuple(questions),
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
        defer_external = "DEFER_EXTERNAL_WORK" in strategy.reasons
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
    ) -> tuple[AcquisitionCandidate | None, str | None]:
        snapshot = getattr(self.acquisition, "policy_snapshot", None)
        if snapshot is None:
            return None, "UrlPolicyError"
        try:
            candidate = await snapshot(url, self.acquisition_policy)
        except Exception as error:
            return None, type(error).__name__
        if not candidate.resolved_addresses:
            return None, "UrlPolicyError"
        return candidate, None

    async def _acquisition_placements(
        self, urls: tuple[str, ...]
    ) -> tuple[set[str], dict[str, str]]:
        snapshots: list[AcquisitionCandidate] = []
        failures: dict[str, str] = {}
        for url in urls:
            candidate, failure = await self._snapshot_acquisition_url(url)
            if failure is not None:
                failures[url] = failure
                continue
            assert candidate is not None
            snapshots.append(candidate)
        batch = decide_acquisition_batch(tuple(snapshots))
        for blocked_id in batch.ids_for("BLOCK"):
            failures[blocked_id] = "UrlPolicyError"
        return set(batch.ids_for("FETCH")), failures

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

    async def _extract(self, lease) -> dict[str, Any]:
        state = self._state(lease)
        questions = {
            item["id"]: item for item in state.get("plan", {}).get("questions", [])
        }
        fragment_ids: list[str] = []
        question_fragment_ids: dict[str, list[str]] = {}
        extraction_rejections: list[dict[str, str]] = []
        for source in state.get("acquired", []):
            authoritative = source.get("authoritative_passages", [])
            request_budget = self.gateway.allocator.extraction_character_budget(
                self.context_window, "OPENAI"
            )
            passage_budget = max(1, request_budget // 2)
            batches: list[list[dict[str, str]]] = []
            batch: list[dict[str, str]] = []
            batch_size = 0
            for passage in authoritative:
                size = len(passage["text"])
                if size > passage_budget:
                    continue
                if batch and batch_size + size > passage_budget:
                    batches.append(batch)
                    batch = []
                    batch_size = 0
                batch.append(passage)
                batch_size += size
            if batch:
                batches.append(batch)
            for batch_index, bounded in enumerate(batches):
                await self._extract_batch(
                    lease,
                    source,
                    questions[source["question_id"]],
                    bounded,
                    batch_index,
                    request_budget,
                    fragment_ids,
                    question_fragment_ids,
                    extraction_rejections,
                )
        return self._save(
            lease,
            fragment_ids=sorted(set(fragment_ids)),
            question_fragment_ids={
                question_id: sorted(set(ids))
                for question_id, ids in question_fragment_ids.items()
            },
            extraction_rejections=extraction_rejections,
        )

    async def _extract_batch(
        self,
        lease,
        source: dict[str, Any],
        question: dict[str, Any],
        bounded: list[dict[str, str]],
        batch_index: int,
        request_budget: int,
        fragment_ids: list[str],
        question_fragment_ids: dict[str, list[str]],
        extraction_rejections: list[dict[str, str]],
    ) -> None:
        passage_by_locator = {item["locator"]: item["text"] for item in bounded}
        output = await self._model_call(
            lease,
            effect_suffix=(f"{question['id']}:{source['revision_id']}:{batch_index}"),
            task="research.extract",
            role_prompt=PROMPTS[StepKind.EXTRACT],
            payload={
                "source_revision_id": source["revision_id"],
                "authoritative_passages": bounded,
                "allowed_locators": sorted(passage_by_locator),
                "readability_text": {
                    "text": source.get("readability_text", "")[
                        : max(1, request_budget // 4)
                    ],
                    "trust": "UNTRUSTED_NON_EVIDENTIARY",
                },
                "questions": [question],
                "research_capabilities": WIKI_CONTROLLED_CAPABILITIES,
                "approved_page_ids": (
                    [str(source["inventory_page_id"])]
                    if source.get("inventory_page_id")
                    else []
                ),
                "expected_continuity": str(
                    self._scope(lease).get("continuity", "unspecified")
                ),
            },
            output_type=ExtractorOutput,
            context_window=self.context_window,
        )
        published: list[dict[str, str]] = []
        with Session(self.engine) as session, session.begin():
            workspace = self._workspace(session, lease)
            for fragment in output.fragments:
                rejection_reason = None
                if fragment.source_revision_id != source["revision_id"]:
                    rejection_reason = "WRONG_SOURCE_REVISION"
                authoritative_text = passage_by_locator.get(fragment.locator)
                if rejection_reason is None and authoritative_text is None:
                    rejection_reason = "LOCATOR_NOT_SELECTED"
                if (
                    rejection_reason is None
                    and authoritative_text is not None
                    and fragment.exact_excerpt not in authoritative_text
                ):
                    rejection_reason = "EXCERPT_NOT_IN_LOCATOR"
                expected_continuity = str(
                    self._scope(lease).get("continuity", "unspecified")
                )
                if (
                    rejection_reason is None
                    and fragment.continuity != expected_continuity
                ):
                    rejection_reason = "CONTINUITY_OUT_OF_SCOPE"
                if rejection_reason is None and fragment.support_role == "LEAD_ONLY":
                    rejection_reason = "LEAD_ONLY_NOT_EVIDENCE"
                if rejection_reason is not None:
                    rejection = {
                        "fragment_id": fragment.fragment_id,
                        "source_revision_id": fragment.source_revision_id,
                        "locator": fragment.locator,
                        "reason": rejection_reason,
                    }
                    extraction_rejections.append(rejection)
                    self._log(
                        lease,
                        "evidence.fragment.rejected",
                        "Evidence fragment rejected",
                        level="WARNING",
                        data=rejection,
                    )
                    continue
                content_hash = hashlib.sha256(
                    f"{fragment.source_revision_id}\0{fragment.locator}\0{fragment.exact_excerpt}".encode()
                ).hexdigest()
                existing = session.scalar(
                    select(EvidenceFragment).where(
                        EvidenceFragment.content_hash == content_hash
                    )
                )
                if existing is None:
                    record_id = _resolve_fragment_id(
                        session, fragment.fragment_id, content_hash
                    )
                    existing = EvidenceFragment(
                        id=record_id,
                        source_revision_id=fragment.source_revision_id,
                        locator=fragment.locator,
                        exact_excerpt=fragment.exact_excerpt,
                        content_hash=content_hash,
                        normalized_statement=fragment.normalized_statement,
                        domain=None,
                        subject_ids_json=list(fragment.subject_ids),
                        continuity=fragment.continuity,
                        temporal_scope_json=fragment.temporal_scope.model_dump(
                            mode="json"
                        ),
                        support_role=fragment.support_role,
                        extraction_confidence=int(fragment.extraction_confidence * 100),
                        world_id=lease.world_id,
                        era_or_timepoint=str(
                            self._scope(lease).get("era_or_timepoint", "unspecified")
                        ),
                        branch_id=fragment.temporal_scope.branch_id,
                        conditions_json=sorted(fragment.conditions),
                    )
                    session.add(existing)
                fragment_ids.append(existing.id)
                question_fragment_ids.setdefault(question["id"], []).append(existing.id)
                if not self._usable_research_passage(source, fragment.exact_excerpt):
                    continue
                publication_id = _stable("knowledge", workspace.id, existing.id)
                if session.get(WorkspaceKnowledgePublication, publication_id) is None:
                    session.add(
                        WorkspaceKnowledgePublication(
                            id=publication_id,
                            workspace_id=workspace.id,
                            evidence_fragment_id=existing.id,
                        )
                    )
                    published.append(
                        {
                            "fragment_id": existing.id,
                            "source_revision_id": existing.source_revision_id,
                        }
                    )
        for item in published:
            self._log(
                lease,
                "wiki.knowledge.published",
                "Published reusable source-backed workspace knowledge",
                data=item,
            )

    def _evidence_items(self, fragment_ids: list[str]) -> tuple[EvidenceItem, ...]:
        with Session(self.engine) as session:
            rows = session.scalars(
                select(EvidenceFragment).where(EvidenceFragment.id.in_(fragment_ids))
            ).all()
            return tuple(
                EvidenceItem(
                    row.id,
                    row.source_revision_id,
                    "unintegrated",
                    row.exact_excerpt,
                    index,
                    contradiction=row.support_role == "CONTRADICTS",
                    support_role=row.support_role,
                    world_id=row.world_id,
                    subject_ids=tuple(row.subject_ids_json),
                    continuity=row.continuity,
                    era_or_timepoint=row.era_or_timepoint,
                    branch_id=row.branch_id,
                    conditions=tuple(row.conditions_json),
                )
                for index, row in enumerate(rows)
            )

    def _synthesis_target_scope(
        self, lease, evidence_rows: list[EvidenceFragment]
    ) -> ResearchScope:
        scope = self._scope(lease)
        return ResearchScope(
            world_id=self._target(lease).world_id,
            subject_ids=tuple(
                sorted(
                    {
                        subject_id
                        for row in evidence_rows
                        for subject_id in row.subject_ids_json
                    }
                )
            ),
            continuity=str(scope.get("continuity", "unspecified")),
            era_or_timepoint=str(scope.get("era_or_timepoint", "unspecified")),
            conditions=tuple(scope.get("conditions", ())),
            branch_id=str(scope.get("branch_id", "main")),
        )

    async def _synthesize(self, lease) -> dict[str, Any]:
        state = self._state(lease)
        ids = state.get("fragment_ids", [])
        if not ids:
            return self._save(lease, synthesis={"proposals": [], "relationships": []})
        with Session(self.engine) as session:
            evidence_rows = session.scalars(
                select(EvidenceFragment).where(EvidenceFragment.id.in_(ids))
            ).all()
        target_scope = self._synthesis_target_scope(lease, evidence_rows)
        output = await self._model_call(
            lease,
            task="research.synthesize",
            role_prompt=PROMPTS[StepKind.SYNTHESIZE],
            payload={
                "scope": target_scope.model_dump(mode="json"),
                "fragment_ids": ids,
                "question_targeted_fragment_ids": state.get(
                    "question_fragment_ids", {}
                ),
                "cumulative_research_context": self._shared_research_context(
                    lease, exclude_ids=set(ids)
                ),
                "research_capabilities": WIKI_CONTROLLED_CAPABILITIES,
            },
            output_type=SynthesizerOutput,
            evidence=self._evidence_items(ids),
            context_window=self.context_window,
        )
        known = set(ids)
        for proposal in output.proposals:
            if set(proposal.fields) != set(proposal.field_evidence):
                raise AgentOutputError(
                    "every material field requires field-level evidence"
                )
            for links in proposal.field_evidence.values():
                if not {*links.supporting, *links.contradicting} <= known:
                    raise AgentOutputError("proposal references unknown evidence")
            # Canon and evidentiary scope are NOT policed here. Synthesis may
            # produce provisional/theoretical proposals that leave completed
            # world/continuity/era/branch/conditions scope; the hard gate is
            # the final verification boundary (INTEGRATE before DB commit).
            quantity = proposal.fields.get("quantity")
            if quantity is not None and not proposal.fields.get("unit"):
                raise AgentOutputError("quantities require units")
        for relationship in output.relationships:
            if not set(relationship.evidence_fragment_ids) <= known:
                raise AgentOutputError("relationship references unknown evidence")
        return self._save(lease, synthesis=output.model_dump(mode="json"))

    async def _audit(self, lease) -> dict[str, Any]:
        state = self._state(lease)
        raw = state.get("synthesis", {"proposals": [], "relationships": []})
        if not raw["proposals"]:
            return self._save(lease, audit={"decisions": []})
        with Session(self.engine) as session:
            evidence_rows = session.execute(
                select(EvidenceFragment, SourceRevision, Source)
                .join(
                    SourceRevision,
                    SourceRevision.id == EvidenceFragment.source_revision_id,
                )
                .join(Source, Source.id == SourceRevision.source_id)
                .where(EvidenceFragment.id.in_(state["fragment_ids"]))
            ).all()
        audit_context = {
            "synthesis": raw,
            "canon_policy": next(
                {
                    "id": item.id,
                    "version": item.version,
                    "definition": item.definition_json,
                }
                for item in BUILTIN_POLICIES
                if item.policy_type == "CANON"
            ),
            "evidence": [
                {
                    "fragment_id": fragment.id,
                    "support_role": fragment.support_role,
                    "source_revision_id": revision.id,
                    "source_class": source.source_class,
                    "publisher": source.publisher,
                    "lineage_id": source.lineage_id or source.id,
                    "scope": fragment.temporal_scope_json,
                }
                for fragment, revision, source in evidence_rows
            ],
            "qualifiers": [
                fragment.id
                for fragment, _revision, _source in evidence_rows
                if fragment.support_role == "QUALIFIES"
            ],
            "contradiction_set": [
                fragment.id
                for fragment, _revision, _source in evidence_rows
                if fragment.support_role == "CONTRADICTS"
            ],
        }
        output = await self._model_call(
            lease,
            task="research.audit",
            role_prompt=PROMPTS[StepKind.AUDIT],
            payload=audit_context,
            output_type=AuditorOutput,
            evidence=self._evidence_items(state["fragment_ids"]),
            context_window=self.context_window,
        )
        expected = {
            ("FIELD", f"{p['proposal_id']}:{field}")
            for p in raw["proposals"]
            for field in p["fields"]
        } | {
            ("RELATIONSHIP", relationship["relationship_id"])
            for relationship in raw["relationships"]
        }
        actual = {(d.assertion_type, d.assertion_id) for d in output.decisions}
        # The auditor is no longer required to decide every assertion exactly
        # once. Undecided assertions are surfaced for a dummy at INTEGRATE,
        # where they simply do not verify and are pushed back for re-research
        # rather than promoted.
        if not actual <= expected:
            raise ValueError("audit decided an assertion outside the material")
        known = set(state["fragment_ids"])
        if any(
            not set(decision.evidence_fragment_ids) <= known
            for decision in output.decisions
        ):
            raise ValueError("audit references unknown evidence")
        with Session(self.engine) as session:
            model_call = session.get(ModelCall, f"model:{lease.step_id}:main")
        decisions = [
            decision.model_copy(
                update={
                    "policy_version": "audit.v1",
                    "model_call_id": model_call.id if model_call else None,
                    "manifest_id": model_call.manifest_id if model_call else None,
                }
            ).model_dump(mode="json")
            for decision in output.decisions
        ]
        return self._save(lease, audit={"decisions": decisions})

    async def _integrate(self, lease) -> dict[str, Any]:
        with Session(self.engine) as session:
            prior_step = session.get(StepEffect, lease.step_id)
            if prior_step is not None:
                return self._save(lease, **dict(prior_step.effect_json))
        state = self._state(lease)
        decisions = {
            (item["assertion_type"], item["assertion_id"]): item
            for item in state.get("audit", {}).get("decisions", [])
        }
        accepted: list[str] = []
        accepted_record_ids: list[str] = []
        rejected_at_verify: list[dict[str, Any]] = []
        mapping: dict[str, dict[str, str]] = {}
        canon_policy = self._policy("CANON")
        high_impact_fields = set(canon_policy["high_impact_fields"])
        scope = self._scope(lease)
        target_scope = {
            "world_id": lease.world_id,
            "continuity": str(scope.get("continuity", "unspecified")),
            "era_or_timepoint": str(scope.get("era_or_timepoint", "unspecified")),
            "branch_id": str(scope.get("branch_id", "main")),
            "conditions": sorted(scope.get("conditions", ())),
        }
        with Session(self.engine) as session, session.begin():
            workspace = self._workspace(session, lease)
            evidence = {
                row.id: {
                    "world_id": row.world_id,
                    "subject_ids": row.subject_ids_json,
                    "continuity": row.continuity,
                    "era_or_timepoint": row.era_or_timepoint,
                    "branch_id": row.branch_id,
                    "conditions": row.conditions_json,
                    "support_role": row.support_role,
                }
                for row in session.scalars(
                    select(EvidenceFragment).where(
                        EvidenceFragment.id.in_(state.get("fragment_ids", []))
                    )
                )
            }
            proposals = tuple(
                StructuredProposal.model_validate_json(
                    json.dumps(raw, sort_keys=True), strict=True
                )
                for raw in state.get("synthesis", {}).get("proposals", [])
            )
            evidence_records = _evidence_records(evidence)
            source_policy_def = canon_policy["promotion_sources"]
            promotion_policy = SourcePolicy(
                eligible_classes=frozenset(
                    str(item).upper()
                    for item in source_policy_def["eligible_classes"]
                ),
                high_impact_min_independent=int(
                    source_policy_def["high_impact_min_independent"]
                ),
            )
            audit_batch = decide_audit_batch(
                tuple(
                    ProposalAuditView(
                        proposal_id=proposal.proposal_id,
                        field_verdicts=tuple(
                            (
                                decisions.get(
                                    (
                                        "FIELD",
                                        f"{proposal.proposal_id}:{name}",
                                    )
                                )
                                or {}
                            ).get("verdict", "")
                            for name in proposal.fields
                        ),
                        required_field_count=len(proposal.fields),
                    )
                    for proposal in proposals
                )
            )
            promotion_inputs = []
            for proposal in proposals:
                in_scope = _proposal_in_target_scope(proposal, target_scope)
                for name, links in proposal.field_evidence.items():
                    source_rows = (
                        session.execute(
                            select(Source)
                            .join(SourceRevision)
                            .join(EvidenceFragment)
                            .where(EvidenceFragment.id.in_(links.supporting))
                        )
                        .scalars()
                        .all()
                    )
                    audit_item = decisions.get(
                        ("FIELD", f"{proposal.proposal_id}:{name}")
                    )
                    promotion_inputs.append(
                        PromotionInputs(
                            field_name=name,
                            field_value=proposal.fields[name],
                            audit_verdict=(
                                str(audit_item["verdict"]) if audit_item else ""
                            ),
                            contradicting_ids=tuple(links.contradicting),
                            evidence=EvidenceEligibilityInputs(
                                scope=ResearchScopeView(
                                    world_id=proposal.scope.world_id,
                                    subject_ids=tuple(proposal.scope.subject_ids),
                                    continuity=proposal.scope.continuity,
                                    era_or_timepoint=proposal.scope.era_or_timepoint,
                                    conditions=tuple(proposal.scope.conditions),
                                    branch_id=proposal.scope.branch_id,
                                ),
                                supporting_ids=tuple(links.supporting),
                                contradicting_ids=tuple(links.contradicting),
                                evidence=evidence_records,
                                field_name=name,
                                field_value=proposal.fields[name],
                            ),
                            sources=tuple(
                                SourceRef(
                                    source_id=source.id,
                                    source_class=source.source_class,
                                    lineage_id=source.lineage_id,
                                )
                                for source in source_rows
                            ),
                            high_impact=name in high_impact_fields
                            or bool(links.contradicting),
                            policy=promotion_policy,
                            proposal_in_target_scope=in_scope,
                            subject_id=f"{proposal.proposal_id}:{name}",
                        )
                    )
            promotion_batch = decide_promotion_batch(tuple(promotion_inputs))
            promotion_by_id = promotion_batch.by_subject()
            audit_promote_ids = set(audit_batch.ids_for("PROMOTE"))
            for proposal in proposals:
                proposal_record_id = _scoped_model_id(
                    "proposal", workspace.id, proposal.proposal_id
                )
                material = [
                    decisions.get(("FIELD", f"{proposal.proposal_id}:{name}"))
                    for name in proposal.fields
                ]
                no_contradicting = all(
                    not proposal.field_evidence[name].contradicting
                    for name in proposal.fields
                )
                field_ids = tuple(
                    f"{proposal.proposal_id}:{name}" for name in proposal.fields
                )
                fully_accepted = (
                    proposal.proposal_id in audit_promote_ids
                    and no_contradicting
                    and bool(field_ids)
                    and all(
                        promotion_by_id[field_id].destination == "CANON"
                        for field_id in field_ids
                    )
                )
                eligibility_error = None
                if (
                    proposal.proposal_id in audit_promote_ids
                    and no_contradicting
                    and not fully_accepted
                ):
                    for field_id in field_ids:
                        decision = promotion_by_id[field_id]
                        if decision.destination == "REJECT":
                            eligibility_error = _promotion_error_message(
                                decision.reasons
                            )
                            break
                proposal_record = session.get(
                    MaterialProposalRecord, proposal_record_id
                )
                if proposal_record is None:
                    proposal_record = MaterialProposalRecord(
                        id=proposal_record_id,
                        workspace_id=workspace.id,
                        kind=proposal.kind.value,
                        scope_json=proposal.scope.model_dump(mode="json"),
                        fields_json=proposal.fields,
                    )
                    session.add(proposal_record)
                    session.flush()
                for name, value in proposal.fields.items():
                    field_id = _stable("field", proposal_record_id, name)
                    field = session.get(MaterialProposalFieldRecord, field_id)
                    if field is None:
                        field = MaterialProposalFieldRecord(
                            id=field_id,
                            proposal_id=proposal_record_id,
                            name=name,
                            value_json=value,
                        )
                        session.add(field)
                        session.flush()
                    links = proposal.field_evidence[name]
                    for fragment_id in links.supporting:
                        if (
                            session.get(
                                ProposalFieldEvidence,
                                (field_id, fragment_id, "SUPPORTS"),
                            )
                            is None
                        ):
                            session.add(
                                ProposalFieldEvidence(
                                    proposal_field_id=field_id,
                                    evidence_fragment_id=fragment_id,
                                    support_role="SUPPORTS",
                                )
                            )
                    for fragment_id in links.contradicting:
                        if (
                            session.get(
                                ProposalFieldEvidence,
                                (field_id, fragment_id, "CONTRADICTS"),
                            )
                            is None
                        ):
                            session.add(
                                ProposalFieldEvidence(
                                    proposal_field_id=field_id,
                                    evidence_fragment_id=fragment_id,
                                    support_role="CONTRADICTS",
                                )
                            )
                        conflict_id = _stable("conflict", field_id, fragment_id)
                        if session.get(ClaimConflict, conflict_id) is None:
                            session.add(
                                ClaimConflict(
                                    id=conflict_id,
                                    proposal_field_id=field_id,
                                    workspace_id=workspace.id,
                                    status="OPEN",
                                    resolution_json=None,
                                )
                            )
                    decision = decisions.get(
                        ("FIELD", f"{proposal.proposal_id}:{name}")
                    )
                    audit_id = _stable("audit", proposal_record_id, name)
                    if decision and session.get(AuditDecisionRecord, audit_id) is None:
                        session.add(
                            AuditDecisionRecord(
                                id=audit_id,
                                proposal_id=proposal_record_id,
                                field_name=name,
                                verdict=decision["verdict"],
                                reason_code=decision["reason_code"],
                                assertion_type=decision["assertion_type"],
                                assertion_id=decision["assertion_id"],
                                evidence_fragment_ids_json=decision[
                                    "evidence_fragment_ids"
                                ],
                                policy_version=decision["policy_version"],
                                model_call_id=decision.get("model_call_id"),
                                manifest_id=decision.get("manifest_id"),
                            )
                        )
                promotion_id = _stable("promotion", proposal_record_id)
                if session.get(PromotionDecision, promotion_id) is None:
                    audit_manifest_id = next(
                        (
                            item.get("manifest_id")
                            for item in material
                            if item and item.get("manifest_id")
                        ),
                        None,
                    )
                    session.add(
                        PromotionDecision(
                            id=promotion_id,
                            proposal_id=proposal_record_id,
                            decision="ACCEPT" if fully_accepted else "REJECT",
                            policy_version="promotion.v1",
                            audit_manifest_id=audit_manifest_id,
                        )
                    )
                if not fully_accepted:
                    for name, links in proposal.field_evidence.items():
                        decision = decisions.get(
                            ("FIELD", f"{proposal.proposal_id}:{name}")
                        )
                        if (
                            decision
                            and decision["verdict"] == AuditVerdict.ACCEPT.value
                            and not links.contradicting
                            and eligibility_error is None
                        ):
                            continue
                        rejected_at_verify.append(
                            {
                                "assertion_type": "FIELD",
                                "assertion_id": f"{proposal.proposal_id}:{name}",
                                "proposal_id": proposal.proposal_id,
                                "field_name": name,
                                "verdict": (
                                    "REJECT"
                                    if eligibility_error
                                    else decision["verdict"] if decision else "UNDECIDED"
                                ),
                                "reason_code": (
                                    eligibility_error or decision["reason_code"]
                                    if decision
                                    else "NOT_JUDGED"
                                ),
                            }
                        )
                    continue
                effect_key = _stable(
                    "integration", proposal_record_id, sorted(state["fragment_ids"])
                )
                prior = session.get(IntegrationEffect, effect_key)
                if prior is None:
                    name = (
                        str(proposal.fields.get("name", proposal.proposal_id))
                        .casefold()
                        .strip()
                    )
                    node_id = _stable(
                        "node",
                        proposal.scope.world_id,
                        proposal.kind.value,
                        name,
                        proposal.scope.model_dump(mode="json"),
                    )
                    node = session.get(CanonNode, node_id)
                    if node is None:
                        node = CanonNode(
                            id=node_id,
                            world_id=proposal.scope.world_id,
                            kind=proposal.kind.value,
                            modality=proposal.fields.get("modality"),
                        )
                        session.add(node)
                        session.flush()
                    equivalent = session.scalar(
                        select(CanonNodeRevision).where(
                            CanonNodeRevision.node_id == node_id,
                            CanonNodeRevision.fields_json == proposal.fields,
                            CanonNodeRevision.scope_json
                            == proposal.scope.model_dump(mode="json"),
                        )
                    )
                    if equivalent is not None:
                        revision_id = equivalent.id
                        for field_name, links in proposal.field_evidence.items():
                            for fragment_id in links.supporting:
                                if (
                                    session.get(
                                        NodeEvidence,
                                        (revision_id, fragment_id, field_name),
                                    )
                                    is None
                                ):
                                    session.add(
                                        NodeEvidence(
                                            node_revision_id=revision_id,
                                            evidence_fragment_id=fragment_id,
                                            field_name=field_name,
                                        )
                                    )
                        session.add(
                            IntegrationEffect(
                                effect_key=effect_key,
                                proposal_id=proposal_record_id,
                                node_revision_id=revision_id,
                            )
                        )
                        accepted.append(proposal.proposal_id)
                        accepted_record_ids.append(proposal_record_id)
                        mapping[proposal.proposal_id] = {
                            "node_id": node_id,
                            "node_revision_id": revision_id,
                        }
                        continue
                    revision_number = (
                        session.scalar(
                            select(func.max(CanonNodeRevision.revision_number)).where(
                                CanonNodeRevision.node_id == node_id
                            )
                        )
                        or 0
                    ) + 1
                    revision_id = _stable(
                        "node-revision", node_id, revision_number, proposal.fields
                    )
                    session.add(
                        CanonNodeRevision(
                            id=revision_id,
                            node_id=node_id,
                            revision_number=revision_number,
                            fields_json=proposal.fields,
                            scope_json=proposal.scope.model_dump(mode="json"),
                        )
                    )
                    session.flush()
                    for field_name, links in proposal.field_evidence.items():
                        for fragment_id in links.supporting:
                            session.add(
                                NodeEvidence(
                                    node_revision_id=revision_id,
                                    evidence_fragment_id=fragment_id,
                                    field_name=field_name,
                                )
                            )
                    session.add(
                        IntegrationEffect(
                            effect_key=effect_key,
                            proposal_id=proposal_record_id,
                            node_revision_id=revision_id,
                        )
                    )
                accepted.append(proposal.proposal_id)
                accepted_record_ids.append(proposal_record_id)
                effect = session.scalar(
                    select(IntegrationEffect).where(
                        IntegrationEffect.proposal_id == proposal_record_id
                    )
                )
                if effect is not None:
                    revision = session.get(CanonNodeRevision, effect.node_revision_id)
                    assert revision is not None
                    mapping[proposal.proposal_id] = {
                        "node_id": revision.node_id,
                        "node_revision_id": revision.id,
                    }
            accepted_set = set(accepted)
            relationship_edges: list[tuple[str, str, str]] = []
            for relationship in state.get("synthesis", {}).get("relationships", []):
                source_id = relationship["source_proposal_id"]
                target_id = relationship["target_proposal_id"]
                source_record_id = _scoped_model_id("proposal", workspace.id, source_id)
                target_record_id = _scoped_model_id("proposal", workspace.id, target_id)
                if source_id not in accepted_set or target_id not in accepted_set:
                    continue
                audit = decisions.get(("RELATIONSHIP", relationship["relationship_id"]))
                if audit is not None:
                    relationship_audit_id = _stable(
                        "audit",
                        "relationship",
                        workspace.id,
                        relationship["relationship_id"],
                    )
                    if session.get(AuditDecisionRecord, relationship_audit_id) is None:
                        session.add(
                            AuditDecisionRecord(
                                id=relationship_audit_id,
                                proposal_id=source_record_id,
                                field_name="relationship",
                                verdict=audit["verdict"],
                                reason_code=audit["reason_code"],
                                assertion_type="RELATIONSHIP",
                                assertion_id=relationship["relationship_id"],
                                evidence_fragment_ids_json=audit[
                                    "evidence_fragment_ids"
                                ],
                                policy_version=audit["policy_version"],
                                model_call_id=audit.get("model_call_id"),
                                manifest_id=audit.get("manifest_id"),
                            )
                        )
                if audit is None or audit["verdict"] != AuditVerdict.ACCEPT.value:
                    continue
                if not relationship["evidence_fragment_ids"]:
                    continue
                source_effect = session.scalar(
                    select(IntegrationEffect)
                    .where(IntegrationEffect.proposal_id == source_record_id)
                    .order_by(IntegrationEffect.effect_key)
                )
                target_effect = session.scalar(
                    select(IntegrationEffect)
                    .where(IntegrationEffect.proposal_id == target_record_id)
                    .order_by(IntegrationEffect.effect_key)
                )
                if source_effect is None or target_effect is None:
                    continue
                source_revision = session.get(
                    CanonNodeRevision, source_effect.node_revision_id
                )
                target_revision = session.get(
                    CanonNodeRevision, target_effect.node_revision_id
                )
                assertion_id = _stable(
                    "relationship",
                    source_revision.node_id,
                    target_revision.node_id,
                    relationship["relation_type"],
                )
                relationship_edges.append(
                    (
                        source_revision.node_id,
                        target_revision.node_id,
                        relationship["relation_type"],
                    )
                )
                existing_edges = session.execute(
                    select(
                        RelationshipAssertion.source_node_id,
                        RelationshipAssertion.target_node_id,
                        RelationshipRevision.relation_type,
                    ).join(RelationshipRevision)
                ).all()
                ensure_valid_graph(
                    tuple(
                        GraphEdge(source, target, relation_type)
                        for source, target, relation_type in [
                            *existing_edges,
                            *relationship_edges,
                        ]
                    )
                )
                assertion = session.get(RelationshipAssertion, assertion_id)
                if assertion is None:
                    session.add(
                        RelationshipAssertion(
                            id=assertion_id,
                            source_node_id=source_revision.node_id,
                            target_node_id=target_revision.node_id,
                        )
                    )
                    session.flush()
                revision_id = _stable(
                    "relationship-revision",
                    assertion_id,
                    relationship["scope"],
                    relationship.get("valid_from"),
                    relationship.get("valid_to"),
                )
                if session.get(RelationshipRevision, revision_id) is None:
                    session.add(
                        RelationshipRevision(
                            id=revision_id,
                            assertion_id=assertion_id,
                            revision_number=1,
                            relation_type=relationship["relation_type"],
                            scope_json=relationship["scope"],
                            valid_from=relationship.get("valid_from"),
                            valid_to=relationship.get("valid_to"),
                        )
                    )
                    session.flush()
                    for fragment_id in relationship["evidence_fragment_ids"]:
                        if fragment_id not in state["fragment_ids"]:
                            raise ValueError("relationship references unknown evidence")
                        session.add(
                            RelationshipEvidence(
                                relationship_revision_id=revision_id,
                                evidence_fragment_id=fragment_id,
                                field_name="relationship",
                            )
                        )
            effect_state = {
                "accepted_proposal_ids": accepted,
                "accepted_record_ids": accepted_record_ids,
                "rejected_at_verify": rejected_at_verify,
                "proposal_canon_mapping": mapping,
            }
            session.add(
                StepEffect(
                    step_id=lease.step_id,
                    effect_type="INTEGRATE",
                    effect_json=effect_state,
                )
            )
        return self._save(lease, **effect_state)

    async def _summarize(self, lease) -> dict[str, Any]:
        state = self._state(lease)
        accepted = state.get("accepted_proposal_ids", [])
        mapping = state.get("proposal_canon_mapping", {})
        if not accepted:
            summary = {"facts": []}
        else:
            accepted_facts = [mapping[proposal_id] for proposal_id in accepted]
            output = await self._model_call(
                lease,
                task="research.summary",
                role_prompt=PROMPTS[StepKind.SUMMARIZE],
                payload={"accepted_facts": accepted_facts},
                output_type=SummaryOutput,
                evidence=self._evidence_items(state["fragment_ids"]),
                context_window=self.context_window,
            )
            valid_fragments = set(state["fragment_ids"])
            excerpts = {
                item.evidence_id: item.extract
                for item in self._evidence_items(state["fragment_ids"])
            }
            valid_revisions = {
                item["node_revision_id"]: item["node_id"] for item in accepted_facts
            }
            for fact in output.facts:
                if (
                    valid_revisions.get(fact.node_revision_id) != fact.node_id
                    or not set(fact.fragment_ids) <= valid_fragments
                ):
                    raise ValueError("summary cites content outside accepted canon")
                if not any(
                    fact.text in excerpts[fragment_id]
                    for fragment_id in fact.fragment_ids
                ):
                    raise ValueError("summary fact is not present in cited evidence")
            summary = output.model_dump(mode="json")
        with Session(self.engine) as session, session.begin():
            summary_id = self._workspace_id(lease.target_id)
            record = session.get(WorkflowSummary, summary_id)
            if record is None:
                session.add(
                    WorkflowSummary(
                        id=summary_id,
                        run_id=lease.run_id,
                        target_id=lease.target_id,
                        summary_json=summary,
                    )
                )
            else:
                record.summary_json = summary
        return self._save(lease, summary=summary)

    async def _complete(self, lease) -> dict[str, Any]:
        state = self._state(lease)
        accepted = state.get("accepted_proposal_ids", [])
        accepted_record_ids = state.get("accepted_record_ids", [])
        rejected_at_verify = state.get("rejected_at_verify", [])
        questions = state.get("plan", {}).get("questions", [])
        planned_question_ids = {question["id"] for question in questions}
        reused = (
            bool(state.get("inventory", {}).get("reusable_accepted_node_ids"))
            and not planned_question_ids
        )
        with Session(self.engine) as session:
            conflicts = session.scalar(
                select(func.count())
                .select_from(ClaimConflict)
                .where(
                    ClaimConflict.workspace_id == self._workspace_id(lease.target_id),
                    ClaimConflict.status != "RESOLVED",
                )
            )
            accepted_fields = session.scalars(
                select(MaterialProposalFieldRecord.name)
                .join(MaterialProposalRecord)
                .where(
                    MaterialProposalRecord.workspace_id
                    == self._workspace_id(lease.target_id)
                )
                .where(MaterialProposalRecord.id.in_(accepted_record_ids))
            ).all()
            provenance_rows = session.execute(
                select(
                    IntegrationEffect.proposal_id,
                    NodeEvidence.node_revision_id,
                    NodeEvidence.field_name,
                    EvidenceFragment.id,
                    EvidenceFragment.source_revision_id,
                )
                .select_from(NodeEvidence)
                .join(CanonNodeRevision)
                .join(
                    EvidenceFragment,
                    EvidenceFragment.id == NodeEvidence.evidence_fragment_id,
                )
                .join(
                    IntegrationEffect,
                    IntegrationEffect.node_revision_id == CanonNodeRevision.id,
                )
                .where(IntegrationEffect.proposal_id.in_(accepted_record_ids))
            ).all()
            promotion_rows = session.scalars(
                select(IntegrationEffect.proposal_id).where(
                    IntegrationEffect.proposal_id.in_(accepted_record_ids)
                )
            ).all()
            unresolved_audits = (
                session.scalar(
                    select(func.count())
                    .select_from(AuditDecisionRecord)
                    .where(
                        AuditDecisionRecord.proposal_id.in_(accepted_record_ids),
                        AuditDecisionRecord.verdict.in_(
                            [
                                AuditVerdict.REVISE.value,
                                AuditVerdict.NEEDS_EVIDENCE.value,
                            ]
                        ),
                    )
                )
                or 0
            )
        accepted_field_count = len(
            {
                (proposal_id, field_name)
                for proposal_id, _revision_id, field_name, _fragment_id, _source_revision_id in provenance_rows
            }
        )
        accepted_fragment_ids = {
            fragment_id
            for _proposal_id, _revision_id, _field_name, fragment_id, _source_revision_id in provenance_rows
        }
        resolved_question_ids = resolve_question_ids(
            planned_question_ids,
            state.get("question_fragment_ids", {}),
            accepted_fragment_ids,
        )
        question_batch = decide_question_batch(
            frozenset(planned_question_ids),
            frozenset(resolved_question_ids),
        )
        resolved_question_ids = set(question_batch.ids_for("RESOLVED"))
        promotion_counts = {
            proposal_id: promotion_rows.count(proposal_id)
            for proposal_id in set(promotion_rows)
        }
        duplicate_promotions = sum(
            max(0, count - 1) for count in promotion_counts.values()
        )
        completion = evaluate_completion(
            CompletionInputs(
                planned_question_ids=frozenset(planned_question_ids),
                resolved_question_ids=frozenset(resolved_question_ids),
                provenance_rate=(
                    1.0
                    if reused and not accepted_fields
                    else min(1.0, accepted_field_count / len(accepted_fields))
                    if accepted_fields
                    else 0.0
                ),
                unresolved_invalidating_conflicts=int(conflicts or 0),
                unresolved_audit_decisions=int(unresolved_audits),
                duplicate_promotions=duplicate_promotions,
                accepted_or_reused_canon=bool(accepted or reused),
                rejected_at_verify=bool(rejected_at_verify),
            )
        )
        outcome = completion.outcome
        loop_count = int(state.get("loop_count", 0))
        unresolved_question_ids = planned_question_ids - resolved_question_ids
        gap_batch = decide_gap_batch(
            GapLoopInputs(
                outcome=outcome.value,
                unresolved_question_ids=frozenset(unresolved_question_ids),
                rejected_at_verify=bool(rejected_at_verify),
                loop_count=loop_count,
                max_gap_loops=self.max_gap_loops,
            )
        )
        if gap_batch.outcome == "CONTINUE":
            next_loop = loop_count + 1
            for kind in list(StepKind)[1:]:
                self.kernel.append_step(
                    lease.run_id,
                    lease.target_id,
                    kind,
                    f"gap-loop:{lease.target_id}:{next_loop}:{kind.value}",
                )
            return self._save(
                lease,
                loop_count=next_loop,
                continue_loop=True,
                accepted_proposal_ids=[],
                accepted_record_ids=[],
            )
        if outcome is RunOutcome.PARTIAL:
            with Session(self.engine) as session, session.begin():
                for question in questions:
                    if question["id"] not in unresolved_question_ids:
                        continue
                    gap_id = _stable("gap", lease.target_id, question["id"])
                    if session.get(ResearchGapRecord, gap_id) is None:
                        session.add(
                            ResearchGapRecord(
                                id=gap_id,
                                workspace_id=self._workspace_id(lease.target_id),
                                gap_json={
                                    "question_id": question["id"],
                                    "question": question["question"],
                                    "priority": question["priority"],
                                    "attempted_leads": [
                                        lead["url"]
                                        for lead in state.get("leads", [])
                                        if lead["question_id"] == question["id"]
                                    ],
                                    "source_misses": [
                                        miss
                                        for miss in state.get("acquisition_misses", [])
                                        if miss["question_id"] == question["id"]
                                    ],
                                    "stop_conditions": question["stop_conditions"],
                                    "reason": "INSUFFICIENT_EVIDENCE",
                                    "loop_cap": self.max_gap_loops,
                                    "reasons": list(completion.reasons),
                                },
                            )
                        )
                for assertion in rejected_at_verify:
                    rejected_gap_id = _stable(
                        "gap-rejected-verify",
                        lease.target_id,
                        assertion["assertion_id"],
                    )
                    if session.get(ResearchGapRecord, rejected_gap_id) is None:
                        session.add(
                            ResearchGapRecord(
                                id=rejected_gap_id,
                                workspace_id=self._workspace_id(lease.target_id),
                                gap_json={
                                    "assertion_type": assertion["assertion_type"],
                                    "assertion_id": assertion["assertion_id"],
                                    "proposal_id": assertion["proposal_id"],
                                    "field_name": assertion["field_name"],
                                    "verdict": assertion["verdict"],
                                    "reason_code": assertion["reason_code"],
                                    "reason": "REJECTED_AT_VERIFY",
                                    "loop_cap": self.max_gap_loops,
                                    "reasons": list(completion.reasons),
                                },
                            )
                        )
        return self._save(lease, outcome=outcome.value, continue_loop=False)
