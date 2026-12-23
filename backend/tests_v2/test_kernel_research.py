from __future__ import annotations

import pytest

from app.kernel.research.kernel import ResearchKernel
from app.kernel.research.ports import (
    AcquiredSource,
    AuditVerdict,
    EvidenceFragment,
    PlannedQuestion,
    ProposalField,
    ResearchBrief,
    ResearchScope,
    SourceCandidate,
    StructuredProposal,
)


def _brief(**overrides: object) -> ResearchBrief:
    payload = {
        "brief_id": "brief-1",
        "scope": ResearchScope(
            world_id="w1",
            subject_ids=("engine",),
            continuity="primary",
            era_or_timepoint="standard",
        ),
        "objective": "Record evidenced output.",
        "wiki_qualified": True,
        "wiki_discovery_attempted": True,
    }
    payload.update(overrides)
    return ResearchBrief(**payload)  # type: ignore[arg-type]


class _HappyPorts:
    def inventory(self, brief: ResearchBrief) -> tuple[str, ...]:
        return ()

    def plan(self, brief: ResearchBrief, inventory: tuple[str, ...]):
        return (
            PlannedQuestion("q-output", "What is the output?", ("engine output",)),
        )

    def pending_wiki_pages(self, brief: ResearchBrief) -> int:
        return 1

    def discover(self, brief, questions):
        return (
            SourceCandidate(
                source_id="src-1",
                url="https://example.test/engine",
                source_class="PRIMARY",
                lineage_id="manual",
                resolved_addresses=("93.184.216.34",),
            ),
        )

    def acquire(self, brief, questions, candidates):
        return tuple(
            AcquiredSource(
                source_id=candidate.source_id,
                url=candidate.url,
                source_class=candidate.source_class,
                lineage_id=candidate.lineage_id,
                body="The engine produces 40 MW.",
                resolved_addresses=candidate.resolved_addresses,
            )
            for candidate in candidates
        )

    def extract(self, brief, questions, sources):
        scope = brief.scope
        return (
            EvidenceFragment(
                fragment_id="frag-1",
                question_id="q-output",
                source_id="src-1",
                excerpt="The engine produces 40 MW.",
                support_role="SUPPORTS",
                world_id=scope.world_id,
                subject_ids=scope.subject_ids,
                continuity=scope.continuity,
                era_or_timepoint=scope.era_or_timepoint,
                branch_id=scope.branch_id,
                conditions=scope.conditions,
            ),
        )

    def synthesize(self, brief, fragments):
        return (
            StructuredProposal(
                proposal_id="prop-1",
                kind="SPECIFICATION",
                fields=(
                    ProposalField(
                        name="output",
                        value="40 MW",
                        supporting_ids=("frag-1",),
                    ),
                ),
            ),
        )

    def audit(self, brief, proposals, fragments):
        return (
            AuditVerdict("prop-1", "output", "ACCEPT", "EXACT_SUPPORT"),
        )


class _UnsupportedPorts(_HappyPorts):
    def extract(self, brief, questions, sources):
        return ()

    def synthesize(self, brief, fragments):
        return ()

    def audit(self, brief, proposals, fragments):
        return ()


class _ContradictedPorts(_HappyPorts):
    def audit(self, brief, proposals, fragments):
        return (
            AuditVerdict("prop-1", "output", "CONTRADICTED", "CONFLICT"),
        )


@pytest.mark.unit
def test_research_kernel_promotes_only_accepted_evidence_backed_fields() -> None:
    result = ResearchKernel().run(_brief(), _HappyPorts())
    assert result.outcome == "COMPLETE"
    assert result.canon[0].value == "40 MW"
    assert result.canon[0].fragment_ids == ("frag-1",)
    assert any(
        item.model == "promotion_batch" and item.destination == "CANON"
        for item in result.decisions
    )
    assert any(batch.model == "promotion_batch" for batch in result.batches)


@pytest.mark.unit
def test_research_kernel_does_not_promote_without_evidence() -> None:
    result = ResearchKernel().run(_brief(max_gap_loops=0), _UnsupportedPorts())
    assert result.outcome == "PARTIAL"
    assert result.canon == ()
    assert result.gaps == ("q-output",)


@pytest.mark.unit
def test_research_kernel_keeps_contradicted_fields_out_of_canon() -> None:
    result = ResearchKernel().run(_brief(max_gap_loops=0), _ContradictedPorts())
    assert result.outcome == "PARTIAL"
    assert result.canon == ()
    assert any(
        item.model == "audit_batch" and item.outcome == "CONTRADICTED"
        for item in result.decisions
    )
    assert any(
        item.model == "completion"
        and "INVALIDATING_CONFLICTS_OPEN" in item.reasons
        for item in result.decisions
    )


