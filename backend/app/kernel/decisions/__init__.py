"""Pure decision models used by the kernel and the current V2 runtime."""

from app.kernel.decisions.acquisition import (
    AcquisitionCandidate,
    AcquisitionUrlInputs,
    decide_acquisition_batch,
    decide_acquisition_url,
)
from app.kernel.decisions.audit import (
    AuditAggregationInputs,
    ProposalAuditView,
    decide_audit_aggregation,
    decide_audit_batch,
)
from app.kernel.decisions.base import Decision, DecisionBatch
from app.kernel.decisions.completion import (
    CompletionInputs,
    decide_completion,
    decide_question_batch,
)
from app.kernel.decisions.evidence import (
    EvidenceEligibilityInputs,
    EvidenceRecord,
    EvidenceRoutingInputs,
    ResearchScopeView,
    decide_evidence_eligibility,
    decide_evidence_routing,
)
from app.kernel.decisions.gap_loop import (
    GapLoopInputs,
    decide_gap_batch,
    decide_gap_loop,
)
from app.kernel.decisions.grounding import (
    ExcerptGroundingInputs,
    GroundingFragment,
    decide_excerpt_grounding,
)
from app.kernel.decisions.promotion import (
    PromotionInputs,
    SourceRef,
    decide_promotion,
    decide_promotion_batch,
    decide_source_policy,
)
from app.kernel.decisions.routing import (
    RouteBatchInputs,
    RouteCandidateInputs,
    decide_route_batch,
    decide_route_candidate,
)
from app.kernel.decisions.run_transition import (
    LEGAL_TRANSITIONS,
    decide_run_transition,
    legal_transition,
)
from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)
from app.kernel.decisions.wiki_selection import (
    WikiPageView,
    WikiQuestionView,
    WikiSelectionInputs,
    decide_wiki_selection,
    select_wiki_pages,
)

__all__ = [
    "LEGAL_TRANSITIONS",
    "AcquisitionCandidate",
    "AcquisitionUrlInputs",
    "AuditAggregationInputs",
    "CompletionInputs",
    "Decision",
    "DecisionBatch",
    "EvidenceEligibilityInputs",
    "EvidenceRecord",
    "EvidenceRoutingInputs",
    "ExcerptGroundingInputs",
    "GapLoopInputs",
    "GroundingFragment",
    "PromotionInputs",
    "ProposalAuditView",
    "ResearchScopeView",
    "RouteBatchInputs",
    "RouteCandidateInputs",
    "SourceRef",
    "SourceStrategyInputs",
    "WikiPageView",
    "WikiQuestionView",
    "WikiSelectionInputs",
    "decide_acquisition_batch",
    "decide_acquisition_url",
    "decide_audit_aggregation",
    "decide_audit_batch",
    "decide_completion",
    "decide_evidence_eligibility",
    "decide_evidence_routing",
    "decide_excerpt_grounding",
    "decide_gap_batch",
    "decide_gap_loop",
    "decide_promotion",
    "decide_promotion_batch",
    "decide_question_batch",
    "decide_route_batch",
    "decide_route_candidate",
    "decide_run_transition",
    "decide_source_policy",
    "decide_source_strategy",
    "decide_wiki_selection",
    "legal_transition",
    "select_wiki_pages",
]
