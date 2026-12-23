# Omniverse architecture: three-way model split

This document is the source of truth for the from-scratch architectural overhaul.
The deployed application is still `backend/app/v2/`. The foundation in
`backend/app/kernel/` separates three responsibilities that earlier passes
collapsed into one name:

1. **Deterministic policy and invariants** — hard rules and validators.
2. **ML decision models** — discriminative rerankers, classifiers, and NLI /
   entailment scorers.
3. **Autoregressive LLMs** — generative planning, extraction, synthesis, and
   ambiguous adjudication.

"Decision model" in this overhaul means the second class: fast scored ML
models, not Python policy functions and not chat LLMs.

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
| Wrong model for the job | Token overlap chose wiki pages and passages; generative LLMs were asked to do scored selection | Live runs kept headers, infoboxes, and weak leads |
| Scattered state | Run kernel, workflow checkpoints, wiki queues, provider health, and UI persistence each encode control flow | Recovery and completion are difficult to reason about |
| Documentation drift | `docs/rebuild/`, `docs/RECONSTRUCTION_GUIDE/`, `docs/CODEMAPS_V2/`, and archive notes disagree about what is current | Agents and humans reconstruct the wrong system |
| Product miss | Offline tests pass; the 2026-09-07 live audit never reached COMPLETE with accepted canon | Passing steps is not the same as answering the research goal |

## Target architecture

```text
Operator / HTMX / API
        |
        v
Application commands and queries
        |
        v
Research kernel / V2 pipeline
        |
        +--> Deterministic policy and invariants
        +--> ML decision models (rerank / classify / NLI)
        +--> Autoregressive LLMs (plan / extract / synthesize / adjudicate)
        |
        v
Adapters: acquisition, local or hosted ML servers, providers, SQLite, logs
```

### Responsibility matrix

| Stage | Deterministic policy and invariants | ML decision models | Autoregressive LLMs |
|---|---|---|---|
| URL acquisition | SSRF, DNS, URL parsing, credentials, redirects in `v2/acquisition.py` | — | — |
| Wiki page selection | Token-overlap recall, source budget, queue writes | Rerank recalled pages against the question | — |
| Open-search leads | Persist leads and ranks | Rerank title/URL against the question | — |
| Passage selection | HTML/text split, locator provenance, heading expansion | Rerank passages; prefer body text over headers/infoboxes | MiniCPM readability only, never evidence |
| Planning | Persist the plan | — | Decompose the brief into questions and gap queries |
| Extraction | Exact excerpt substring, locator, revision, continuity equality | Scope/relevance classification; claim-vs-excerpt NLI | Structured claim extraction from messy prose |
| Synthesis | Evidence routing by recorded scope fields | Drop non-entailed or out-of-scope fragments before synthesis | Turn accepted evidence into structured canon proposals |
| Audit | Aggregate field verdicts; promotion source policy | Entailment/contradiction scores attached to each field | Adjudicate only ambiguous or conflicting NLI/policy scores |
| Promotion / completion / gaps | `decide_promotion`, `decide_source_policy`, `decide_completion`, `decide_gap_loop` | — | Cannot mark a run complete |
| Runtime plumbing | Leases, retries, legal transitions, SQLite, credentials | — | Provider calls only through routing adapters |

Rationale:

- Deterministic rules are inspectable, fail closed, and must not be sampled.
- Discriminative models score many candidates quickly and are the right tool
  for ranking and verification.
- Autoregressive models are reserved for generation and for cases where the
  discriminative scores are neutral or conflicting.

### Deterministic policy rules

These live in `backend/app/kernel/decisions/` and are **not** ML decision models:

| Rule | Question it answers | Typical outcomes |
|---|---|---|
| `evidence_eligibility` | Can this fragment support this field in this scope? | `ELIGIBLE`, `INELIGIBLE` |
| `source_policy` | Are the cited sources eligible and independent enough? | `ACCEPT`, `REJECT` |
| `promotion` | May this audited field enter canon? | `PROMOTE`, `REJECT` |
| `audit_aggregation` | What is the proposal-level verdict? | `ACCEPT`, `REVISE`, `NEEDS_EVIDENCE`, `CONTRADICTED`, `REJECT` |
| `completion` | Is the research goal actually met? | `COMPLETE`, `PARTIAL` |
| `gap_loop` | Continue, record unknowns, or stop? | `CONTINUE`, `RECORD_UNKNOWNS`, `STOP_*` |
| `source_strategy` | Wiki inventory, wiki discovery, or open search? | `USE_WIKI_INVENTORY`, `DISCOVER_WIKI`, `ALLOW_SEARCH`, `STOP_WIKI_ONLY` |
| `select_wiki_pages` | Which recalled pages fill each question budget? | page assignments |
| `evidence_routing` | Where does each fragment go by recorded scope fields? | `SUPPORT`, `QUALIFY`, `CONTRADICT`, `LEAD`, `REJECT` |

`resolve_question_ids` and `legal_transition` are plain helpers.

### ML decision-model ports

`backend/app/kernel/ml/` defines:

