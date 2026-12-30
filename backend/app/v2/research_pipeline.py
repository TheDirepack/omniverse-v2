# Role contracts stay compact and validation errors are stable workflow diagnostics.
# ruff: noqa: E501, TRY003

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.kernel.decisions.audit import AuditAggregationInputs, decide_audit_aggregation
from app.kernel.decisions.completion import (
    CompletionInputs,
    decide_completion,
    resolve_question_ids,
)
from app.kernel.decisions.evidence import (
    EvidenceEligibilityInputs,
    EvidenceRecord,
    EvidenceRoutingInputs,
    ResearchScopeView,
    decide_evidence_routing,
)
from app.kernel.decisions.gap_loop import GapLoopInputs, decide_gap_loop
from app.kernel.decisions.promotion import (
    PromotionInputs,
    SourcePolicy,
    SourceRef,
    decide_promotion,
)
from app.kernel.ml.bands import DecisionBand
from app.v2.bootstrap import BUILTIN_POLICIES
from app.v2.context import EvidenceItem
from app.v2.contracts import (
    AuditorOutput,
    AuditVerdict,
    ExtractorOutput,
    ResearchScope,
    StructuredProposal,
    SummaryOutput,
    SynthesizerOutput,
)
from app.v2.decision_models import (
    classify_scope,
    contradicted,
    scope_rejected,
    score_entailment,
)
from app.v2.domain import GraphEdge, RunOutcome, StepKind, ensure_valid_graph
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
    NodeEvidence,
    PromotionDecision,
    ProposalFieldEvidence,
    RelationshipAssertion,
    RelationshipEvidence,
    RelationshipRevision,
    ResearchGapRecord,
    Source,
    SourceRevision,
    StepEffect,
    WorkflowSummary,
    WorkspaceKnowledgePublication,
)
from app.v2.prompts import PROMPTS, WIKI_CONTROLLED_CAPABILITIES
from app.v2.workflow_support import (
    AgentOutputError,
    _evidence_records,
    _promotion_error_message,
    _proposal_in_target_scope,
    _resolve_fragment_id,
    _scoped_model_id,
    _stable,
)


