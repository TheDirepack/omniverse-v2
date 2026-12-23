# Omniverse architecture: decision-model foundation

This document is the source of truth for the from-scratch architectural overhaul.
The deployed application is still `backend/app/v2/`. The new foundation lives in
`backend/app/kernel/` and owns genuine domain judgment: canon, evidence,
research completion, gap loops, source strategy, and wiki page selection.

## Distilled goals

Omniverse is a local, single-operator research system for fictional universes.
Its job is to turn a scoped research request into inspectable knowledge.

The product is complete only when:

1. Research is scoped by world, subject, continuity, era, branch, and conditions.
2. Sources are acquired and preserved with provenance.
3. Claims are proposed from exact evidence, not from model memory or search snippets.
4. Independent audit and deterministic policy decide what may enter canon.
5. Unknowns, contradictions, and partial outcomes remain explicit.
6. Canon is versioned, evidence-linked, and retrievable from field to source revision.
7. Provider routing, retries, and recovery are durable and inspectable.

Tiering and theory remain later products. They consume accepted research; they do
not define it. The useful operator surfaces are research, knowledge, validation,
provenance, flow, logs, and settings, rendered with FastAPI, Jinja, and HTMX over
one SQLite database.

The durable ideas that survived every rebuild:

- Evidence before synthesis.
- Claims, not pages, are the unit of verification.
- Scope is mandatory.
- Unknown is a valid result.
- Contradictions are retained.
- Models propose; application policy decides.
- Workspace research stays provisional until promotion.

## Diagnosis of the current mess

The repository contains three overlapping stories: a V1 LangGraph/five-database
platform, a proposed V2 rebuild, and the deployed V2 runtime. V1 source was
removed, but stale docs, changelog claims, and local tool state remained.

The deployed V2 runtime is about 16,000 lines in one flat package. The main
problems are structural:

| Problem | Where it shows up | Why it matters |
|---|---|---|
| God modules | `workflow.py` is now the scout/acquire executor; extract through complete live in `research_pipeline.py`. `views.py` (~1,900) and `acquisition.py` (~1,400) still concentrate HTTP and presentation | Decisions, SQL, prompts, retries, and HTTP previously lived together |
| Implicit policy | Promotion, completion, wiki-first deferral, routing skips, and gap loops were inline conditionals | Behavior is hard to test without the whole runtime |
| Scattered state | Run kernel, workflow checkpoints, wiki queues, provider health, and UI persistence each encode control flow | Recovery and completion are difficult to reason about |
| Documentation drift | `docs/rebuild/`, `docs/RECONSTRUCTION_GUIDE/`, `docs/CODEMAPS_V2/`, and archive notes disagree about what is current | Agents and humans reconstruct the wrong system |
| Product miss | Offline tests pass; the 2026-09-07 live audit never reached COMPLETE with accepted canon | Passing steps is not the same as answering the research goal |
| Repo hygiene | `.superpowers/` local brainstorm state was tracked even though `.gitignore` already excluded it | Local agent state does not belong in git |

V2 already had a few decision-like helpers (`legal_transition`,
`evaluate_completion`, evidence eligibility). They were exceptions. Most control
flow was still imperative and mixed with IO.

## Target architecture

Rebuild around a small kernel:

```text
Operator / HTMX / API
        |
        v
Application commands and queries
        |
        v
Research kernel  ---- ports ----> acquisition, models, persistence, logs
        |
        v
Decision models (pure domain policy)
```

### Boundary

Decision models are only for genuine domain judgment and research policy.
Security guardrails, provider operational plumbing, raw substring checks, and
mechanical lifecycle plumbing belong in adapters and validators.

| Concern | Home |
|---|---|
| Canon promotion, evidence eligibility, source policy, evidence routing, audit aggregation | `backend/app/kernel/decisions/` |
| Completion, gap-loop continuation, wiki-first source strategy, wiki page selection | `backend/app/kernel/decisions/` |
| SSRF, DNS, IP classification, URL parsing, credentials in URLs, redirect re-validation | `backend/app/v2/acquisition.py` (`UrlPolicyError`) |
| Provider cooldowns, credentials, adapter presence, context windows, structured-output failures | `backend/app/v2/routing.py` |
| Exact-excerpt membership and locator checks | validators in `research_pipeline.py` and the research kernel |
| Run-status legality | `LEGAL_TRANSITIONS` / `legal_transition` |
| Retries, leases, cancellation, SQLite writes, HTTP, model calls | adapters and the V2 runtime |

