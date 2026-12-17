---
id: "2026-12-17-2026-09-06-validation-gotcha-passing-the-default"
type: "gotcha"
status: "active"
confidence: "inferred"
updated: "2026-12-17T16:48:50Z"
tags: ["validation", "recovery", "legacy-memory"]
supersedes: []
sources: [".opencode/archive/legacy-memory-2026-12-17/napkin.md"]
---

2026-09-06 validation gotcha: passing the default suite is not sufficient evidence of crash recovery. Run `./test.sh --evaluation` for deterministic recovery and evidence gates; require COMPLETE and exactly one canon effect, not merely bounded call counts. Live/network tests require explicit selection.
