from __future__ import annotations

from dataclasses import dataclass, field

from app.kernel.decisions.audit import AuditAggregationInputs, decide_audit_aggregation
from app.kernel.decisions.base import Decision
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
    SourceRef,
    decide_promotion,
)
from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)
from app.kernel.ml.bands import DecisionBand
from app.kernel.ml.ports import SyncDecisionModelPorts
from app.kernel.ml.stub import stub_sync_decision_models
from app.kernel.ml.types import RerankCandidate
from app.kernel.research.ports import (
    AcquiredSource,
    EvidenceFragment,
    PlannedQuestion,
    ResearchBrief,
    ResearchPorts,
)


@dataclass(frozen=True, slots=True)
class CanonField:
    proposal_id: str
    field_name: str
    value: object
    fragment_ids: tuple[str, ...]
    source_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ResearchResult:
    outcome: str
    canon: tuple[CanonField, ...]
    gaps: tuple[str, ...]
    decisions: tuple[Decision, ...]
    loop_count: int


_SYNTHESIS_DESTINATIONS = frozenset({"SUPPORT", "QUALIFY", "CONTRADICT"})


@dataclass
class _LoopState:
    sources: dict[str, AcquiredSource] = field(default_factory=dict)
    fragments: dict[str, EvidenceFragment] = field(default_factory=dict)
    question_fragments: dict[str, list[str]] = field(default_factory=dict)
    canon: list[CanonField] = field(default_factory=list)
    promoted_keys: set[tuple[str, str]] = field(default_factory=set)
    accepted_fragment_ids: set[str] = field(default_factory=set)
    rejected_at_verify: bool = False
    decisions: list[Decision] = field(default_factory=list)
    new_evidence: bool = True