Rules:

1. **Decision models are pure domain policy.** Inputs are explicit snapshots.
   A model returns a `Decision` with `subject_id`, `destination`, and stable
   reason codes. Callers iterate those placements. They do not wrap mechanical
   checks in a `DecisionBatch`.
2. **Execution stays behind ports and adapters.** Discovery, DNS, fetching,
   model calls, parsing, credential resolution, and SQLite writes run in IO
   adapters. Fetching happens only after the acquisition adapter accepts the
   URL.
3. **Models propose; policy promotes.** Audit verdicts are inputs to promotion,
   not canon writes.
4. **Completion is a policy, not a summary.** Unresolved questions, missing
   provenance, missing canon, open conflicts, duplicate promotions, and
   verify-time rejections keep a run PARTIAL.
5. **One durable store.** SQLite remains authoritative. Blobs stay
   content-addressed. Secrets stay write-only.
6. **Migrate by slice.** The V2 runtime keeps serving the UI while domain
   slices move behind kernel decisions. Security and transport stay in
   adapters throughout that migration.

### Decision models in this pass

| Model | Question it answers | Typical outcomes |
|---|---|---|
| `evidence_eligibility` | Can this fragment support this field in this scope? | `ELIGIBLE`, `INELIGIBLE` |
| `source_policy` | Are the cited sources eligible and independent enough? | `ACCEPT`, `REJECT` |
| `promotion` | May this audited field enter canon? | `PROMOTE`, `REJECT` |
| `audit_aggregation` | What is the proposal-level verdict? | `ACCEPT`, `REVISE`, `NEEDS_EVIDENCE`, `CONTRADICTED`, `REJECT` |
| `completion` | Is the research goal actually met? | `COMPLETE`, `PARTIAL` |
| `gap_loop` | Continue, record unknowns, or stop? | `CONTINUE`, `RECORD_UNKNOWNS`, `STOP_*` |
| `source_strategy` | Wiki inventory, wiki discovery, or open search? | `USE_WIKI_INVENTORY`, `DISCOVER_WIKI`, `ALLOW_SEARCH`, `STOP_WIKI_ONLY` |
| `select_wiki_pages` | Which inventory pages answer which questions? | page assignments with question IDs, priority, and score |
| `evidence_routing` | Where does each fragment go? | `SUPPORT`, `QUALIFY`, `CONTRADICT`, `LEAD`, `REJECT` |

`resolve_question_ids` is a plain helper that maps accepted evidence back to
planned questions. `legal_transition` is a boolean table lookup. Neither is a
decision model.

### What decision models cannot do

Decision models select and place domain items. They do not:

- fetch URLs, resolve DNS, parse URLs, or classify IP addresses;
- filter provider candidates, cooldowns, credentials, or context windows;
- check that an excerpt is a substring of a source body;
- retry, lease, cancel, or advance run lifecycle state;
- call language models for planning, extraction, synthesis, or audit;
- parse HTML, PDFs, or images;
- resolve credentials or write SQLite/blob state;
- render HTMX or own worker leases.

Those remain ports, adapters, and validators. After they return a snapshot, the
next domain decision places evidence, sources, proposals, and questions.

### Package layout

```text
backend/app/kernel/
  decisions/          # pure domain policies
  research/           # in-memory research loop and ports
  __main__.py         # deterministic demonstration
backend/app/v2/
  workflow.py         # run lifecycle, scout, acquire
  research_pipeline.py  # extract, synthesize, audit, integrate, complete
  acquisition.py      # URL policy, DNS, fetch, redirects
  routing.py          # provider candidate filtering and fallback
  prompts.py / workflow_support.py
```

The in-memory kernel is runnable without providers or SQLite:

```sh
PYTHONPATH=backend backend/.venv/bin/python -m app.kernel
```

## What this pass implements

- A from-scratch kernel with typed domain decision models and a research loop.
- V2 evidence eligibility, source policy, completion, gap-loop continuation,
  wiki selection, audit aggregation, and field promotion call those models.
- Acquisition URL policy, including IPv6 brackets, multicast, loopback, and
  redirect re-validation, lives in `v2/acquisition.py`.
- Provider candidate filtering lives in `v2/routing.py`.
- Exact-excerpt grounding is a validator next to the locator check.
- Canon policy `source_ranks` feed `SourcePolicy` so rank names such as INDEX
  participate in source eligibility; LEAD remains ineligible.
