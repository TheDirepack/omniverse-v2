"""Run a deterministic in-memory research demonstration."""

from __future__ import annotations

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


class _DemoPorts:
    def inventory(self, brief: ResearchBrief) -> tuple[str, ...]:
        del brief
        return ("known-gap: fusion engine output",)

    def plan(
        self, brief: ResearchBrief, inventory: tuple[str, ...]
    ) -> tuple[PlannedQuestion, ...]:
        del brief, inventory
        return (
            PlannedQuestion(
                question_id="q-output",
                question="What is the fusion engine output?",
                queries=("fusion engine output",),
            ),
        )

    def pending_wiki_pages(self, brief: ResearchBrief) -> int:
        return 1 if brief.wiki_qualified else 0

    def discover(self, brief, questions):
        del brief, questions
        return (
            SourceCandidate(
                source_id="src-1",
                url="https://example.test/fusion-engine",
                source_class="PRIMARY",
                lineage_id="primary-manual",
                resolved_addresses=("93.184.216.34",),
            ),
        )

    def acquire(self, brief, questions, candidates):
        del brief, questions
        bodies = {"src-1": "The fusion engine produces 40 MW."}
        return tuple(
            AcquiredSource(
                source_id=candidate.source_id,
                url=candidate.url,
                source_class=candidate.source_class,
                lineage_id=candidate.lineage_id,
                body=bodies[candidate.source_id],
                resolved_addresses=candidate.resolved_addresses,
            )
            for candidate in candidates
        )

    def extract(self, brief, questions, sources):
        del questions
        source = sources[0]
        scope = brief.scope
        return (
            EvidenceFragment(
                fragment_id="frag-1",
                question_id="q-output",
                source_id=source.source_id,
                excerpt="The fusion engine produces 40 MW.",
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
        del brief, fragments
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
        del brief, proposals, fragments
        return (
            AuditVerdict(
                proposal_id="prop-1",
                field_name="output",
                verdict="ACCEPT",
                reason_code="EXACT_SUPPORT",
            ),
        )


def main() -> None:
    brief = ResearchBrief(
        brief_id="demo",
        scope=ResearchScope(
            world_id="demo-world",
            subject_ids=("fusion-engine",),
            continuity="primary",
            era_or_timepoint="standard",
        ),
        objective="Record evidenced fusion engine output.",
        wiki_qualified=True,
    )
    result = ResearchKernel().run(brief, _DemoPorts())
    print(f"outcome={result.outcome}")
    print(f"canon_fields={len(result.canon)}")
    print(f"gaps={','.join(result.gaps) or '-'}")
    print(f"decisions={len(result.decisions)}")
    for item in result.canon:
        print(f"canon {item.field_name}={item.value} fragments={item.fragment_ids}")


if __name__ == "__main__":
    main()
