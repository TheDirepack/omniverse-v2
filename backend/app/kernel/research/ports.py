from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ResearchScope:
    world_id: str
    subject_ids: tuple[str, ...]
    continuity: str
    era_or_timepoint: str
    conditions: tuple[str, ...] = ()
    branch_id: str = "main"


@dataclass(frozen=True, slots=True)
class ResearchBrief:
    brief_id: str
    scope: ResearchScope
    objective: str
    max_gap_loops: int = 1
    wiki_qualified: bool = False
    wiki_discovery_attempted: bool = False
    external_recovery_allowed: bool = True


@dataclass(frozen=True, slots=True)
class PlannedQuestion:
    question_id: str
    question: str
    queries: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SourceCandidate:
    """A discovered URL snapshot. Fetching the body is a later port call."""

    source_id: str
    url: str
    source_class: str
    lineage_id: str | None
    resolved_addresses: tuple[str, ...] = ("1.1.1.1",)


@dataclass(frozen=True, slots=True)
class AcquiredSource:
    source_id: str
    url: str
    source_class: str
    lineage_id: str | None
    body: str
    resolved_addresses: tuple[str, ...] = ("1.1.1.1",)


@dataclass(frozen=True, slots=True)
class EvidenceFragment:
    fragment_id: str
    question_id: str
    source_id: str
    excerpt: str
    support_role: str
    world_id: str
    subject_ids: tuple[str, ...]
    continuity: str
    era_or_timepoint: str
    branch_id: str
    conditions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProposalField:
    name: str
    value: object
    supporting_ids: tuple[str, ...]
    contradicting_ids: tuple[str, ...] = ()
    high_impact: bool = False


@dataclass(frozen=True, slots=True)
class StructuredProposal:
    proposal_id: str
    kind: str
    fields: tuple[ProposalField, ...]


@dataclass(frozen=True, slots=True)
class AuditVerdict:
    proposal_id: str
    field_name: str
    verdict: str
    reason_code: str


class ResearchPorts(Protocol):
    def inventory(self, brief: ResearchBrief) -> tuple[str, ...]: ...

    def plan(
        self, brief: ResearchBrief, inventory: tuple[str, ...]
    ) -> tuple[PlannedQuestion, ...]: ...

    def pending_wiki_pages(self, brief: ResearchBrief) -> int: ...

    def discover(
        self, brief: ResearchBrief, questions: tuple[PlannedQuestion, ...]
    ) -> tuple[SourceCandidate, ...]: ...

    def acquire(
        self,
        brief: ResearchBrief,
        questions: tuple[PlannedQuestion, ...],
        candidates: tuple[SourceCandidate, ...],
    ) -> tuple[AcquiredSource, ...]: ...

    def extract(
        self,
        brief: ResearchBrief,
        questions: tuple[PlannedQuestion, ...],
        sources: tuple[AcquiredSource, ...],
    ) -> tuple[EvidenceFragment, ...]: ...

    def synthesize(
        self, brief: ResearchBrief, fragments: tuple[EvidenceFragment, ...]
    ) -> tuple[StructuredProposal, ...]: ...

    def audit(
        self,
        brief: ResearchBrief,
        proposals: tuple[StructuredProposal, ...],
        fragments: tuple[EvidenceFragment, ...],
    ) -> tuple[AuditVerdict, ...]: ...
