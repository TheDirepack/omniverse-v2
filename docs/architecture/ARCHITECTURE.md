# Omniverse architecture: decision-model foundation

This document is the source of truth for the from-scratch architectural overhaul.
The deployed application is still `backend/app/v2/`. The new foundation lives in
`backend/app/kernel/` and already owns the core research, promotion, routing, and
run-state decisions.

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
Decision models (pure)
```

Rules:

1. **Decision models are pure and batched.** Inputs are explicit snapshots of
   every item under consideration. One pass returns a `DecisionBatch`: a
   placement for each item, with `subject_id` and `destination`.
2. **Execution stays behind ports.** Discovery may snapshot URLs and DNS
   answers. Fetching happens only after the acquisition batch returns `FETCH`.
   Model calls, parsing, credential resolution, and SQLite writes likewise run
   only after a batch says where items go. Those steps cannot be decision
   models.
3. **Models propose; policy promotes.** Audit verdicts are inputs to promotion,
   not canon writes.
4. **Completion is a policy, not a summary.** Unresolved questions, missing
   provenance, missing canon, open conflicts, duplicate promotions, and
   verify-time rejections keep a run PARTIAL. Empty source lists and unresolved
   DNS snapshots fail closed.
5. **One durable store.** SQLite remains authoritative. Blobs stay
   content-addressed. Secrets stay write-only.
6. **Migrate by slice.** The V2 runtime keeps serving the UI while each slice
   moves behind kernel decisions.

### Decision models in this pass

| Model | Question it answers | Typical outcomes |
|---|---|---|
| `run_transition` | May this run move from status A to B? | `TRANSITION`, `REJECT` |
| `evidence_eligibility` | Can this fragment support this field in this scope? | `ELIGIBLE`, `INELIGIBLE` |
| `source_policy` | Are the cited sources eligible and independent enough? | `ACCEPT`, `REJECT` |
| `promotion` | May this audited field enter canon? | `PROMOTE`, `REJECT` |
| `audit_aggregation` | What is the proposal-level verdict? | `ACCEPT`, `REVISE`, `NEEDS_EVIDENCE`, `CONTRADICTED`, `REJECT` |
| `completion` | Is the research goal actually met? | `COMPLETE`, `PARTIAL` |
| `gap_loop` | Continue, record unknowns, or stop? | `CONTINUE`, `RECORD_UNKNOWNS`, `STOP_*` |
| `source_strategy` | Wiki inventory, wiki discovery, or open search? | `USE_WIKI_INVENTORY`, `DISCOVER_WIKI`, `ALLOW_SEARCH`, `STOP_WIKI_ONLY` |
| `route_batch` | Which candidates should be tried, and in what order? | `TRY`, `SKIP` |
| `acquisition_batch` | Which URLs may be fetched? | `FETCH`, `BLOCK` |
| `wiki_selection` | Which inventory pages answer which questions? | `ACQUIRE`, `SKIP` |
| `excerpt_grounding` | Does each excerpt appear in its acquired source body? | `KEEP`, `REJECT` |
| `evidence_routing` | Where does each fragment go? | `SUPPORT`, `QUALIFY`, `CONTRADICT`, `LEAD`, `REJECT` |
| `audit_batch` | Which proposals may proceed to promotion? | `PROMOTE`, `HOLD` |
| `promotion_batch` | Which fields enter canon? | `CANON`, `REJECT` |
| `question_batch` | Which planned questions are resolved? | `RESOLVED`, `GAP` |
| `gap_batch` | Which gaps retry, and which become unknowns? | `RETRY`, `UNKNOWN` |

Batch models are the runtime API. Single-item helpers remain only where a
batch pass still needs a per-item policy. Wiki selection and provider routing
execute the destinations from one batch pass.

### What decision models cannot do

Decision models select and place. They do not:

- fetch URLs, resolve DNS, or drive a browser;
- call language models for planning, extraction, synthesis, or audit;
- parse HTML, PDFs, or images;
- resolve credentials or write SQLite/blob state;
- render HTMX or own worker leases.

Those remain ports and adapters. After they return a snapshot, the next
decision pass places every item at once.

### Package layout

```text
backend/app/kernel/
  decisions/          # pure policies
  research/           # in-memory research loop and ports
  __main__.py         # deterministic demonstration
