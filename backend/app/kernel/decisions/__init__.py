"""Pure decision models used by the kernel and the current V2 runtime."""

from app.kernel.decisions.acquisition import (
    AcquisitionUrlInputs,
    decide_acquisition_url,
)
from app.kernel.decisions.audit import AuditAggregationInputs, decide_audit_aggregation
from app.kernel.decisions.base import Decision
from app.kernel.decisions.completion import CompletionInputs, decide_completion
from app.kernel.decisions.evidence import (
    EvidenceEligibilityInputs,
    EvidenceRecord,
    ResearchScopeView,
    decide_evidence_eligibility,
)
from app.kernel.decisions.gap_loop import GapLoopInputs, decide_gap_loop
from app.kernel.decisions.promotion import (
    PromotionInputs,
    SourceRef,
    decide_promotion,
    decide_source_policy,
)
from app.kernel.decisions.routing import RouteCandidateInputs, decide_route_candidate
from app.kernel.decisions.run_transition import (
    LEGAL_TRANSITIONS,
    decide_run_transition,
    legal_transition,
)
from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)

__all__ = [
    "LEGAL_TRANSITIONS",
    "AcquisitionUrlInputs",
    "AuditAggregationInputs",
    "CompletionInputs",
    "Decision",
    "EvidenceEligibilityInputs",
    "EvidenceRecord",
    "GapLoopInputs",
    "PromotionInputs",
    "ResearchScopeView",
    "RouteCandidateInputs",
    "SourceRef",
    "SourceStrategyInputs",
    "decide_acquisition_url",
    "decide_audit_aggregation",
    "decide_completion",
    "decide_evidence_eligibility",
    "decide_gap_loop",
    "decide_promotion",
    "decide_route_candidate",
    "decide_run_transition",
    "decide_source_policy",
    "decide_source_strategy",
    "legal_transition",
]
