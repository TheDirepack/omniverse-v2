---
id: "2026-12-17-2026-08-01-migration-gotcha-the-v2-baseline-alem"
type: "gotcha"
status: "active"
confidence: "inferred"
updated: "2026-12-17T16:49:17Z"
tags: ["alembic", "migrations", "legacy-memory"]
supersedes: []
sources: [".opencode/archive/legacy-memory-2026-12-17/napkin.md"]
---

2026-08-01 migration gotcha: the V2 baseline Alembic migration imports current ORM metadata. Later migration upgrades and baseline teardown must tolerate tables that bootstrap may already create; test downgrade-to-base then re-upgrade.