class ResearchKernel:
    """Run a scoped research brief using ports for IO and models for domain policy.

    Ports perform work that decision models cannot: planning, fetching,
    extraction, synthesis, and audit calls. URL policy and excerpt membership
    are adapter/validator checks. Deterministic policy rules stay in
    ``decisions``. Discriminative ML models rerank, classify, and score
    entailment.
    """

    def __init__(
        self, decision_models: SyncDecisionModelPorts | None = None
    ) -> None:
        self.decision_models = decision_models or stub_sync_decision_models()

    def run(self, brief: ResearchBrief, ports: ResearchPorts) -> ResearchResult:
        inventory = ports.inventory(brief)
        questions = ports.plan(brief, inventory)
        planned_ids = {question.question_id for question in questions}
        state = _LoopState()
        loop_count = 0
        scope = _scope_view(brief)

        while True:
            strategy = decide_source_strategy(
                SourceStrategyInputs(
                    wiki_qualified=brief.wiki_qualified,
                    pending_wiki_pages=ports.pending_wiki_pages(brief),
                    wiki_discovery_attempted=brief.wiki_discovery_attempted
                    or loop_count > 0,
                    external_recovery_allowed=brief.external_recovery_allowed,
                )
            )
            state.decisions.append(strategy)

            discovered = ports.discover(brief, questions) if strategy.allowed else ()
            discovered = self._rerank_candidates(questions, discovered)
            sources = (
                ports.acquire(brief, questions, discovered) if discovered else ()
            )
            candidate_ids = {candidate.source_id for candidate in discovered}
            for source in sources:
                if source.source_id not in candidate_ids:
                    continue
                state.sources[source.source_id] = source
            acquired = tuple(
                source for source in sources if source.source_id in state.sources
            )

            fragments = ports.extract(brief, questions, acquired)
            before = set(state.fragments)
            for fragment in fragments:
                source = state.sources.get(fragment.source_id)
                body = None if source is None else source.body
                if not _excerpt_in_source(fragment.excerpt, body):
                    continue
                if not self._fragment_in_scope(brief, fragment):
                    continue
                if self._excerpt_contradicts_question(questions, fragment):
                    continue
                state.fragments[fragment.fragment_id] = fragment
                state.question_fragments.setdefault(fragment.question_id, []).append(
                    fragment.fragment_id
                )
            state.new_evidence = bool(set(state.fragments) - before)

            routing = decide_evidence_routing(
                EvidenceRoutingInputs(
                    scope=scope,
                    evidence=tuple(
                        _evidence_record(fragment)
                        for fragment in state.fragments.values()
                    ),
                )
            )
            state.decisions.extend(routing)
            synthesis_ids = {
                decision.subject_id
                for decision in routing
                if decision.destination in _SYNTHESIS_DESTINATIONS
            }
            synthesis_fragments = tuple(
                fragment
                for fragment in state.fragments.values()
                if fragment.fragment_id in synthesis_ids
            )

            proposals = ports.synthesize(brief, synthesis_fragments)
            verdicts = ports.audit(brief, proposals, synthesis_fragments)
            verdict_by_field = {
                (item.proposal_id, item.field_name): item.verdict for item in verdicts
            }
            source_by_id = state.sources

            accepted_proposals: set[str] = set()
            held_proposals = 0
            for proposal in proposals:
                audit = decide_audit_aggregation(
                    AuditAggregationInputs(
                        field_verdicts=tuple(
                            verdict_by_field.get((proposal.proposal_id, item.name), "")
                            for item in proposal.fields
                        ),
                        required_field_count=len(proposal.fields),
                    )
                )
                state.decisions.append(
                    Decision(
                        model=audit.model,
                        outcome=audit.outcome,
                        allowed=audit.allowed,
                        reasons=audit.reasons,
                        subject_id=proposal.proposal_id,
                        destination="PROMOTE" if audit.allowed else "HOLD",
                    )
                )
                if audit.allowed:
                    accepted_proposals.add(proposal.proposal_id)
                else:
                    held_proposals += 1

            rejected_promotions = 0
            duplicate_promotions = 0
            for proposal in proposals:
                if proposal.proposal_id not in accepted_proposals:
                    continue
                for item in proposal.fields:
                    subject_id = f"{proposal.proposal_id}:{item.name}"
                    promotion = decide_promotion(
                        _promotion_inputs(
                            brief,
                            subject_id,
                            item,
                            verdict_by_field.get((proposal.proposal_id, item.name), ""),
                            state.fragments,
                            source_by_id,
                        )
                    )
                    state.decisions.append(promotion)
                    if not promotion.allowed or self._claim_contradicted(
                        item, state.fragments
                    ):
                        rejected_promotions += 1
                        continue
                    key = (proposal.proposal_id, item.name)
                    if key in state.promoted_keys:
                        duplicate_promotions += 1
                        continue
                    state.promoted_keys.add(key)
                    state.accepted_fragment_ids.update(item.supporting_ids)
                    state.canon.append(
                        CanonField(
                            proposal_id=proposal.proposal_id,
                            field_name=item.name,
                            value=item.value,
                            fragment_ids=item.supporting_ids,
                            source_ids=tuple(
                                state.fragments[fragment_id].source_id
                                for fragment_id in item.supporting_ids
                                if fragment_id in state.fragments
                            ),
                        )
                    )

            state.rejected_at_verify = bool(held_proposals) or bool(rejected_promotions)
            resolved = resolve_question_ids(
                planned_ids, state.question_fragments, state.accepted_fragment_ids
            )
            unresolved = planned_ids - resolved
            provenance_rate = (
                1.0
                if not state.canon
                else (
                    1.0
                    if all(
                        item.fragment_ids and item.source_ids for item in state.canon
                    )
                    else 0.0
                )
            )
            completion = decide_completion(
                CompletionInputs(
                    planned_question_ids=frozenset(planned_ids),
                    resolved_question_ids=frozenset(resolved),
                    provenance_rate=provenance_rate,
                    unresolved_invalidating_conflicts=sum(
                        1
                        for item in verdicts
                        if item.verdict == "CONTRADICTED"
                    ),
                    unresolved_audit_decisions=held_proposals,
                    duplicate_promotions=duplicate_promotions,
                    accepted_or_reused_canon=bool(state.canon),
                    rejected_at_verify=state.rejected_at_verify,
                )
            )
            state.decisions.append(completion)
            gap = decide_gap_loop(
                GapLoopInputs(
                    outcome=completion.outcome,
                    unresolved_question_ids=frozenset(unresolved),
                    rejected_at_verify=state.rejected_at_verify,
                    loop_count=loop_count,
                    max_gap_loops=brief.max_gap_loops,
                    new_evidence_this_loop=state.new_evidence,
                )
            )
            state.decisions.append(gap)
            if gap.outcome != "CONTINUE":
                return ResearchResult(
                    outcome=completion.outcome,
                    canon=tuple(state.canon),
                    gaps=tuple(sorted(unresolved)),
                    decisions=tuple(state.decisions),
                    loop_count=loop_count,
                )
            loop_count += 1

    def _rerank_candidates(
        self,
        questions: tuple[PlannedQuestion, ...],
        candidates: tuple,
    ) -> tuple:
        if not candidates:
            return candidates
        query = " ".join(
            part
            for question in questions
            for part in (question.question, *question.queries)
        )
        pool = tuple(
            RerankCandidate(candidate.source_id, candidate.url)
            for candidate in candidates
        )
        embedder = getattr(self.decision_models, "embedder", None)
        if embedder is not None:
            recalled = set(embedder.recall(query, pool))
            shortened = tuple(item for item in pool if item.candidate_id in recalled)
            if shortened:
                pool = shortened
        ranked = self.decision_models.reranker.rerank(query, pool)
        kept = {
            item.candidate_id
            for item in ranked
            if item.band is not DecisionBand.REJECT
        } or {item.candidate_id for item in ranked}
        order = {item.candidate_id: item.rank for item in ranked}
        selected = tuple(
            candidate for candidate in candidates if candidate.source_id in kept
        )
        return tuple(
            sorted(
                selected or candidates,
                key=lambda candidate: (
                    order.get(candidate.source_id, 10_000),
                    candidate.source_id,
                ),
            )
        )

    def _fragment_in_scope(
        self, brief: ResearchBrief, fragment: EvidenceFragment
    ) -> bool:
        classification = self.decision_models.classifier.classify(
            fragment.excerpt,
            ("IN_SCOPE", "OUT_OF_SCOPE", "LEAD_ONLY"),
            context=_scope_context(brief),
        )
        return not (
            classification.band is DecisionBand.ACCEPT
            and classification.label in {"OUT_OF_SCOPE", "LEAD_ONLY"}
        )

    def _excerpt_contradicts_question(
        self,
        questions: tuple[PlannedQuestion, ...],
        fragment: EvidenceFragment,
    ) -> bool:
        question = next(
            (
                item.question
                for item in questions
                if item.question_id == fragment.question_id
            ),
            "",
        )
        if not question:
            return False
        score = self.decision_models.entailment.score(fragment.excerpt, question)
        return score.band is DecisionBand.REJECT

    def _claim_contradicted(self, item, fragments: dict[str, EvidenceFragment]) -> bool:
        premise = " ".join(
            fragments[fragment_id].excerpt
            for fragment_id in item.supporting_ids
            if fragment_id in fragments
        )
        if not premise:
            return False
        score = self.decision_models.entailment.score(premise, str(item.value))
        return score.band is DecisionBand.REJECT


