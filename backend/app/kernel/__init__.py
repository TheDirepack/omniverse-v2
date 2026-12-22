"""Decision-centric Omniverse kernel.

This package is the from-scratch foundation: pure decision models, a research
loop that separates deciding from executing, and ports for later IO adapters.
The deployed FastAPI runtime remains ``app.v2`` until later migration passes.
"""

from app.kernel.decisions import (
    decide_acquisition_url,
    decide_audit_aggregation,
    decide_completion,
    decide_evidence_eligibility,
    decide_gap_loop,
    decide_promotion,
    decide_route_candidate,
    decide_run_transition,
    decide_source_strategy,
)
from app.kernel.research.kernel import ResearchKernel, ResearchResult

__all__ = [
    "ResearchKernel",
    "ResearchResult",
    "decide_acquisition_url",
    "decide_audit_aggregation",
    "decide_completion",
    "decide_evidence_eligibility",
    "decide_gap_loop",
    "decide_promotion",
    "decide_route_candidate",
    "decide_run_transition",
    "decide_source_strategy",
]
