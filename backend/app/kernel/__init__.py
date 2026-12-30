"""Omniverse kernel: deterministic policy, ML decision ports, and research loop.

Deterministic domain policy rules live in ``decisions``. Discriminative ML
ports live in ``ml``. The deployed FastAPI runtime remains ``app.v2`` until
later migration passes.
"""

from app.kernel.decisions import (
    decide_audit_aggregation,
    decide_completion,
    decide_evidence_eligibility,
    decide_gap_loop,
    decide_promotion,
    decide_source_strategy,
)
from app.kernel.research.kernel import ResearchKernel, ResearchResult

__all__ = [
    "ResearchKernel",
    "ResearchResult",
    "decide_audit_aggregation",
    "decide_completion",
    "decide_evidence_eligibility",
    "decide_gap_loop",
    "decide_promotion",
    "decide_source_strategy",
]
