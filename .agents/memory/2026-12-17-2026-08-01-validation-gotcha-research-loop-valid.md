---
id: "2026-12-17-2026-08-01-validation-gotcha-research-loop-valid"
type: "gotcha"
status: "active"
confidence: "inferred"
updated: "2026-12-17T16:49:04Z"
tags: ["validation", "research-loop", "legacy-memory"]
supersedes: []
sources: [".opencode/archive/legacy-memory-2026-12-17/napkin.md"]
---

2026-08-01 validation gotcha: research-loop validation requires durable workflow and direct JSONL log evidence. Reset only through `/settings/health/reset/worlds`, exercise the normal research lifecycle, and correlate persisted run data with `agent.jsonl`, `server.jsonl`, `remote-server.jsonl`, and the startup log.
