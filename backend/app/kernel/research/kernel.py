from __future__ import annotations

from dataclasses import dataclass, field

from app.kernel.decisions.acquisition import (
    AcquisitionCandidate,
    AcquisitionUrlInputs,
    decide_acquisition_batch,
    decide_acquisition_url,
)
from app.kernel.decisions.audit import ProposalAuditView, decide_audit_batch
from app.kernel.decisions.base import Decision, DecisionBatch
from app.kernel.decisions.completion import (
    CompletionInputs,
    decide_completion,
    decide_question_batch,
    resolve_question_ids,
)
from app.kernel.decisions.evidence import (
    EvidenceEligibilityInputs,
    EvidenceRecord,
    EvidenceRoutingInputs,
    ResearchScopeView,
    decide_evidence_routing,
)
from app.kernel.decisions.gap_loop import GapLoopInputs, decide_gap_batch
from app.kernel.decisions.grounding import (
    ExcerptGroundingInputs,
    GroundingFragment,
    decide_excerpt_grounding,
)
from app.kernel.decisions.promotion import (
    PromotionInputs,
    SourceRef,
    decide_promotion_batch,
)
from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)
from app.kernel.research.ports import (
    AcquiredSource,
    EvidenceFragment,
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
    batches: tuple[DecisionBatch, ...]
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
    batches: list[DecisionBatch] = field(default_factory=list)
    new_evidence: bool = True


class ResearchKernel:
    """Run a scoped research brief using ports for IO and models for decisions.

    Ports perform work that decision models cannot: planning, fetching,
    extraction, synthesis, and audit calls. After each snapshot arrives, a
    decision model places every item in one pass.
    """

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
            acquisition = decide_acquisition_batch(
                tuple(
                    AcquisitionCandidate(
                        subject_id=candidate.source_id,
                        url=candidate.url,
                        resolved_addresses=candidate.resolved_addresses,
                    )
                    for candidate in discovered
                )
            )
            _record(state, acquisition)
            allowed_ids = set(acquisition.ids_for("FETCH"))
            allowed_candidates = tuple(
                candidate
                for candidate in discovered
                if candidate.source_id in allowed_ids
            )
            sources = (
                ports.acquire(brief, questions, allowed_candidates)
                if allowed_candidates
                else ()
            )
            candidate_by_id = {
                candidate.source_id: candidate for candidate in allowed_candidates
            }
            allowed_sources = []
            for source in sources:
                candidate = candidate_by_id.get(source.source_id)
                if candidate is None:
                    continue
                acquired_decision = decide_acquisition_url(
                    AcquisitionUrlInputs(
                        url=source.url,
                        resolved_addresses=source.resolved_addresses,
                    )
                )
                if not acquired_decision.allowed:
                    state.decisions.append(acquired_decision)
                    continue
                if (
                    source.url != candidate.url
                    or tuple(source.resolved_addresses)
                    != tuple(candidate.resolved_addresses)
                ):
                    state.decisions.append(
                        Decision(
                            model="acquisition_url",
                            outcome="BLOCK",
                            allowed=False,
                            reasons=("ACQUIRED_SOURCE_MISMATCH",),
                            subject_id=source.source_id,
                            destination="BLOCK",
                        )
                    )
                    continue
                allowed_sources.append(source)
                state.sources[source.source_id] = source
            allowed_sources = tuple(allowed_sources)

            fragments = ports.extract(brief, questions, allowed_sources)
            grounding = decide_excerpt_grounding(
                ExcerptGroundingInputs(
                    fragments=tuple(
                        GroundingFragment(
                            fragment_id=fragment.fragment_id,
                            source_id=fragment.source_id,
                            excerpt=fragment.excerpt,
                        )
                        for fragment in fragments
                    ),
                    source_bodies={
                        source_id: source.body
                        for source_id, source in state.sources.items()
                    },
                )
            )
            _record(state, grounding)
            grounded_ids = set(grounding.ids_for("KEEP"))
            before = set(state.fragments)
            for fragment in fragments:
                if fragment.fragment_id not in grounded_ids:
                    continue
                state.fragments[fragment.fragment_id] = fragment
                state.question_fragments.setdefault(fragment.question_id, []).append(
                    fragment.fragment_id
                )
            state.new_evidence = bool(set(state.fragments) - before)

            evidence_batch = decide_evidence_routing(
                EvidenceRoutingInputs(
                    scope=scope,
                    evidence=tuple(
                        _evidence_record(fragment)
                        for fragment in state.fragments.values()
                    ),
                )
            )
            _record(state, evidence_batch)
            synthesis_ids = {
                decision.subject_id
                for decision in evidence_batch.decisions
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

            audit_batch = decide_audit_batch(
                tuple(
                    ProposalAuditView(
                        proposal_id=proposal.proposal_id,
                        field_verdicts=tuple(
                            verdict_by_field.get((proposal.proposal_id, item.name), "")
                            for item in proposal.fields
                        ),
                        required_field_count=len(proposal.fields),
                    )
                    for proposal in proposals
                )
            )
            _record(state, audit_batch)
            accepted_proposals = set(audit_batch.ids_for("PROMOTE"))

            promotion_inputs = []
            field_lookup = {}
            for proposal in proposals:
                if proposal.proposal_id not in accepted_proposals:
                    continue
                for item in proposal.fields:
                    subject_id = f"{proposal.proposal_id}:{item.name}"
                    field_lookup[subject_id] = (proposal, item)
                    promotion_inputs.append(
                        _promotion_inputs(
                            brief,
                            subject_id,
                            item,
                            verdict_by_field.get((proposal.proposal_id, item.name), ""),
                            state.fragments,
                            source_by_id,
                        )
                    )
            promotion_batch = decide_promotion_batch(tuple(promotion_inputs))
            _record(state, promotion_batch)

            state.rejected_at_verify = bool(audit_batch.ids_for("HOLD")) or bool(
                promotion_batch.ids_for("REJECT")
            )
            duplicate_promotions = 0
            for decision in promotion_batch.for_destination("CANON"):
                proposal, item = field_lookup[decision.subject_id]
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

            resolved = resolve_question_ids(
                planned_ids, state.question_fragments, state.accepted_fragment_ids
            )
            question_batch = decide_question_batch(
                frozenset(planned_ids), frozenset(resolved)
            )
            _record(state, question_batch)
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
                    unresolved_audit_decisions=len(audit_batch.ids_for("HOLD")),
                    duplicate_promotions=duplicate_promotions,
                    accepted_or_reused_canon=bool(state.canon),
                    rejected_at_verify=state.rejected_at_verify,
                )
            )
            state.decisions.append(completion)
            gap_batch = decide_gap_batch(
                GapLoopInputs(
                    outcome=completion.outcome,
                    unresolved_question_ids=frozenset(question_batch.ids_for("GAP")),
                    rejected_at_verify=state.rejected_at_verify,
                    loop_count=loop_count,
                    max_gap_loops=brief.max_gap_loops,
                    new_evidence_this_loop=state.new_evidence,
                )
            )
            _record(state, gap_batch)
            if gap_batch.outcome != "CONTINUE":
                return ResearchResult(
                    outcome=completion.outcome,
                    canon=tuple(state.canon),
                    gaps=question_batch.ids_for("GAP"),
                    decisions=tuple(state.decisions),
                    batches=tuple(state.batches),
                    loop_count=loop_count,
                )
            loop_count += 1


def _record(state: _LoopState, batch: DecisionBatch) -> None:
    state.batches.append(batch)
    state.decisions.extend(batch.decisions)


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
    sources = tuple(sources)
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
        sources=sources,
        high_impact=item.high_impact or bool(item.contradicting_ids),
        subject_id=subject_id,
    )
