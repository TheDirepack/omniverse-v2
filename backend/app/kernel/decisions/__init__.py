"""Deterministic domain policy rules used by the kernel and V2 runtime.

These functions are hard canon and research-control rules. They are not ML
decision models and they are not autoregressive language models.
"""

from app.kernel.decisions.audit import (
    AuditAggregationInputs,
    decide_audit_aggregation,
)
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
    decide_evidence_eligibility,
    decide_evidence_routing,
)
from app.kernel.decisions.gap_loop import GapLoopInputs, decide_gap_loop
from app.kernel.decisions.promotion import (
    PromotionInputs,
    SourceRef,
    decide_promotion,
    decide_source_policy,
)
from app.kernel.decisions.run_transition import LEGAL_TRANSITIONS, legal_transition
from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)
from app.kernel.decisions.wiki_selection import (
    WikiPageView,
    WikiQuestionView,
    WikiSelectionInputs,
    match_score,
    select_wiki_pages,
)

__all__ = [
    "LEGAL_TRANSITIONS",
    "AuditAggregationInputs",
    "CompletionInputs",
    "Decision",
    "EvidenceEligibilityInputs",
    "EvidenceRecord",
    "EvidenceRoutingInputs",
    "GapLoopInputs",
    "PromotionInputs",
    "ResearchScopeView",
    "SourceRef",
    "SourceStrategyInputs",
    "WikiPageView",
    "WikiQuestionView",
    "WikiSelectionInputs",
    "decide_audit_aggregation",
    "decide_completion",
    "decide_evidence_eligibility",
    "decide_evidence_routing",
    "decide_gap_loop",
    "decide_promotion",
    "decide_source_policy",
    "decide_source_strategy",
    "legal_transition",
    "match_score",
    "resolve_question_ids",
    "select_wiki_pages",
]