def _excerpt_in_source(excerpt: str, body: str | None) -> bool:
    return body is not None and bool(excerpt.strip()) and excerpt in body


def _scope_context(brief: ResearchBrief) -> str:
    scope = brief.scope
    return " ".join(
        (
            scope.world_id,
            " ".join(scope.subject_ids),
            scope.continuity,
            scope.era_or_timepoint,
            scope.branch_id,
            " ".join(scope.conditions),
        )
    )


def _scope_view(brief: ResearchBrief) -> ResearchScopeView:
    return ResearchScopeView(
        world_id=brief.scope.world_id,
        subject_ids=brief.scope.subject_ids,
        continuity=brief.scope.continuity,
        era_or_timepoint=brief.scope.era_or_timepoint,
        conditions=brief.scope.conditions,
        branch_id=brief.scope.branch_id,
    )


def _evidence_record(fragment: EvidenceFragment) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=fragment.fragment_id,
        support_role=fragment.support_role,
        world_id=fragment.world_id,
        subject_ids=fragment.subject_ids,
        continuity=fragment.continuity,
        era_or_timepoint=fragment.era_or_timepoint,
        branch_id=fragment.branch_id,
        conditions=fragment.conditions,
    )


def _promotion_inputs(
    brief: ResearchBrief,
    subject_id: str,
    item,
    verdict: str,
    fragments: dict[str, EvidenceFragment],
    source_by_id: dict,
) -> PromotionInputs:
    evidence = {
        fragment_id: _evidence_record(fragment)
        for fragment_id, fragment in fragments.items()
    }
    sources = []
    for fragment_id in item.supporting_ids:
        fragment = fragments.get(fragment_id)
        source = (
            source_by_id.get(fragment.source_id) if fragment is not None else None
        )
        if source is None:
            sources.append(SourceRef(source_id="", source_class="UNRESOLVED"))
            continue
        sources.append(
            SourceRef(
                source_id=source.source_id,
                source_class=source.source_class,
                lineage_id=source.lineage_id,
            )
        )
    return PromotionInputs(
        field_name=item.name,
        field_value=item.value,
        audit_verdict=verdict,
        contradicting_ids=item.contradicting_ids,
        evidence=EvidenceEligibilityInputs(
            scope=_scope_view(brief),
            supporting_ids=item.supporting_ids,
            contradicting_ids=item.contradicting_ids,
            evidence=evidence,
            field_name=item.name,
            field_value=item.value,
        ),
        sources=tuple(sources),
        high_impact=item.high_impact or bool(item.contradicting_ids),
        subject_id=subject_id,
    )
