---
id: "2026-12-17-2026-09-07-live-testing-constraint-production-cr"
type: "constraint"
status: "active"
confidence: "inferred"
updated: "2026-12-17T16:50:11Z"
tags: ["live-testing", "credentials", "legacy-memory"]
supersedes: []
sources: [".opencode/archive/legacy-memory-2026-12-17/napkin.md"]
---

2026-09-07 live-testing constraint: production credentials are authorized only for separately bounded, read-only live runs with isolated data; implementation regressions remain deterministic. Never print or commit secrets, reset deployed data, or start/stop remote model services without a concrete need.