@pytest.mark.unit
def test_research_kernel_blocks_private_acquisition_targets() -> None:
    class _PrivatePorts(_HappyPorts):
        def discover(self, brief, questions):
            return (
                SourceCandidate(
                    source_id="src-private",
                    url="http://127.0.0.1/engine",
                    source_class="PRIMARY",
                    lineage_id="manual",
                    resolved_addresses=("127.0.0.1",),
                ),
            )

        def acquire(self, brief, questions, candidates):
            assert candidates == ()
            return ()

        def extract(self, brief, questions, sources):
            assert sources == ()
            return ()

        def synthesize(self, brief, fragments):
            return ()

        def audit(self, brief, proposals, fragments):
            return ()

    result = ResearchKernel().run(_brief(max_gap_loops=0), _PrivatePorts())
    assert result.canon == ()
    assert any(
        item.model == "acquisition_batch" and item.destination == "BLOCK"
        for item in result.decisions
    )


@pytest.mark.unit
def test_gap_loop_keeps_unofficial_rejected_on_empty_later_loop() -> None:
    class _UnofficialThenEmpty(_HappyPorts):
        def __init__(self) -> None:
            self.discoveries = 0

        def discover(self, brief, questions):
            self.discoveries += 1
            if self.discoveries > 1:
                return ()
            return (
                SourceCandidate(
                    source_id="src-unofficial",
                    url="https://example.test/engine",
                    source_class="UNOFFICIAL",
                    lineage_id="manual",
                    resolved_addresses=("93.184.216.34",),
                ),
            )

        def acquire(self, brief, questions, candidates):
            return tuple(
                AcquiredSource(
                    source_id=candidate.source_id,
                    url=candidate.url,
                    source_class=candidate.source_class,
                    lineage_id=candidate.lineage_id,
                    body="The engine produces 40 MW.",
                    resolved_addresses=candidate.resolved_addresses,
                )
                for candidate in candidates
            )

        def extract(self, brief, questions, sources):
            if not sources:
                return ()
            source = sources[0]
            scope = brief.scope
            return (
                EvidenceFragment(
                    fragment_id="frag-1",
                    question_id="q-output",
                    source_id=source.source_id,
                    excerpt="The engine produces 40 MW.",
                    support_role="SUPPORTS",
                    world_id=scope.world_id,
                    subject_ids=scope.subject_ids,
                    continuity=scope.continuity,
                    era_or_timepoint=scope.era_or_timepoint,
                    branch_id=scope.branch_id,
                    conditions=scope.conditions,
                ),
            )

    result = ResearchKernel().run(_brief(max_gap_loops=1), _UnofficialThenEmpty())
    assert result.outcome == "PARTIAL"
    assert result.canon == ()
    assert result.loop_count == 1
    assert any(
        item.model == "promotion_batch" and "INELIGIBLE_SOURCE_CLASS" in item.reasons
        for item in result.decisions
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("url", "addresses"),
    [
        ("https://example.test/engine", ()),
        ("http://127.0.0.1/engine", ()),
        ("http://169.254.169.254/latest", ("169.254.169.254",)),
        ("https://user:pass@example.test/engine", ("93.184.216.34",)),
    ],
)
def test_research_kernel_fails_closed_on_unresolved_or_unsafe_urls(
    url: str, addresses: tuple[str, ...]
) -> None:
    class _UnsafePorts(_HappyPorts):
        def discover(self, brief, questions):
            return (
                SourceCandidate(
                    source_id="src-unsafe",
                    url=url,
                    source_class="PRIMARY",
                    lineage_id="manual",
                    resolved_addresses=addresses,
                ),
            )

        def acquire(self, brief, questions, candidates):
            assert candidates == ()
            return ()

        def extract(self, brief, questions, sources):
            assert sources == ()
            return ()

        def synthesize(self, brief, fragments):
            return ()

        def audit(self, brief, proposals, fragments):
            return ()

    result = ResearchKernel().run(_brief(max_gap_loops=0), _UnsafePorts())
    assert result.outcome != "COMPLETE"
    assert result.canon == ()
    assert any(
        item.model == "acquisition_batch" and item.destination == "BLOCK"
        for item in result.decisions
    )


