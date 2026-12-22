from __future__ import annotations

from dataclasses import dataclass, field

from app.kernel.decisions.acquisition import (
    AcquisitionUrlInputs,
    decide_acquisition_url,
)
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
    ResearchScopeView,
)
from app.kernel.decisions.gap_loop import GapLoopInputs, decide_gap_loop
from app.kernel.decisions.promotion import PromotionInputs, SourceRef, decide_promotion
from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)
from app.kernel.research.ports import (
    EvidenceFragment,
    ResearchBrief,
    ResearchPorts,
    StructuredProposal,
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


@dataclass
class _LoopState:
    fragments: dict[str, EvidenceFragment] = field(default_factory=dict)
    question_fragments: dict[str, list[str]] = field(default_factory=dict)
    canon: list[CanonField] = field(default_factory=list)
    promoted_keys: set[tuple[str, str]] = field(default_factory=set)
    accepted_fragment_ids: set[str] = field(default_factory=set)
    rejected_at_verify: bool = False
    decisions: list[Decision] = field(default_factory=list)
    new_evidence: bool = True


class ResearchKernel:
    """Run a scoped research brief using ports for IO and models for decisions."""

    def run(self, brief: ResearchBrief, ports: ResearchPorts) -> ResearchResult:
        inventory = ports.inventory(brief)
        questions = ports.plan(brief, inventory)
        planned_ids = {question.question_id for question in questions}
        state = _LoopState()
        loop_count = 0
        completion = decide_completion(
            CompletionInputs(
                planned_question_ids=frozenset(planned_ids),
                resolved_question_ids=frozenset(),
                provenance_rate=1.0,
                unresolved_invalidating_conflicts=0,
                unresolved_audit_decisions=0,
                duplicate_promotions=0,
                accepted_or_reused_canon=False,
            )
        )
        state.decisions.append(completion)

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

            sources = ports.acquire(brief, questions) if strategy.allowed else ()
            allowed_sources = []
            for source in sources:
                url_decision = decide_acquisition_url(
                    AcquisitionUrlInputs(
                        url=source.url,
                        resolved_addresses=source.resolved_addresses,
                    )
                )
                state.decisions.append(url_decision)
                if url_decision.allowed:
                    allowed_sources.append(source)

            fragments = ports.extract(brief, questions, tuple(allowed_sources))
            before = set(state.fragments)
            for fragment in fragments:
                state.fragments[fragment.fragment_id] = fragment
                state.question_fragments.setdefault(fragment.question_id, []).append(
                    fragment.fragment_id
                )
            state.new_evidence = bool(set(state.fragments) - before) or loop_count == 0

            proposals = ports.synthesize(brief, tuple(state.fragments.values()))
            verdicts = ports.audit(brief, proposals, tuple(state.fragments.values()))
            verdict_by_field = {
                (item.proposal_id, item.field_name): item.verdict for item in verdicts
            }
            source_by_id = {source.source_id: source for source in allowed_sources}

            state.rejected_at_verify = False
            for proposal in proposals:
                aggregation = decide_audit_aggregation(
                    AuditAggregationInputs(
                        field_verdicts=tuple(
                            verdict_by_field.get((proposal.proposal_id, item.name), "")
                            for item in proposal.fields
                        ),
                        required_field_count=len(proposal.fields),
                    )
                )
                state.decisions.append(aggregation)
                if not aggregation.allowed:
                    state.rejected_at_verify = True
                    continue
                for item in proposal.fields:
                    promotion = self._promote_field(
                        brief,
                        proposal,
                        item,
                        verdict_by_field.get((proposal.proposal_id, item.name), ""),
                        state.fragments,
                        source_by_id,
                    )
                    state.decisions.append(promotion)
                    key = (proposal.proposal_id, item.name)
                    if promotion.allowed and key not in state.promoted_keys:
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
                    elif not promotion.allowed:
                        state.rejected_at_verify = True

            resolved = resolve_question_ids(
                planned_ids, state.question_fragments, state.accepted_fragment_ids
            )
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
                    unresolved_invalidating_conflicts=0,
                    unresolved_audit_decisions=0,
                    duplicate_promotions=0,
                    accepted_or_reused_canon=bool(state.canon),
                    rejected_at_verify=state.rejected_at_verify,
                )
            )
            state.decisions.append(completion)
            gap = decide_gap_loop(
                GapLoopInputs(
                    outcome=completion.outcome,
                    unresolved_question_ids=frozenset(planned_ids - resolved),
                    rejected_at_verify=state.rejected_at_verify,
                    loop_count=loop_count,
                    max_gap_loops=brief.max_gap_loops,
                    new_evidence_this_loop=state.new_evidence,
                )
            )
            state.decisions.append(gap)
            if gap.outcome != "CONTINUE":
                unresolved = tuple(sorted(planned_ids - resolved))
                return ResearchResult(
                    outcome=completion.outcome,
                    canon=tuple(state.canon),
                    gaps=unresolved,
                    decisions=tuple(state.decisions),
                    loop_count=loop_count,
                )
            loop_count += 1

    def _promote_field(
        self,
        brief: ResearchBrief,
        _proposal: StructuredProposal,
        item,
        verdict: str,
        fragments: dict[str, EvidenceFragment],
        source_by_id: dict,
    ) -> Decision:
        evidence = {
            fragment_id: EvidenceRecord(
                evidence_id=fragment.fragment_id,
                support_role=fragment.support_role,
                world_id=fragment.world_id,
                subject_ids=fragment.subject_ids,
                continuity=fragment.continuity,
                era_or_timepoint=fragment.era_or_timepoint,
                branch_id=fragment.branch_id,
                conditions=fragment.conditions,
            )
            for fragment_id, fragment in fragments.items()
        }
        sources = tuple(
            SourceRef(
                source_id=source.source_id,
                source_class=source.source_class,
                lineage_id=source.lineage_id,
            )
            for fragment_id in item.supporting_ids
            if fragment_id in fragments
            for source in [source_by_id.get(fragments[fragment_id].source_id)]
            if source is not None
        )
        scope = ResearchScopeView(
            world_id=brief.scope.world_id,
            subject_ids=brief.scope.subject_ids,
            continuity=brief.scope.continuity,
            era_or_timepoint=brief.scope.era_or_timepoint,
            conditions=brief.scope.conditions,
            branch_id=brief.scope.branch_id,
        )
        return decide_promotion(
            PromotionInputs(
                field_name=item.name,
                field_value=item.value,
                audit_verdict=verdict,
                contradicting_ids=item.contradicting_ids,
                evidence=EvidenceEligibilityInputs(
                    scope=scope,
                    supporting_ids=item.supporting_ids,
                    contradicting_ids=item.contradicting_ids,
                    evidence=evidence,
                    field_name=item.name,
                    field_value=item.value,
                ),
                sources=sources,
                high_impact=item.high_impact or bool(item.contradicting_ids),
            )
        )
