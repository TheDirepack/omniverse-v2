"""In-memory research loop driven by decision models."""

from app.kernel.research.kernel import ResearchKernel, ResearchResult
from app.kernel.research.ports import (
    AcquiredSource,
    AuditVerdict,
    EvidenceFragment,
    PlannedQuestion,
    ProposalField,
    ResearchBrief,
    ResearchPorts,
    ResearchScope,
    SourceCandidate,
    StructuredProposal,
)

__all__ = [
    "AcquiredSource",
    "AuditVerdict",
    "EvidenceFragment",
    "PlannedQuestion",
    "ProposalField",
    "ResearchBrief",
    "ResearchKernel",
    "ResearchPorts",
    "ResearchResult",
    "ResearchScope",
    "SourceCandidate",
    "StructuredProposal",
]
