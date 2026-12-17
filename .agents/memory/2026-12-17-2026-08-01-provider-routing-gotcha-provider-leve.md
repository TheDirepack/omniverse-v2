---
id: "2026-12-17-2026-08-01-provider-routing-gotcha-provider-leve"
type: "gotcha"
status: "active"
confidence: "inferred"
updated: "2026-12-17T16:49:58Z"
tags: ["provider-routing", "structured-output", "legacy-memory"]
supersedes: []
sources: [".opencode/archive/legacy-memory-2026-12-17/napkin.md"]
---

2026-08-01 provider-routing gotcha: provider-level route candidates expand into distinct model executions. Scope structured-output suppression to `(route_candidate_id, provider_model_id)`, never the candidate ID alone.
