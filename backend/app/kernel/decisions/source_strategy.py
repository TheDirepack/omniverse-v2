from __future__ import annotations

from dataclasses import dataclass

from app.kernel.decisions.base import Decision


@dataclass(frozen=True, slots=True)
class SourceStrategyInputs:
    wiki_qualified: bool
    pending_wiki_pages: int
    wiki_discovery_attempted: bool
    external_recovery_allowed: bool


def decide_source_strategy(inputs: SourceStrategyInputs) -> Decision:
    if inputs.pending_wiki_pages > 0:
        return Decision(
            model="source_strategy",
            outcome="USE_WIKI_INVENTORY",
            allowed=True,
            reasons=("PENDING_WIKI_PAGES", "DEFER_EXTERNAL_WORK"),
        )
    if not inputs.wiki_qualified and not inputs.wiki_discovery_attempted:
        return Decision(
            model="source_strategy",
            outcome="DISCOVER_WIKI",
            allowed=True,
            reasons=("NO_QUALIFIED_WIKI_PROFILE",),
        )
    if inputs.wiki_qualified and not inputs.external_recovery_allowed:
        return Decision(
            model="source_strategy",
            outcome="STOP_WIKI_ONLY",
            allowed=False,
            reasons=("WIKI_EXHAUSTED", "EXTERNAL_RECOVERY_DISABLED"),
        )
    return Decision(
        model="source_strategy",
        outcome="ALLOW_SEARCH",
        allowed=True,
        reasons=("EXTERNAL_DISCOVERY_PERMITTED",),
    )