class ResearchPipelineMixin:
    async def _extract(self, lease) -> dict[str, Any]:
        state = self._state(lease)
        questions = {
            item["id"]: item for item in state.get("plan", {}).get("questions", [])
        }
        fragment_ids: list[str] = list(state.get("fragment_ids", []))
        question_fragment_ids: dict[str, list[str]] = {
            question_id: list(ids)
            for question_id, ids in state.get("question_fragment_ids", {}).items()
        }
        previous_fragment_ids = set(fragment_ids)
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
            new_evidence_this_loop=bool(set(fragment_ids) - previous_fragment_ids),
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
                if rejection_reason is None:
                    source_body = str(
                        source.get("readability_text")
                        or source.get("extract")
                        or ""
                    )
                    if not source_body:
                        rejection_reason = "SOURCE_BODY_MISSING"
                    elif not fragment.exact_excerpt.strip():
                        rejection_reason = "EMPTY_EXCERPT"
                    elif fragment.exact_excerpt not in source_body:
                        rejection_reason = "EXCERPT_NOT_IN_SOURCE"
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
                if rejection_reason is None and self.decision_models is not None:
                    scope = self._scope(lease)
                    classification = await classify_scope(
                        fragment.exact_excerpt,
                        " ".join(
                            (
                                lease.world_id,
                                str(scope.get("continuity", "")),
                                str(scope.get("era_or_timepoint", "")),
                                " ".join(scope.get("subject_ids", ())),
                            )
                        ),
                        self.decision_models.classifier,
                    )
                    rejection_reason = scope_rejected(classification)
                    if rejection_reason is None:
                        entailment = await score_entailment(
                            fragment.exact_excerpt,
                            fragment.normalized_statement,
                            self.decision_models.entailment,
                        )
                        if contradicted(entailment):
                            rejection_reason = "CLAIM_NOT_ENTAILED"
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

    async def _audit_entailment_scores(
        self, raw: dict[str, Any], evidence_rows
    ) -> list[dict[str, Any]]:
        if self.decision_models is None:
            return []
        excerpts = {
            fragment.id: fragment.exact_excerpt
            for fragment, _revision, _source in evidence_rows
        }
        scores: list[dict[str, Any]] = []
        for proposal in raw.get("proposals", []):
            fields = proposal.get("fields", {})
            evidence = proposal.get("field_evidence", {})
            for name, value in fields.items():
                links = evidence.get(name, {})
                supporting = links.get("supporting", ())
                premise = " ".join(
                    excerpts[fragment_id]
                    for fragment_id in supporting
                    if fragment_id in excerpts
                )
                if not premise:
                    continue
                scored = await score_entailment(
                    premise, str(value), self.decision_models.entailment
                )
                scores.append(
                    {
                        "assertion_id": f"{proposal['proposal_id']}:{name}",
                        "label": scored.label,
                        "entailment": scored.entailment,
                        "contradiction": scored.contradiction,
                        "neutral": scored.neutral,
                        "ambiguous": scored.ambiguous,
                        "band": scored.band.value,
                    }
                )
        return scores

    def _nli_resolves_without_generation(
        self, raw: dict[str, Any], nli_scores: list[dict[str, Any]]
    ) -> bool:
        if self.decision_models is None or raw.get("relationships"):
            return False
        expected = {
            f"{proposal['proposal_id']}:{field}"
            for proposal in raw.get("proposals", [])
            for field in proposal.get("fields", {})
        }
        scored = {item["assertion_id"]: item for item in nli_scores}
        if expected != set(scored):
            return False
        return all(
            item.get("band") in {DecisionBand.ACCEPT, DecisionBand.REJECT}
            for item in nli_scores
        )

    def _audit_decisions_from_nli(
        self, raw: dict[str, Any], nli_scores: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        by_id = {item["assertion_id"]: item for item in nli_scores}
        decisions: list[dict[str, Any]] = []
        for proposal in raw.get("proposals", []):
            evidence = proposal.get("field_evidence", {})
            for field in proposal.get("fields", {}):
                assertion_id = f"{proposal['proposal_id']}:{field}"
                score = by_id[assertion_id]
                links = evidence.get(field, {})
                supporting = tuple(links.get("supporting", ()))
                rejected = score.get("band") == DecisionBand.REJECT
                decisions.append(
                    {
                        "assertion_type": "FIELD",
                        "assertion_id": assertion_id,
                        "proposal_id": proposal["proposal_id"],
                        "field_name": field,
                        "verdict": "CONTRADICTED" if rejected else "ACCEPT",
                        "reason_code": (
                            "NLI_CONTRADICTION" if rejected else "NLI_ENTAILMENT"
                        ),
                        "evidence_fragment_ids": list(supporting),
                        "policy_version": "audit.v1",
                        "model_call_id": None,
                        "manifest_id": None,
                    }
                )
        return decisions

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
        target_subjects = tuple(scope.get("subject_ids") or ())
        if not target_subjects:
            target_subjects = tuple(
                sorted(
                    {
                        subject_id
                        for row in evidence_rows
                        for subject_id in row.subject_ids_json
                    }
                )
            )
        return ResearchScope(
            world_id=self._target(lease).world_id,
            subject_ids=target_subjects,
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
        routing = decide_evidence_routing(
            EvidenceRoutingInputs(
                scope=ResearchScopeView(
                    world_id=target_scope.world_id,
                    subject_ids=tuple(target_scope.subject_ids),
                    continuity=target_scope.continuity,
                    era_or_timepoint=target_scope.era_or_timepoint,
                    conditions=tuple(target_scope.conditions),
                    branch_id=target_scope.branch_id,
                ),
                evidence=tuple(
                    EvidenceRecord(
                        evidence_id=row.id,
                        support_role=row.support_role,
                        world_id=row.world_id,
                        subject_ids=tuple(row.subject_ids_json),
                        continuity=row.continuity,
                        era_or_timepoint=row.era_or_timepoint,
                        branch_id=row.branch_id,
                        conditions=tuple(row.conditions_json),
                    )
                    for row in evidence_rows
                ),
            )
        )
        ids = [
            fragment_id
            for fragment_id in ids
            if fragment_id
            in {
                decision.subject_id
                for decision in routing
                if decision.destination in {"SUPPORT", "QUALIFY", "CONTRADICT"}
            }
        ]
        if not ids:
            return self._save(lease, synthesis={"proposals": [], "relationships": []})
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
        nli_scores = await self._audit_entailment_scores(raw, evidence_rows)
        audit_context["nli_scores"] = nli_scores
        if self._nli_resolves_without_generation(raw, nli_scores):
            return self._save(
                lease,
                audit={
                    "decisions": self._audit_decisions_from_nli(raw, nli_scores),
                    "nli_scores": nli_scores,
                },
            )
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
        contradicted_ids = {
            item["assertion_id"]
            for item in nli_scores
            if item.get("band") == DecisionBand.REJECT
        }
        for decision in decisions:
            if decision.get("assertion_id") in contradicted_ids:
                decision["verdict"] = "CONTRADICTED"
                decision["reason_code"] = "NLI_CONTRADICTION"
        return self._save(lease, audit={"decisions": decisions, "nli_scores": nli_scores})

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
            source_ranks = tuple(
                str(item).upper() for item in canon_policy.get("source_ranks", ())
            )
            promotion_policy = SourcePolicy(
                eligible_classes=frozenset(
                    str(item).upper()
                    for item in source_policy_def["eligible_classes"]
                ),
                high_impact_min_independent=int(
                    source_policy_def["high_impact_min_independent"]
                ),
                source_ranks=source_ranks,
            )
            audit_promote_ids = {
                proposal.proposal_id
                for proposal in proposals
                if decide_audit_aggregation(
                    AuditAggregationInputs(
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
                ).allowed
            }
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
            promotion_by_id = {
                item.subject_id or item.field_name: decide_promotion(item)
                for item in promotion_inputs
            }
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
            durable_canon = (
                session.scalar(
                    select(func.count())
                    .select_from(IntegrationEffect)
                    .join(
                        MaterialProposalRecord,
                        MaterialProposalRecord.id == IntegrationEffect.proposal_id,
                    )
                    .where(
                        MaterialProposalRecord.workspace_id
                        == self._workspace_id(lease.target_id)
                    )
                )
                or 0
            )
            if not accepted_record_ids and durable_canon:
                accepted_record_ids = list(
                    session.scalars(
                        select(MaterialProposalRecord.id).where(
                            MaterialProposalRecord.workspace_id
                            == self._workspace_id(lease.target_id)
                        )
                    ).all()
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
        promotion_counts = {
            proposal_id: promotion_rows.count(proposal_id)
            for proposal_id in set(promotion_rows)
        }
        duplicate_promotions = sum(
            max(0, count - 1) for count in promotion_counts.values()
        )
        completion = decide_completion(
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
                accepted_or_reused_canon=bool(accepted or reused or durable_canon),
                rejected_at_verify=bool(rejected_at_verify),
            )
        )
        outcome = (
            RunOutcome.COMPLETE if completion.allowed else RunOutcome.PARTIAL
        )
        loop_count = int(state.get("loop_count", 0))
        unresolved_question_ids = planned_question_ids - resolved_question_ids
        gap = decide_gap_loop(
            GapLoopInputs(
                outcome=outcome.value,
                unresolved_question_ids=frozenset(unresolved_question_ids),
                rejected_at_verify=bool(rejected_at_verify),
                loop_count=loop_count,
                max_gap_loops=self.max_gap_loops,
                new_evidence_this_loop=bool(state.get("new_evidence_this_loop", True)),
            )
        )
        if gap.outcome == "CONTINUE":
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