- `RerankerPort.rerank(query, candidates) -> scores`
- `ClassifierPort.classify(text, labels, context) -> label`
- `EntailmentPort.score(premise, hypothesis) -> entailment / contradiction / neutral`

V2 adapters in `backend/app/v2/decision_models.py`:

- **Local:** Ollama / llama.cpp / vLLM. Tries `/v1/rerank`, then `/v1/embeddings`,
  then Ollama `/api/embed`. Classification and NLI use `/v1/classify` and
  `/v1/entailment` when present, otherwise rerank label hypotheses.
- **Hosted:** Cohere/Jina-compatible `/v1/rerank`, `/v1/classify`, and
  `/v1/entailment`.
- **Stub:** offline lexical stand-in so `./test.sh` never needs a model server.

Configuration:

| Variable | Default | Meaning |
|---|---|---|
| `OMNIVERSE_V2_DECISION_MODEL_RUNTIME` | `stub` | `stub`, `local`, or `hosted` |
| `OMNIVERSE_V2_DECISION_MODEL_LOCAL_RUNTIME` | `ollama` | `ollama`, `llamacpp`, or `vllm` |
| `OMNIVERSE_V2_DECISION_MODEL_BASE_URL` | `http://127.0.0.1:11434` | local or hosted base URL |
| `OMNIVERSE_V2_DECISION_MODEL_API_KEY` | unset | hosted bearer token |
| `OMNIVERSE_V2_DECISION_MODEL_RERANK_MODEL` | `rerank` | reranker model name |
| `OMNIVERSE_V2_DECISION_MODEL_EMBED_MODEL` | `embed` | local embedding model |
| `OMNIVERSE_V2_DECISION_MODEL_CLASSIFY_MODEL` | `classify` | classifier model |
| `OMNIVERSE_V2_DECISION_MODEL_ENTAILMENT_MODEL` | `nli` | hosted NLI model |

If a live adapter fails, the runtime falls back to the stub so ranking degrades
to lexical scores instead of aborting the run.

### What each class cannot do

Deterministic policy does not fetch, embed, or generate.

ML decision models do not:

- fetch URLs, resolve DNS, or parse HTML;
- write canon or mark completion;
- replace exact-excerpt grounding;
- invent claims.

Autoregressive LLMs do not:

- enforce SSRF or source policy;
- serve as the primary ranker for pages, leads, or passages;
- override a clear NLI contradiction.

### Package layout

```text
backend/app/kernel/
  decisions/          # deterministic domain policy rules
  ml/                 # rerank / classify / entailment ports and stub
  research/           # in-memory research loop and ports
backend/app/v2/
  decision_models.py  # local, hosted, and fallback HTTP adapters
  workflow.py         # run lifecycle, scout, acquire, lead rerank
  research_pipeline.py
  acquisition.py      # URL policy plus passage rerank
  wiki.py             # inventory plus page rerank
  routing.py          # generative provider routing
```

The in-memory kernel is runnable without providers or SQLite:

```sh
PYTHONPATH=backend backend/.venv/bin/python -m app.kernel
```

## What this pass implements

- Deterministic policy rules remain in the kernel and are named as such.
- ML decision-model ports, a local adapter, a hosted adapter, and an offline stub.
- Wiki page rerank, lead rerank, and passage rerank in the V2 pipeline.
- Scope classification and claim-vs-excerpt NLI in extraction, synthesis, and audit.
- The research kernel uses the same stub ports for rerank, classification, and NLI.
- Architecture record, adapter-contract tests, and kernel/pipeline tests.

## Live COMPLETE blockers

The 2026-09-07 live audit never reached COMPLETE. Offline work now includes
passage and lead rerank, but live COMPLETE still needs:

- Current provider models and recovery from HTTP 503s.
- A configured local or hosted reranker if lexical stub scores are not enough.
- Question-relevant wiki pages and body-passage evidence.
- A completion decision of `COMPLETE` with retrievable provenance.

## Cutover off `backend/app/v2/`

1. **SQLite adapter.** Persist runs, evidence, and canon after each stage.
2. **Acquisition adapter.** Keep URL policy in the adapter; rerank passages after deterministic selection.
3. **ML decision adapter.** Keep local and hosted rerank/classify/NLI behind the kernel ports.
4. **Provider adapter.** Autoregressive calls stay on the existing router.
5. **HTMX adapter.** Views read projections only.
6. **Delete the split brain.** Retire `workflow.py` orchestration after the adapters serve the UI.

## Prioritized roadmap

1. Point the local/hosted adapters at the owner's chosen reranker and NLI checkpoints.
2. Wiki qualification as a classifier over candidate wiki profiles.
3. Source rank and class assignment from provenance features.
4. Retire V2 cleanly after the adapters serve the UI.
5. Make completion the product metric.
6. Simplify operator surfaces.
7. Add tiering and theory only after research completion is reliable.
8. Documentation cutover.

## Non-goals for the overhaul

- Multi-user auth, distributed workers, or a JavaScript frontend.
- Letting a generative model mark research complete.
- Treating wiki snippets, MiniCPM rewrites, or search leads as evidence.
- Putting SSRF, DNS, retries, leases, or IO into policy rules or ML scorers.
- Starting tiering or theory before research completion is reliable.
