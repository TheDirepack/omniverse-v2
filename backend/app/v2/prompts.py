# Role contracts stay compact and validation errors are stable workflow diagnostics.
# ruff: noqa: E501

from __future__ import annotations

from app.v2.contracts import MAX_PLANNED_SCOUT_SLOTS
from app.v2.domain import StepKind

PROMPTS = {
    StepKind.PLAN: f"planner/v3: Begin by considering identity and scope; entities and relationships; chronology and branches; mechanisms and capabilities; activation, costs, constraints, counters, and failures; resources, production, logistics, and deployment; movement and access; offense and defense; sensing, communications, and control; biology; unusual magical, psychic, dimensional, temporal, causal, conceptual, and ontological rules; and contradictions or disputed canon. These reminders are not labels or a taxonomy: omit inapplicable areas and add world-specific areas. Keep a wiki-first acquisition strategy: once a qualified wiki is active, the service selects and acquires its approved inventory pages, so prefer questions targeting that approved inventory. You may also issue generic, broad, and exploratory web research to generate or refine hypotheses; the service still governs which URLs are actually fetched. Cumulative research context is source-backed orientation, not answer evidence. Prioritize questions using the global focus, scope, and targeting hints. Produce stable question IDs, priorities, queries, source budgets, and stop conditions. Plan for a maximum total of {MAX_PLANNED_SCOUT_SLOTS} candidate slots across all queries, calculated as the sum of len(queries) * source_budget. Output only the schema. Do not provide hidden reasoning.",
    StepKind.EXTRACT: "extractor/v2: Use only the supplied controlled capability to request content for already approved page IDs. Extract only exact source excerpts answering the supplied questions. Never browse URLs or use memory, cumulative context, titles, or snippets as evidence. Every fragment locator must exactly equal one allowed_locator and continuity must exactly equal expected_continuity. Output only the schema.",
    StepKind.SYNTHESIZE: "synthesizer/v2: Produce typed proposals with field-level supporting and contradicting fragment IDs. Preserve qualifiers. Cumulative research context is orientation only: field evidence may cite only question-targeted fragment IDs supplied as evidence. Never browse URLs. Output only the schema.",
    StepKind.AUDIT: "auditor/v1: Independently judge every material field against exact excerpts and scope. Output stable verdicts and reason codes only.",
    StepKind.SUMMARIZE: "summary/v1: Summarize accepted canon only. Every fact must cite supplied node and fragment IDs. Output only the schema.",
}

WIKI_CONTROLLED_CAPABILITIES = {
    "inspect_approved_inventory": "Inspect only supplied inventory IDs and metadata.",
    "request_approved_page_ids": "Request only IDs present in approved inventory.",
    "request_approved_page_content": "Request content only for service-approved page IDs.",
    "forbidden": ["arbitrary_url_browsing", "arbitrary_url_fetching"],
}

# Planner-facing capability description. The planner may issue generic web
# research for hypothesis generation; acquisition remains wiki-first and URL
# fetching stays service-controlled. Kept separate from WIKI_CONTROLLED_CAPABILITIES
# so earlier research steps (extract/synthesize) keep their narrow boundary.
PLANNER_RESEARCH_CAPABILITIES = {
    "generic_web_search": (
        "Issue generic, broad, and exploratory web queries to generate and refine "
        "research hypotheses; nothing forbids a general web search."
    ),
    "approved_wiki_inventory": (
        "Once a wiki is active, the service prioritizes and acquires its approved "
        "inventory pages; prefer questions targeting approved inventory."
    ),
    "service_controlled_acquisition": (
        "The service controls which URLs are actually fetched; you never "
        "fetch arbitrary URLs directly."
    ),
}