- Focused unit tests for the domain models, the research kernel, and the
  acquisition adapter.
- This architecture record and a follow-up roadmap.
- Removal of tracked `.superpowers/` local state.

The deployed HTTP/HTMX application still serves the same surfaces. The
acquisition adapter fails closed on DNS, credentials, multicast, and private
addresses. V2 synthesis uses the same grounding validator and evidence-routing
contract, gap loops keep durable canon and accumulated fragments, and IPv6
literals stay bracketed through canonicalization.

## Live COMPLETE blockers

The 2026-09-07 live audit never reached COMPLETE. This pass addresses the
kernel and acquisition-quality defects that can be fixed offline:

- Wiki inventory no longer keeps only the alphabetical prefix of a sitemap.
- Passage selection prefers body text over titles and headings.
- Excerpt grounding sits next to locator validation; fail-closed DNS and URL
  policy sit in the acquisition adapter; source-policy checks stay in the
  kernel.

Live COMPLETE remains blocked until an authorized run proves all of the
following against current provider configuration:

- Default routing no longer depends on retired models or incompatible API
  versions.
- HTTP 503 and structured-output failures recover through the configured
  fallback chain.
- Question-relevant wiki pages are acquired, and selected passages contain
  extractable body evidence rather than headers or infobox-only windows.
- The completion decision is `COMPLETE` with accepted canon and retrievable
  provenance.

Offline tests do not substitute for that live gate.

## Cutover off `backend/app/v2/`

The kernel becomes the runtime only after V2 IO is behind ports:

1. **SQLite adapter.** Implement `ResearchPorts` plus run/lease storage on the
   existing Alembic database. Decision models still receive snapshots; the
   adapter writes effects after each domain pass.
2. **Acquisition adapter.** Keep URL canonicalization, DNS, SSRF blocking, and
   redirect re-validation in the adapter. `discover` returns `SourceCandidate`
   snapshots. `acquire` fetches only URLs the adapter has already accepted.
3. **Provider adapter.** Routing loads candidate and credential snapshots,
   skips ineligible candidates with the existing log codes, then calls
   provider adapters for the remaining candidates.
4. **Model-role adapter.** Plan, extract, synthesize, and audit remain LLM
   ports. Excerpt membership stays a validator. Evidence routing, promotion,
   and completion stay kernel decisions.
5. **HTMX adapter.** Views read query projections of runs, evidence, canon,
   gaps, and logs. They do not decide promotion or completion.
6. **Delete the split brain.** After those adapters serve the UI, retire
   `workflow.py` orchestration and keep `backend/app/v2/` only as adapter
   modules or remove it.

## Prioritized roadmap

1. **Passage and body selection.** Choose extractable body windows, drop
   heading-only and infobox-only passages, and keep locator provenance.
2. **Open-search lead prioritization.** Rank search leads by question
   relevance, source class, and remaining budget before acquisition.
3. **Source rank and class assignment.** Assign PRIMARY/OFFICIAL/INDEX/LEAD
   from provenance and policy instead of caller defaults.
4. **Wiki qualification.** Decide whether a wiki profile is qualified for a
   world and which inventory pages still answer unresolved questions.
5. **Retire V2 cleanly.** Install the adapters in the cutover plan, then
   remove `workflow.py` orchestration once the UI reads kernel/query
   projections.
6. **Make completion the product metric.** A run is successful only when the
   completion decision is `COMPLETE` with retrievable provenance. Live
   validation stays blocked until provider configuration, acquisition
   relevance, and passage coverage can satisfy that decision.
7. **Simplify operator surfaces.** Views should render kernel/query
   projections only. Settings, logs, and resets stay operational adapters.
8. **Then, and only then, tiering and theory.** Both consume accepted canon
   through their own decision models: deterministic classification, and theory
   that cannot satisfy canon evidence requirements.
9. **Documentation cutover.** Keep this file and the V2 codemaps until the
   runtime moves; then retire rebuild/reconstruction docs that describe
   superseded layouts.

## Non-goals for the overhaul

- Multi-user auth, distributed workers, or a JavaScript frontend.
- Letting a model mark research complete.
- Treating wiki snippets, MiniCPM rewrites, or search leads as evidence.
- Putting SSRF, DNS, provider routing, retries, leases, or IO into decision
  models.
- Starting tiering or theory before research completion is reliable.