@pytest.mark.unit
def test_research_kernel_rejects_ungrounded_excerpts_before_synthesis() -> None:
    class _UngroundedPorts(_HappyPorts):
        def extract(self, brief, questions, sources):
            fragment = super().extract(brief, questions, sources)[0]
            return (
                EvidenceFragment(
                    fragment_id=fragment.fragment_id,
                    question_id=fragment.question_id,
                    source_id=fragment.source_id,
                    excerpt="Invented output of 9000 MW.",
                    support_role=fragment.support_role,
                    world_id=fragment.world_id,
                    subject_ids=fragment.subject_ids,
                    continuity=fragment.continuity,
                    era_or_timepoint=fragment.era_or_timepoint,
                    branch_id=fragment.branch_id,
                    conditions=fragment.conditions,
                ),
            )

        def synthesize(self, brief, fragments):
            assert fragments == ()
            return ()

        def audit(self, brief, proposals, fragments):
            return ()

    result = ResearchKernel().run(_brief(max_gap_loops=0), _UngroundedPorts())
    assert result.outcome != "COMPLETE"
    assert result.canon == ()
    assert any(
        item.model == "excerpt_grounding" and item.destination == "REJECT"
        for item in result.decisions
    )


@pytest.mark.unit
def test_research_kernel_does_not_synthesize_rejected_evidence() -> None:
    seen: list[tuple[str, ...]] = []

    class _OutOfScopePorts(_HappyPorts):
        def extract(self, brief, questions, sources):
            fragment = super().extract(brief, questions, sources)[0]
            return (
                fragment,
                EvidenceFragment(
                    fragment_id="frag-wrong",
                    question_id=fragment.question_id,
                    source_id=fragment.source_id,
                    excerpt=fragment.excerpt,
                    support_role="SUPPORTS",
                    world_id=fragment.world_id,
                    subject_ids=fragment.subject_ids,
                    continuity="alternate",
                    era_or_timepoint=fragment.era_or_timepoint,
                    branch_id=fragment.branch_id,
                    conditions=fragment.conditions,
                ),
            )

        def synthesize(self, brief, fragments):
            seen.append(tuple(item.fragment_id for item in fragments))
            return super().synthesize(brief, fragments)

    result = ResearchKernel().run(_brief(), _OutOfScopePorts())
    assert seen == [("frag-1",)]
    assert result.outcome == "COMPLETE"
    assert any(
        item.model == "evidence_routing"
        and item.subject_id == "frag-wrong"
        and item.destination == "REJECT"
        for item in result.decisions
    )


@pytest.mark.unit
def test_research_kernel_revalidates_acquired_source_against_fetch_candidate() -> None:
    class _BaitAndSwitchPorts(_HappyPorts):
        def acquire(self, brief, questions, candidates):
            candidate = candidates[0]
            return (
                AcquiredSource(
                    source_id=candidate.source_id,
                    url="http://127.0.0.1/secret",
                    source_class=candidate.source_class,
                    lineage_id=candidate.lineage_id,
                    body="The engine produces 40 MW.",
                    resolved_addresses=("127.0.0.1",),
                ),
            )

        def extract(self, brief, questions, sources):
            assert sources == ()
            return ()

        def synthesize(self, brief, fragments):
            return ()

        def audit(self, brief, proposals, fragments):
            return ()

    result = ResearchKernel().run(_brief(max_gap_loops=0), _BaitAndSwitchPorts())
    assert result.outcome != "COMPLETE"
    assert result.canon == ()
    assert any(
        item.reasons
        in {("NON_PUBLIC_ADDRESS",), ("ACQUIRED_SOURCE_MISMATCH",)}
        for item in result.decisions
    )


@pytest.mark.unit
def test_research_kernel_loop_zero_without_discovery_is_not_new_evidence() -> None:
    class _EmptyDiscoveryPorts(_HappyPorts):
        def discover(self, brief, questions):
            return ()

        def acquire(self, brief, questions, candidates):
            assert candidates == ()
            return ()

        def extract(self, brief, questions, sources):
            return ()

        def synthesize(self, brief, fragments):
            return ()

        def audit(self, brief, proposals, fragments):
            return ()

    result = ResearchKernel().run(_brief(max_gap_loops=1), _EmptyDiscoveryPorts())
    assert result.outcome == "PARTIAL"
    assert result.loop_count == 0
    assert any(
        item.model == "gap_batch" and "DIMINISHING_RETURNS" in item.reasons
        for item in result.decisions
    )