backend/app/v2/
  workflow.py         # run lifecycle, scout, acquire
  research_pipeline.py  # extract, synthesize, audit, integrate, complete
  prompts.py / workflow_support.py
```

The in-memory kernel is runnable without providers or SQLite:

```sh
PYTHONPATH=backend backend/.venv/bin/python -m app.kernel
```

## What this pass implements

- A from-scratch kernel with typed decision models and a research loop.
- V2 run transitions, evidence eligibility, source policy, completion, gap-loop
  continuation, wiki selection, acquisition URL placement, audit aggregation,
  field promotion, and route-candidate selection now call those batch models.
- Fail-closed source, DNS, credential, grounding, and completion checks, plus
  inventory and passage-quality fixes for the 2026-09-07 live relevance gap.
- Focused unit tests for every decision model and the research kernel.
- This architecture record and a follow-up roadmap.
- Removal of tracked `.superpowers/` local state.

The deployed HTTP/HTMX application still serves the same surfaces. Kernel
decisions now fail closed on DNS, credentials, multicast, excerpt grounding,
empty source policy, and missing canon. V2 synthesis uses the same grounding
and evidence-routing contracts, gap loops keep durable canon and accumulated
fragments, and IPv6 literals stay bracketed through canonicalization.

## Live COMPLETE blockers

The 2026-09-07 live audit never reached COMPLETE. This pass addresses the
kernel and acquisition-quality defects that can be fixed offline:

- Wiki inventory no longer keeps only the alphabetical prefix of a sitemap.
- Passage selection prefers body text over titles and headings.
- Excerpt grounding, fail-closed DNS, and source-policy checks now sit in the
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
   adapter writes effects after each batch.
2. **Acquisition adapter.** `discover` resolves DNS and returns
   `SourceCandidate` snapshots. `acquire` fetches only `FETCH` destinations
   through the current URL policy, blob store, and browser/PDF fallbacks.
3. **Provider adapter.** Routing loads candidate/credential snapshots, asks
   `route_batch`, then calls provider adapters for `TRY` destinations.
4. **Model-role adapter.** Plan, extract, synthesize, and audit remain LLM
   ports. Grounding, evidence routing, promotion, and completion stay kernel
   decisions.
5. **HTMX adapter.** Views read query projections of runs, evidence, canon,
   gaps, and logs. They do not decide promotion or completion.
6. **Delete the split brain.** After those adapters serve the UI, retire
   `workflow.py` orchestration and keep `backend/app/v2/` only as adapter
   modules or remove it.

## Prioritized roadmap

1. **Finish remaining V2 gates as kernel decisions.** Retry/lease eligibility
   and cancellation at safe boundaries still need the same treatment. DNS
   resolution stays an IO port; the acquisition batch places URLs after that
   snapshot exists.
2. **Split the research workflow by step.** Each of inventory, plan, scout,
   acquire, extract, synthesize, audit, integrate, summarize, and complete
   becomes a small executor that loads inputs, asks a decision model, then
   writes effects.
3. **Install the adapters in the cutover plan above.** Persistence, providers,
   acquisition, and HTMX projections become adapters around the kernel.
   `workflow.py` and `views.py` stop being orchestration dumps.
4. **Make completion the product metric.** A run is successful only when the
   completion decision is `COMPLETE` with retrievable provenance. Live
   validation stays blocked until provider configuration, acquisition
   relevance, and passage coverage can satisfy that decision.
5. **Simplify operator surfaces.** Views should render kernel/query
   projections only. Settings, logs, and resets stay operational adapters.
6. **Then, and only then, tiering and theory.** Both consume accepted canon
   through their own decision models: deterministic classification, and theory
   that cannot satisfy canon evidence requirements.
7. **Documentation cutover.** Keep this file and the V2 codemaps until the
   runtime moves; then retire rebuild/reconstruction docs that describe
   superseded layouts.

## Non-goals for the overhaul

- Multi-user auth, distributed workers, or a JavaScript frontend.
- Letting a model mark research complete.
- Treating wiki snippets, MiniCPM rewrites, or search leads as evidence.
- Starting tiering or theory before research completion is reliable.
