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

    def acquire(self, brief, questions):
        return (
            AcquiredSource(
                source_id="src-1",
                url="https://example.test/engine",
                source_class="PRIMARY",
                lineage_id="manual",
                body="The engine produces 40 MW.",
            ),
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
    assert any(item.model == "promotion" and item.allowed for item in result.decisions)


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
        item.model == "audit_aggregation" and item.outcome == "CONTRADICTED"
        for item in result.decisions
    )


@pytest.mark.unit
def test_research_kernel_blocks_private_acquisition_targets() -> None:
    class _PrivatePorts(_HappyPorts):
        def acquire(self, brief, questions):
            return (
                AcquiredSource(
                    source_id="src-private",
                    url="http://127.0.0.1/engine",
                    source_class="PRIMARY",
                    lineage_id="manual",
                    body="secret",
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

    result = ResearchKernel().run(_brief(max_gap_loops=0), _PrivatePorts())
    assert result.canon == ()
    assert any(
        item.model == "acquisition_url" and not item.allowed
        for item in result.decisions
    )
