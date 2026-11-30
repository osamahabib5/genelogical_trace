# AI Solutions Architect — Second-Round Interview Prep (Sr. AI Solutions Architect)

Second-round questions are deeper, scenario-driven, and whiteboard-heavy. These sample answers go one level below the first-round prep: trade-offs with numbers, failure stories, and customer scenarios — all grounded in the Genealogy RAG platform and the companion admin panel.

**Separate role prep:** FullStack Labs Forward Deployed Engineer (Python + AI) assessment questions and sample answers are in [AI_SOLUTIONS_ARCHITECT_INTERVIEW_PREP.md](AI_SOLUTIONS_ARCHITECT_INTERVIEW_PREP.md#fullstack-labs--forward-deployed-engineer-python--ai). The FullStack recruiter’s one-time challenge instructions are summarized there; keep that preparation separate from these company-specific second-round answers.

**Anchor facts you can cite anywhere:**
- Full RAG stack: FastAPI + React, Supabase PostgreSQL + pgvector (768-dim), DeepSeek LLM with Groq fallback, local Ollama `nomic-embed-text` embeddings.
- Per-query event log (`rag_summary.json`): per-step timings, token usage, cache hit/miss split, USD cost with DeepSeek peak/off-peak pricing, reasoning mode.
- Measured numbers: ~2.2s fixed overhead per Ollama embedding call; upload embedding dropped from ~294s to <60s via batching (`EMBED_BATCH_SIZE`); LLM generation 2–45s depending on reasoning effort (default `low`).
- Admin panel: JWT + RBAC (admin/moderator/viewer), database-trigger audit trail, Azure PostgreSQL logical replication to a backup server, Vercel serverless.
- Agent orchestration (implemented): LangGraph research agent in `agent_orchestration.py`, exposed at `POST /api/queries/research` — classify → retrieve → generate → verify → approve, with token budget, citation verifier, human-in-the-loop resume, and automatic fallback to direct RAG.
- Ingestion reliability (implemented): byte-level and normalized extracted-text SHA-256 fingerprints, database-enforced fingerprint uniqueness, upload idempotency keys, and a transactional outbox feeding the Procrastinate worker. `/search`, `/ask`, and `/research` also accept idempotency keys; approval decisions are serialized by thread and round.
- Security guardrails (implemented): retrieved context wrapped in escaped `<retrieved_document>` delimiters; static system prompts with a data-plane assertion; `answer_verifier.py` honesty audit on every `/ask` (`VERIFY_ANSWERS=true`); magic-byte upload validation.
- RAG eval harness (implemented): `rag_evaluation.py` runs the 23-question SOFAFEA eval set through the real pipeline and logs context precision/recall, entity recall, faithfulness, answer relevancy, and rubric scores to `rag_evaluation_results.json`. Two judge layers: hand-rolled LLM judges (default) and the `ragas` library (`--evaluator ragas`) with DeepSeek as judge and local Ollama embeddings.
- Chunking A/B (measured): in the latest matched 7-question run, fixed-window chunks outperformed heading-aware semantic chunks on context precision (0.811 vs 0.594), context recall (0.829 vs 0.686), entity recall (0.839 vs 0.751), and answer rubric (1.71 vs 1.57). Semantic chunking slightly improved answer similarity/relevancy, but retrieval coverage fell; fixed 1000/100 remains the recommended default pending a larger repeated evaluation.
- Hybrid retrieval (implemented + measured): `RetrievalService` fuses vector cosine with Postgres full-text search (`tsvector` + GIN, `websearch_to_tsquery` + `ts_rank`) via Reciprocal Rank Fusion (`RRF_K=60`) behind `HYBRID_SEARCH`. Measured on the 23-question set: fixed the exact-name questions (Q13 rubric 0→2, Q10 1→2) and lifted faithfulness 0.856→0.923, but regressed multi-hop/numeric questions (Q11, Q19, Q22) and average rubric 1.609→1.478 — so the default rolled back to vector-only, and the next moves are weighted RRF and query-type gating.

---

## Core Concepts (30-second definitions)

- **RAG (Retrieval-Augmented Generation)** — a pattern where a retriever first fetches relevant passages from a knowledge base and the generator then answers strictly from those passages, so answers stay grounded and citable instead of relying on the model's parametric memory. *In this project: pgvector cosine search over document chunks + ancestry records feeding DeepSeek, with footnote citations and an answer verifier.*
- **LangChain** — a framework of building blocks for LLM applications: model wrappers, prompt templates, retrievers, and tools, with the classic `AgentExecutor` loop (thought → action → observation). *In this project: the document-intake agent in `agent_service.py` (quality assessment, cleaning, and storage tools).*
- **LangGraph** — a graph-based orchestration library built on LangChain that models agent workflows as explicit nodes and edges (state machines), adding checkpointing, branching, retries, and human-in-the-loop interrupts. *In this project: `agent_orchestration.py` — classify → retrieve → generate → verify → approve, resumable by `thread_id`.*
- **Agentic AI** — AI systems that use models, tools, and workflow state to complete a goal, with guardrails and human oversight. *In this project: the LangGraph research agent has a token budget, verification pass, and a configurable human review pause enabled by default. The React chatbot and lineage summary let researchers approve a draft or request a feedback-guided revision.*

---

## 1. "Walk me through one query, end to end, and defend the latency and cost at every step."

> In the LangGraph research flow, classification chooses both reasoning effort and retrieval route. A simple named-entity fact query such as "What is F. Adam's mother's name?" extracts `F. Adam` and searches matching document text and person records, with vector fallback. Comparison, relationship, and multi-step queries use similarity retrieval to gather evidence across chunks. When `HYBRID_SEARCH=true`, that route uses vector + full-text results fused with RRF; otherwise it uses vector search. The decision and selected service calls are recorded in the workflow trace. The standard `/ask` path embeds the query, retrieves evidence, generates and verifies an answer, and records per-step latency and cost.

**Escalation diagnostics:** `rag_summary.json` records each low/high generation attempt with mode, latency, completion cap, usage, a 1,200-character-capped draft preview, and its verifier status, response preview, reason, and escalation cause. Verifier output explicitly distinguishes unsupported citation IDs from unsupported factual claims; malformed or legacy ambiguous output stays unverified without an invented cause. Up to 30 source references (chunk/document/record IDs and page/chunk numbers) are logged, never the retrieved passage or footnote text. `agent_evaluation.py` carries attempt-level details into each question record and summarizes verifier outcomes/categories and escalation reasons. This makes it possible to investigate whether a low-effort escalation was triggered by a citation reference, unsupported answer content, or malformed verifier output while keeping passage text out of the log. Draft previews can still contain document-derived content, so logs require appropriate access and retention controls.
> The trade-offs I defend: (1) local embeddings — privacy and zero cost, at the price of CPU latency; acceptable because retrieval is the cheap part. (2) reasoning classification — it converts latency/cost from a fixed tax into a per-question decision, so "who is Joshua Perkins" doesn't pay for a 40-second thinking session. (3) honesty over coverage — off-topic queries skip retrieval entirely rather than waste tokens on irrelevant context. (4) verification over trust — the verifier doubles LLM calls per query, but hallucinated answers in a genealogy archive cost far more than ~$0.003, and the `VERIFY_ANSWERS` flag makes it a reversible, budgeted decision.

## 2. "Walk me through one document, end to end — upload to vector store — and defend each step."

> A file lands at `POST /api/documents/upload` and is validated first: extension whitelist plus magic-byte checks (PDF `%PDF-`, DOCX `PK`, UTF-8 for TXT/JSON), empty-file rejection, and a size cap. Before accepting it, the API computes a SHA-256 of the bytes and preflight-extracts searchable text for a second SHA-256 fingerprint. It commits the document row, both fingerprints, the idempotency response, and an outbox row together. A Procrastinate worker dispatches from that outbox and performs full extraction, chunking, and embedding — fixed 1,000-character windows with 100-character overlap by default, or heading-aware semantic chunking behind `SEMANTIC_CHUNKING`. It uses local Ollama `nomic-embed-text` for 768-dimensional vectors in pgvector; entity extraction writes person records and DOCX footnotes are linked to chunks.
> The trade-offs I defend: (1) fingerprint preflight adds CPU and extraction latency to the upload request, but rejects duplicates before they enter the embedding queue. (2) The normalized-text fingerprint applies Unicode NFC, collapses whitespace runs, and trims extracted text while preserving case and punctuation; filename and document metadata are excluded. This is exact normalized-text matching, not fuzzy or semantic matching. (3) Local embeddings keep documents inside the trust boundary and cost zero, at the price of CPU-bound worker time. (4) Batching cut the measured embedding phase from ~294s to under 60s. The queue keeps long processing out of the API request; a larger deployment would still need explicit queue backpressure and shared object storage.

## 3. "Your retrieval is pure vector search. Where does it fail, and how would you fix it?"

> Three failure classes, and I can show each in my logs: (1) **Exact-name misses** — "J. Perkins" vs "Joshua Perkins"; embeddings are fuzzy, so exact spellings and abbreviations suffer. (2) **Cross-chunk answers** — a fact split across two 1,000-char chunks retrieves one but not the other. (3) **Ambiguous pronouns** — "his mother" retrieves nothing relevant.
> Fixes in order of cost: hybrid retrieval — **implemented and measured, not just proposed** — BM25-style full-text plus vector cosine fused with reciprocal rank fusion (`tsvector` + GIN in the same pgvector Postgres, `websearch_to_tsquery` + `ts_rank`, `RRF_K=60`, behind `HYBRID_SEARCH`); then a cross-encoder re-ranker over top-50 candidates; query rewriting by the LLM before embedding; and entity linking so a detected name forces a metadata-filtered search. The hybrid shipped behind a config flag with a vector-only fallback, and I A/B-tested it on the full 23-question set: it fixed the exact-name questions (Q13 rubric 0→2, Q10 1→2) and lifted faithfulness 0.856→0.923, but regressed relationship/numeric questions (Q22 2→0, Q11 1→0) and average rubric 1.609→1.478 — so the default stays vector-only while I tune weighted RRF and query-type gating. The decision rule is unchanged: keep the change that wins on recall@k without hurting p95 latency, which is exactly what my chunking A/B taught me (semantic chunking raised precision 0.68→0.79 but cut recall 0.48→0.32 and rubric 1.29→1.14, so overlap wasn't the problem and I kept the fixed window).

---

## A/B Debrief: Semantic vs. Fixed-Window Chunking

**What I tested (the semantic strategy)** — implemented in `document_processor.py` behind `SEMANTIC_CHUNKING`:
- Split on heading boundaries: Word `Heading 1/2/3` styles for DOCX, plus a title-case / ALL-CAPS heuristic for PDF/TXT/JSON.
- Consecutive headings nest into breadcrumbs (`Fused Legacies > Life After the War`; `Maine's Tobias Hill > Generation 1`).
- Long sections are split with overlap applied **only inside the section** — never across a heading boundary.
- Every chunk is stored with a `Section: ...` breadcrumb prefix, so retrieved chunks are self-contained.
- On the 2023 journal this produced **233 chunks from 42 detected headings**, vs. **175 chunks** from the baseline.

**The baseline** — fixed 1,000-char sliding window with 100-char overlap (the shipped default).

**Latest comparison (October 26, 2026)** — the same seven questions (Q8–Q11, Q15–Q17), DeepSeek judge, Ollama embeddings, and 2023 journal document scope were evaluated after each chunking strategy was ingested. The fixed-window run is `20261026-111726` (the result is marked `untagged`; its fixed-batch setup is based on the run context), and the semantic run is `20261026-113513` (`semantic`). Both runs completed all seven questions. Results are in `app/backend/rag_evaluation_results.json`.

| Metric | Fixed window (1,000/100) | Semantic | Difference / observation |
|---|---:|---:|---|
| Context precision | **0.8113** | 0.5944 | Fixed +0.2169 |
| Retrieval precision@k | **0.5000** | 0.4541 | Fixed +0.0459 |
| Context recall | **0.8286** | 0.6857 | Fixed +0.1429 |
| Context entity recall | **0.8393** | 0.7514 | Fixed +0.0879 |
| Faithfulness | 0.9881 | **0.9870** | Essentially tied |
| Answer relevancy | 0.8983 | **0.9017** | Essentially tied; semantic +0.0034 |
| Answer semantic similarity | 0.8353 | **0.8420** | Semantic +0.0067 |
| Rubric average (0–2) | **1.7143** | 1.5714 | Fixed +0.1429 |
| Rubric distribution (0 / 1 / 2) | **1 / 0 / 6** | 1 / 1 / 5 | Fixed produced one more 2/2 answer |
| Elapsed time | 206.46 s | 206.83 s | No meaningful difference in this run |
| Total evaluation cost | **$0.0480** | $0.0564 | Semantic +17.4%; token usage varies between runs |

**Question-level observations:** Q11 scored 0/2 in both runs and had zero context precision and recall, so it is a retrieval failure shared by both strategies. Semantic chunking also reduced Q15 from 2/2 to 1/2; its context recall fell from 1.0 to 0, and entity recall from 1.0 to 0.3846. Q8–Q10 retained 2/2 rubric scores, although semantic context precision fell on each. Q16 and Q17 scored 2/2 with both strategies. Semantic chunking did not solve the shared multi-hop retrieval gap and was less reliable on the list/ship question.

**Trade-off and recommendation:** fixed windows retrieved more expected evidence and yielded the stronger average answer rubric. Semantic chunking had marginally higher answer relevancy and answer/gold similarity, but those small gains did not offset its lower precision, recall, entity coverage, and rubric score. Faithfulness was effectively unchanged, and elapsed times were nearly identical; semantic's total evaluation cost was higher in this run, though cost also depends on model token usage and should be treated as an observation, not a guaranteed chunking cost. Keep fixed 1,000-character chunks with 100-character overlap as the production default. Keep semantic chunking as an opt-in experiment; if revisiting it, test table/list-aware segmentation and controlled overlap across section boundaries, then rerun a larger repeated set before changing the default.

**Caveat:** this is a seven-question comparison, not a full 23-question evaluation. The fixed-window record lacks an explicit tag, and both runs are single runs; the result supports a provisional default, not a statistically conclusive claim. The earlier September 17 A/B results are historical measurements from a separate run and should not be mixed with these October 26 averages.
---

## Hybrid Retrieval: Change Log, Measured A/B, Trade-offs & Decision

**Why I made the change** — pure vector cosine fails in three logged ways: exact-name misses ("J. Perkins" vs "Joshua Perkins"), cross-chunk answers, and ambiguous pronouns. The first two are lexical, not semantic, problems — no embedding will equate an abbreviation with a full name. A keyword leg fixes them, and because pgvector already lives inside Postgres, full-text search costs zero new infrastructure.

**What changed (all implemented):**
- Schema: `document_chunks` and `ancestry_data` gained a generated `tsvector` column (`search_vector`, `to_tsvector('english', ...)`) plus a GIN index — in `database/supabase_setup.sql` (with an idempotent `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` block for existing databases) and in the SQLAlchemy models so fresh `create_all` installs get it too.
- Retrieval: `RetrievalService.search_hybrid_chunks()` / `search_hybrid_ancestry()` run the vector cosine query and a `websearch_to_tsquery` full-text query, then fuse the two ranked lists with Reciprocal Rank Fusion — score = Σ 1 / (k + rank), `RRF_K=60`.
- Wiring: `/search`, `/ask`, and the LangGraph `retrieve` node call the hybrid methods when `HYBRID_SEARCH=true`.
- Safety: if the full-text leg errors (migration not yet applied), the service logs and falls back to vector-only — the flag can never break retrieval.

**Trade-offs I defend:** plus — no new system to run (FTS is native Postgres), ~1–5 ms added latency, zero token cost, ingestion unchanged because the column is generated. Minus — `ts_rank` is term-frequency based, not literal BM25 (true BM25 would need OpenSearch/ParadeDB); both legs share one database, so hybrid can't mask a broken vector index; and RRF gives a rank-based score, not a calibrated probability, so the fused score is ordering-only.

**Measured A/B (harness, 23 questions, full 3-document archive — 2023 + 2022 journals + ARHO scrap):**
- Protocol: `rag_evaluation.py --evaluator custom` run twice over the identical eval set and documents, tagged `vector-baseline` (HYBRID_SEARCH=false) vs `hybrid`. The harness itself was made hybrid-aware first — it now routes retrieval through `search_hybrid_chunks` / `search_hybrid_ancestry` exactly like `/ask`, so the measured path is the production path.

| Metric | Vector-only | Hybrid | Verdict |
|---|---|---|---|
| context_precision | **0.656** | 0.639 | vector wins (−2.6%) |
| retrieval_precision@k | **0.401** | 0.363 | vector wins |
| context_recall | **0.511** | 0.497 | ≈ tie (−2.7%) |
| context_entity_recall | 0.675 | **0.709** | hybrid wins (+5.1%) |
| faithfulness | 0.856 | **0.923** | hybrid wins (+7.8%) |
| answer relevancy | 0.890 | **0.905** | ≈ tie |
| answer semantic similarity | **0.835** | 0.828 | ≈ tie |
| rubric score (avg 0–2) | **1.609** | 1.478 | vector wins (−8.1%) |
| rubric distribution (0/1/2) | 3/3/17 | 5/2/16 | vector wins (more 0s) |
| avg retrieval step | 267 ms | 333 ms | +66 ms (one extra SQL query) |
| total answer cost (23 q) | $0.0631 | $0.0634 | flat |

**Where it improved:** Q13 "Did Caesar Russell marry Juda Cakenahew?" went rubric 0→2 (precision 0→0.50, recall 0→0.67) — the textbook exact-name miss the keyword leg was built for. Q10 (evidence Caesar Russell died in Africa) went 1→2 (precision →0.93, recall 0→0.60). Aggregate faithfulness rose 0.856→0.923 and entity recall 0.675→0.709 — FTS surfaces proper nouns the embedding misses.

**Where it failed:** four regressions — Q3 ship-to-Calcutta 2→1 (recall 1.0→0.67), Q11 Robert Carter III's religious journey 1→0 (precision 1.0→0.0), Q19 count of enslaved people freed 2→0 (precision 0.25→0.0), Q22 Harriet Brooker↔Caesar Russell relationship 2→0 (recall 1.0→0.33). The pattern: multi-hop, numeric, and relationship questions — the FTS leg matches the *names* in the question and RRF promotes those keyword-only chunks over the semantically-right ones. RRF is rank-based, so a name-matching chunk can outrank the vector's contextual answer.

**Verdict: do not ship as the default.** Same decision rule as the chunking A/B (keep the change if recall and rubric rise without hurting precision) — they fell: rubric 1.609→1.478, precision 0.656→0.639, and zero-rubric answers rose 3→5. The exact-name hypothesis was confirmed, but only on name-centric questions, and the fusion paid for it everywhere else.

**Final decision & next steps:**
- Roll the default back to vector-only (`hybrid_search=False` in `config.py`); keep the hybrid path implemented and one env var away for name-heavy corpora.
- Next experiments, in order: (1) **weighted RRF** — damp the FTS leg (e.g. 0.5×) or require a vector-similarity floor so keyword-only chunks can't hijack ranking; (2) **query-type gating** — apply the FTS leg only when the classifier detects a name/entity query, skip it for multi-hop/numeric/relationship questions; (3) **cross-encoder reranker** over the fused candidates — the next retrieval-side experiment; (4) iterate with `--questions` subsets instead of full 23-question runs.

## Final Context-Size Sweep: How Many Chunks Should Reach the LLM?

**Question:** the hybrid retriever had used the same `top_k` both to limit the vector/full-text candidate lists and to decide how many document chunks entered the prompt. That confounded retrieval depth with prompt context size. I separated these controls so the experiment varies only final context size.

**Implementation and protocol:** the vector and full-text legs each keep a fixed candidate depth of 20, and RRF ranks their union. The system then passes the selected final `k` chunks to the generator. Keyword/vector fallback paths use the same fixed candidate depth and trim to the requested final count. The ancestry-record limit remains 5. I ran the first 10 gold questions once each at final `k` = 4, 6, 8, 10, and 12, using hybrid retrieval and the same model configuration. The evaluator records both `final_chunk_count` and `retrieval_candidate_k` per question and summary. Some questions returned fewer than `k` chunks because fewer candidates were available.

| Final chunks | Judge-scored answers | Mean answer score (0–2) | Goal completion | Mean workflow latency | Mean agent cost / question | Mean judge cost / question |
|---:|---:|---:|---:|---:|---:|---:|
| 4  | 10/10 | 1.50 | 50.0% | 15.82 s | $0.0048 | $0.0029 |
| 6  | 9/10  | 1.33 | 55.6% | 19.24 s | $0.0038 | $0.0031 |
| 8  | 10/10 | 1.60 | **70.0%** | 18.36 s | $0.0038 | $0.0028 |
| 10 | 8/10  | 1.63 | 62.5% | 18.28 s | $0.0044 | $0.0029 |
| 12 | 9/10  | **1.67** | 66.7% | 18.60 s | $0.0044 | $0.0025 |

All 50 agent workflows completed and followed the expected graph path. The judge returned invalid JSON for one answer at `k=6`, two at `k=10`, and one at `k=12`; those answers are excluded from answer-score and goal-completion means. Workflow latency excludes the separate evaluation-judge call. Per-question traces and summary records are in `app/backend/agent_evaluation_results.jsonl` (variants `final-k4` through `final-k12`).

**Observations and trade-offs:** `k=4` was fastest, but had the lowest answer score and goal completion. `k=12` had the highest mean answer score, but did not lead on goal completion and had one unscored judge result. `k=8` had the highest goal-completion rate among the settings and all 10 answers were scored. The measured cost estimates were not monotonic with `k`, so this sample does not show that a larger context necessarily costs more overall; answer length, caching, and provider usage varied. Quality also did not increase monotonically as more chunks were added.

**Recommendation:** use `k=8` as the provisional setting for the next comparison because it balanced answer score, goal completion, and a complete judge denominator. Do not call it the optimum yet: this was one pass over only 10 questions, the model is stochastic, and malformed judge output affected several settings. Repeat `k=8` and `k=12` three times per question, then validate the choice on all 23 questions. Keep candidate depth at 20 and ancestry retrieval at 5 throughout so only final document context size changes. The sweep command is documented in `README.md`.

---

## 4. "How would you prove this system is actually good — with numbers?"

> Four layers, and the first two already have a working harness — `rag_evaluation.py` runs a 23-question golden eval set (SOFAFEA journal questions with gold answers and expected sources) through the real `/ask` pipeline and logs per-question metrics to `rag_evaluation_results.json`. **Retrieval:** context precision (are relevant chunks ranked high), retrieval precision@k, context recall (did retrieval surface everything the gold answer needs), and context entity recall (key entities present in the retrieved context). **Generation:** faithfulness (is every claim in the answer supported by the context), answer relevancy, answer↔gold semantic similarity, and a 0/1/2 rubric score against the gold answer — LLM-as-judge plus deterministic checks. Every LLM-judged metric has two independent implementations — my hand-rolled judge prompts and the `ragas` library running the same metrics through DeepSeek + local Ollama (`--evaluator ragas`); on a 3-question sample they agree on direction while differing in strictness (ragas faithfulness 0.84, relevancy 0.93, precision 0.67, recall 0.56), which is exactly the cross-validation I want before trusting any judge. **Operations:** per-step latency percentiles, token usage, and USD cost per query from my event log — including peak vs off-peak and cache hit/miss splits. **Business:** answer rate and cost per research session. The key design decision: I instrumented *before* optimizing, which is how I found the 2.2s embedding overhead and the thinking-mode cost problem — so I could prove each fix with before/after numbers, not vibes. What's left is the CI gate that runs the harness weekly and blocks merges on regressions.

## Agent Evaluation Walkthrough: Method, Results, and Lessons

### How I evaluated it

I built `agent_evaluation.py` to run the LangGraph research workflow against the gold questions in `sofafea_rag_eval.md`. It invokes the same `run_research` workflow used by the API, captures each question's answer, node sequence, approval trace, sanitized service-call arguments/results, latency, token usage, and estimated cost, and appends one JSON object per line to `app/backend/agent_evaluation_results.jsonl`. The trace records counts, dimensions, and parameter values rather than copying retrieved source text into the evaluation log.

The evaluation now also records elapsed time per workflow node (`classify`, `retrieve`, `generate`, `verify`, and `approve`) and reports the mean for each node across runs that reached it. This makes latency diagnosis actionable: for example, a slow question can be attributed to model generation versus local embedding/retrieval or verifier work. Citation-verifier outputs are normalized from bracketed or plain numeric IDs; only exact `OK` counts as supported, while unsupported, malformed, and verifier-error outcomes are separately recorded. DeepSeek reasoning tokens consume the same per-call completion allowance, so the per-node generation timing and selected token/reasoning policy are useful together when analyzing latency and cost.

The evaluator checks several distinct things instead of treating a correct-looking answer as proof that the whole agent worked:

| Evaluation area | What the harness measures | What a good score means—and what it does not mean |
|---|---|---|
| Task completion | Workflow status, nonempty answer, and absence of flagged service failures | The run returned a usable answer. It does not guarantee the answer matches the user's goal. |
| Goal completion and answer score | LLM judge compares answer to the gold answer; goal completion is binary and answer quality is 0–2 | Whether the objective was fulfilled and how complete/accurate the answer was. The judge is another model, so its scores need calibration. |
| Trajectory and path validity | Exact expected node sequence and legal transitions across classify → retrieve → generate → verify → approve | The graph followed its intended route. Since this is a fixed graph, 100% is a structural check, not proof of autonomous planning skill. |
| Step efficiency | Shortest expected path length divided by actual path length, capped at 1 | Extra steps or loops reduce the score. A five-node fixed workflow naturally scores 1.0 when it takes the standard path. |
| Tool selection | F1 between the observed service names and the expected set, selected according to vector vs. hybrid configuration | Whether the workflow called the expected services. Because the expected set mirrors this fixed implementation, this is not a broad test of an agent choosing among many tools. |
| Tool-call accuracy | Fraction of calls that succeeded and passed simple argument/result checks (for example, top-k, embedding dimensions, and context counts) | Whether expected calls were made successfully with plausible parameters. It is not a semantic assessment of whether the returned records were relevant. |
| Tool-use rate and redundancy | Fraction of graph nodes with action calls; repeated identical embedding/retrieval calls | Descriptive measures. More tool calls are not inherently better; repeated work may indicate waste, while some tasks need no tool. |
| Answer/evidence coherence and unsupported claims | LLM judge scores coherence 0–2 and marks answer claims as supported or unsupported by retrieved evidence | A measure of answer grounding, not a score of private chain-of-thought. Judge errors or bias can affect it. |
| Reliability and operations | Latency, token counts, estimated agent/judge cost, and provider-call failures | Shows the operational price and failure modes of quality. Cost depends on the configured provider and pricing assumptions. |
| Repeatability | Pairwise token-set Jaccard similarity across repeated answers to the same question | A cheap lexical consistency proxy. It can penalize valid paraphrases or reward similar wording with different meaning, so it is not semantic consistency. |

The harness deliberately does not score private chain-of-thought. The graph also has no generated initial plan, specialist agents, or inter-agent handoffs, so plan validity, handoff accuracy, inter-agent consistency, and coordination overhead are marked not applicable or not measured. Human-review metrics are unavailable when `REQUIRE_HUMAN_APPROVAL` is off; an automatic approval is not counted as human acceptance.

### What the results file contains

The inspected file contains **50 JSONL records: 43 question attempts and 7 run summaries**, from October 12, 2026 UTC. Four early runs account for 38 attempts: two three-question runs, one three-question set repeated three times, and one full 23-question run. In all 38, Ollama embedding and PostgreSQL retrieval calls succeeded, but both answer generation and citation-verifier calls failed with a generic `Connection error.` The full-set failure run therefore has 0% task completion, even though the LangGraph terminal status is recorded as `complete`—the graph reached its final node after the LLM wrapper returned an error string. This distinction matters: **workflow termination is not successful task completion**. Those failed runs are useful reliability evidence, but they are not valid answer-quality benchmarks; answer/judge scores and costs are unavailable.

The file also contains a successful three-question sample (Q1–Q3), a separate repeat of Q1, and one Q11 run whose judge output could not be parsed. The cleanest compact quality snapshot is the three-question Q1–Q3 sample:

| Metric | Observed result | Interpretation |
|---|---:|---|
| Task completion | 3/3 (100%) | The system returned answers and completed the workflow on this small sample. |
| Goal completion | 2/3 (66.7%) | Q2 and Q3 met their gold objectives; Q1 did not. |
| Mean answer score | 1.33/2 | Q1 scored 0; Q2 and Q3 scored 2. This exposes a real retrieval/coverage gap despite successful execution. |
| Mean answer/evidence coherence | 1.67/2 | The judge found Q2/Q3 coherent and Q1 less so. |
| Judge-marked unsupported claims | 0 across these answers | The answers were grounded as written; Q1 still failed because it omitted the requested fact. Grounding alone is not completeness. |
| Exact trajectory / valid path / step efficiency | 1.00 each | All three used the expected five-node sequence. This is structural evidence, not planning evidence. |
| Tool selection F1 / tool-call accuracy | 1.00 / 1.00 | Expected calls succeeded and passed the harness's parameter checks in this sample. |
| Tool-use rate / redundant retrieval calls | 0.60 / 0 | Three of five workflow nodes made service calls; no duplicate embedding/retrieval call was observed. |
| Mean agent-workflow latency | 20.00 seconds | Range was 12.57–25.20 seconds; judge latency is excluded from this workflow duration. |
| Mean agent cost / judge cost | about $0.0054 / $0.0029 per attempt | About $0.0083 combined per question in this sample. The verifier is included in agent usage; the evaluation judge is reported separately. |

Retrieval returned 3 chunks plus 1 ancestry record for Q1, and 6 chunks plus 1 ancestry record for Q2 and Q3. Q2 correctly described Caesar Russell's servant role and duties; Q3 identified the *Friendship of Salem* and preserved the source discrepancy about its departure date. Q1 asked for the SOFAFEA cutoff date and historical event. The agent abstained because the retrieved excerpts did not contain that answer, so the judge correctly scored objective completion as 0. This is a useful distinction between **honest grounding** and **retrieval coverage**: the next fix is to ensure that the relevant membership/cutoff source is in the indexed corpus or improve retrieval, not to encourage an unsupported guess.

The additional Q1 repeat also scored 0, so this was not a one-off completion. Q11 returned an answer, but its judge response was invalid JSON after exactly 4,096 completion tokens; the judge score is therefore missing, not zero. That result highlights a judge reliability/cost issue: constrain judge output, use a smaller evidence payload or stricter JSON mode if supported, and treat unparsable output as an evaluation failure requiring retry or human review. Its judge call cost about $0.0094, much higher than the $0.0023–$0.0035 range in the Q1–Q3 sample.

### Trade-offs and honest limitations

- **Small and domain-specific gold set:** 23 SOFAFEA questions provide a repeatable baseline, but do not represent all genealogical queries, document types, users, or production traffic. I would add cases for exact names, multi-hop relationships, numeric/date facts, abstention, ambiguous questions, and prompt injection, then keep a held-out set to reduce tuning to the benchmark.
- **LLM judge versus human review:** The judge scales and produces structured claim-level feedback, but costs tokens, can be nondeterministic, and can itself fail—as Q11 demonstrates. I would calibrate it against a human-labeled sample, report judge agreement, and avoid treating a single judge score as ground truth.
- **Fixed workflow makes path metrics easy to pass:** A correct sequence verifies graph wiring and detects loops or invalid transitions, but it does not demonstrate that the model planned well. The graph currently has no free-form plan, so plan validity is honestly N/A.
- **Tool metrics are implementation-relative:** Expected tool names and arguments are encoded from this graph's design. A 1.0 score means it followed that contract, not that the chosen retrieval strategy was globally optimal. Retrieval quality must be evaluated separately against gold sources and answer outcomes.
- **Averages hide tail latency:** Three successful questions are far too few for an SLA or p95 claim. The roughly 20-second mean is a small-sample observation, not a production latency guarantee. I would run repeated warm and cold trials and report p50/p95/p99 by question type.
- **Failure runs are operational tests, not quality results:** The 38 connection-failure attempts show that embedding and retrieval could work while the generation provider was unavailable. They must be excluded from answer-quality averages but included in availability and task-completion reporting. The saved JSONL has only the generic error text; a later logging change captures exception causes and stops before starting another eval case. The in-flight graph can still reach its verifier node after generation fails, so that failure path should be made to short-circuit inside the graph as a follow-up.
- **Cost is an estimate:** Provider usage and pricing determine the reported dollar estimates; cache pricing, model price changes, retries, and infrastructure costs may not be fully represented. Show both tokens and cost assumptions when comparing runs.
- **Consistency proxy is lexical:** Token-set Jaccard does not establish semantic agreement. For a stronger measure, repeated answers should be scored against the same gold rubric or by a calibrated judge, with repeated questions run under controlled configuration.

### Interview-ready explanation

> “I evaluated the LangGraph workflow against a 23-question SOFAFEA gold set, recording the graph path, service calls and their parameters, retrieved-result counts, answer, judge scores, tokens, latency, and estimated cost as JSONL. I separated structural metrics from outcome metrics: following the five-node path scored 100%, but that alone says nothing about answer correctness. In the successful Q1–Q3 sample, task completion was 3/3, goal completion was 2/3, and mean answer score was 1.33 out of 2; the miss was an abstention because the cutoff-date evidence was not retrieved. I also ran into 38 provider-connection failures in earlier runs, which I report as reliability failures rather than answer-quality scores, and one judge output hit the 4,096-token limit and could not be parsed. The takeaway was to improve corpus/retrieval coverage for Q1, make judge failures explicit, and expand the gold set before making production claims.”

**Next steps:** rerun the full 23-question set after confirming provider connectivity and using the fail-fast evaluator; fix judge-output truncation; add targeted gold questions for retrieval gaps; calibrate judge scores against human ratings; and add repeat runs plus latency percentiles. Do not present the 3-question snapshot as full-set accuracy or a production SLA.

---

## 5. "Design the multi-agent research workflow you'd build on this platform."

> I built it in `agent_orchestration.py` as a LangGraph state machine exposed at `POST /api/queries/research`: `classify → retrieve → generate → verify → approve`. A rule-based intent gate runs first at the API boundary: standalone greetings and clearly unrelated requests get one short LLM reply with reasoning disabled, skipping embeddings, retrieval, verification, and human review. Research questions enter the graph, where classification selects reasoning effort and retrieval route: keyword lookup for simple entity facts, with vector fallback, and similarity retrieval for comparisons, relationships, and multi-hop questions. Similarity uses vector search or hybrid vector + full-text RRF when enabled. Retrieval gathers the configured number of document chunks plus ancestry records; the LLM drafts an answer, and a second LLM pass receives the question, draft, and retrieved context to check citation support. With `REQUIRE_HUMAN_APPROVAL=true`, the graph pauses at `interrupt()` and the React chatbot and lineage AI summary show the draft, sources, verifier note, and **Approve** / **Request revision** buttons. Approve resumes the run. Request revision requires a reviewer note, adds it to the next generation request, re-verifies the new draft, and pauses for another decision. The UI calls `POST /api/queries/research/{thread_id}/approve?decision=approve|revise`; revision requests include JSON feedback. The graph has a cumulative token budget and the API falls back to direct RAG if the graph raises an exception; that fallback does not pause for review. The checkpointer is currently `MemorySaver`, so pending graph state is lost on backend restart, and the UI review card is lost on browser refresh. Node timings and tool calls are logged to `rag_summary.json`.

## 6. Whiteboard: "A state archive wants this for 1M+ records, multiple research groups, strict privacy. Design it."

> **Tenancy:** row-level `tenant_id` on documents, chunks, and person records with PostgreSQL RLS as the enforcement boundary; pgvector queries filtered by tenant metadata, not separate vector stores per tenant at this scale. **Scale:** Postgres is fine for metadata and a few million vectors; beyond ~5M vectors I'd benchmark a dedicated vector store (Qdrant/Milvus) and split — Postgres for truth, vector store for recall. **Ingestion:** async task queue with backpressure; batched embeddings (my `EMBED_BATCH_SIZE` work applies directly). **Privacy:** local embeddings by default so records never leave the tenant's trust boundary; on-prem GPU inference for tenants that prohibit cloud LLMs; encryption at rest, TLS, audit trail on every read and write. **Cost governance:** per-tenant token/cost budgets with alerts, because "unlimited AI" is the scariest phrase in a government budget. **Availability:** stateless API replicas, multi-AZ Postgres with PITR, RPO/RTO agreed per tenant tier.

## 7. Whiteboard: "Same customer, but air-gapped on-prem. No cloud at all."

> First decision: measure before buying. Benchmark required tokens/sec at p95 for the expected question volume, then size GPUs. For a modest archive: 1–2 GPUs with MIG slices for deterministic multi-tenant isolation (vGPU for bursty dev use, passthrough only for fine-tuning). Fabric: fat-tree topology; RoCE unless the budget can justify InfiniBand (I'd ask whether they're *training* models — IB pays off at training scale, RoCE is usually the right default). Storage: fast NVMe-backed shared filesystem for models and vector indices, object storage for document originals. Serving: vLLM or Triton for LLM inference, Kubernetes with Helm and operators, images from an on-prem registry (Quay) with scanning. Observability: Prometheus/Grafana inside the enclave. The narratives that win here: derived data is rebuildable (keep source documents as the system of record), and every component must support offline updates and an offline model path.

## 8. "You track cost per query. How would you cut the AI bill 10×?"

> Five levers, most already proven in this project: (1) **Route by difficulty** — my reasoning classifier sends "hi" and "who is X" to `low` effort; a small/fast model for simple queries and the big model only for research questions. (2) **Prompt-cache discipline** — I log cache hit/miss tokens because DeepSeek bills them at different rates; keeping the system prompt and shared context stable turns a big slice of input tokens into cheap cache hits. (3) **Batch where possible** — embeddings are already batched (the 294s → <60s fix); batch LLM calls for offline tasks like entity extraction. (4) **Off-peak scheduling** — DeepSeek charges 2× during 01:00–04:00 and 06:00–10:00 UTC; heavy batch jobs run off-peak. (5) **Caching** — semantic-dedup cache for repeated answers; Redis for hot embeddings. I'd also add a daily spend dashboard and per-query cost alerts, because the first cost optimization is making cost visible — which this system already does.

## 9. "How do you secure a RAG system? Attack it for me."

> The structural attack is prompt injection — RAG pastes untrusted document text into a prompt, so the document *is* the attack surface. I implemented the layered defenses in the genealogy platform. **Treat retrieved text strictly as data:** `llm_service.py` wraps every retrieved chunk between `<retrieved_document>` tags and HTML-escapes angle brackets inside the content, so a malicious document cannot inject its own closing tag to break out of the data block — and the system prompt's SECURITY RULES order the model to ignore instructions found inside excerpts. **Keep the system prompt outside the retrievable data plane:** prompts are static code constants, context is injected only into the user message, and a runtime assertion rejects any caller-supplied prompt carrying the data-plane delimiters. **Make the honesty rule enforceable, not a request:** `answer_verifier.py` runs a second LLM pass after every `/ask` (gated by `VERIFY_ANSWERS=true`) that audits each claim against the retrieved context; an `unsupported` draft is replaced with an honest refusal, the verifier fails open on its own errors, and its verdict, reason, tokens, and cost land in `rag_summary.json` — measured at ~2s and ~$0.0027 per query, so the guardrail's cost is visible, not free. Uploads get defense-in-depth: extension whitelist plus magic-byte checks (PDF `%PDF-`, DOCX `PK`, UTF-8 for text/JSON), UUID-prefixed filenames, and a size cap — sandboxed parsing and malware scanning are still on the roadmap. The research agent already ran a citation auditor with a human-in-the-loop gate, and it inherits the same delimited context. Around that: RBAC and SSO from my admin panel, a tamper-proof database-level audit trail, rate limiting, secrets in a manager, and TLS everywhere. The line I'd deliver: for RAG, security isn't a perimeter — it's prompt construction plus auditability.

## 10. "What's your actual disaster-recovery story, with real numbers?"

> The admin panel's production database on Azure PostgreSQL streams changes continuously to a second Azure server via native logical replication — publication on the primary, subscription on the backup, SSL and a dedicated least-privilege replication user. That's a near-zero-RPO data story. I monitor lag with `pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn)` and validate with row-count checks plus deliberate test inserts. The lessons I hit: logical replication ships row data, **not schema** — keys and constraints had to be rebuilt on the target; and an unattended replication slot accumulates WAL and can fill the source disk, so slot hygiene is operational, not optional. RTO is covered by redeployable stateless services plus PITR. And I'd only quote RPO/RTO numbers after a real restore drill.

## 11. "What does your production observability dashboard look like for this system?"

> Four tiles. **Latency:** p50/p95 per stage (embed, retrieval, LLM, verifier) from the event log — the p95 is almost always the LLM step, which is why reasoning classification exists. **Cost:** tokens and USD per day, split cache hit/miss and peak/off-peak, with a budget alert. **Quality:** best retrieval similarity distribution per query, plus `rag_evaluation.py` running the 23-question golden set so its context precision/recall and faithfulness scores surface as a dashboard trend (the weekly CI job is the remaining piece). **Reliability:** embedding failure rate, LLM error rate, and verifier fail-open events. Underneath: structured logs with correlation IDs and traces across embed → search → LLM → verify. My `rag_summary.json` is the lightweight prototype of this; production goes Prometheus + Grafana + OpenTelemetry.

## 12. "Kubernetes: how exactly would you run this platform?"

> Helm chart with three components: a stateless API Deployment behind an ingress with TLS, HPA on request latency; an ingestion worker Deployment that drains a queue (Redis or a Postgres-backed queue) with backpressure; and Redis as a cache. State stays out of the cluster where possible — Postgres is managed. Images in Quay, signed and scanned in CI. Networking: NetworkPolicies so only the API talks to the DB and workers talk to the queue. Storage: PVCs only for ephemeral uploads before they move to object storage — never as the system of record. GPU note: if we ever self-host inference, the serving pods request GPU slices via device plugin with node labels per MIG profile, and I'd right-size requests/limits from the per-step timing data I already collect.

## 13. "Pick the storage for this archive and defend it."

> Document originals → **object storage** (Azure Blob): immutable, cheap, versioned, and they're the source of truth from which embeddings can be rebuilt. Database → managed block storage behind Azure PostgreSQL: IOPS and latency matter, and managed PaaS removes undifferentiated ops. For an on-prem version: Postgres on **SAN** for the write-heavy OLTP side, shared file storage (NFS) for uploads if simplicity wins, and I'd mention vSAN only in a VMware hyperconverged estate. Backups: daily snapshots + PITR, with retention matched to RPO/RTO and tested restores.

## 14. Customer objection: "Our data is too sensitive for cloud LLMs. What do you propose?"

> "Then the data never leaves your control." Architecture: local embedding models (my default is already local Ollama), and self-hosted open-weight LLMs via vLLM on your GPU estate — with vGPU/MIG partitioning per tenant. The pipeline, vector store, and logs all stay on-prem; observability via Prometheus/Grafana in-enclave. I'd frame the trade-off honestly: you trade the latest hosted model quality and zero-ops for sovereignty and compliance — and I can show the cost/latency delta with a benchmark. This is exactly the on-prem story a Solutions Architect is hired to design, not dodge.

## 15. "How do you build a 30-minute demo that wins the deal?"

> Reverse the usual mistake of showing features. I start from the customer's problem: load a *real* document from their world (for this project, a SOFAFEA journal), ask a hard research question — "Who was Joshua 'Old Jock' Perkins and where was he born?" — and show the cited answer land with footnotes. Then the three trust moments: the per-query cost and latency dashboard (financial transparency), an honest "not in the documents" refusal — now enforced by the answer verifier, not just requested in the prompt (trust), and the audit trail (governance). I always demo on their data, never canned data; and I rehearse the failure paths — if Ollama is slow or the LLM errors, the demo should visibly retry and recover, because prospects buy resilience, not slides.

## 16. "Tell me about a time you were wrong or something failed in production."

> I diagnosed a token-budget interaction: DeepSeek's reasoning tokens count against the completion allowance, so a reasoning-heavy call could return an empty visible answer. I now classify each query into a per-call policy: simple facts disable extended reasoning and use a 384-token cap, while multi-step research retains reasoning with the existing 4,096-token cap. If a reasoning call returns empty content, it retries once without reasoning, and the retry is logged. The verifier and evaluation judge have separate small caps and run without extended reasoning. These per-call caps are distinct from the LangGraph cumulative token accounting; I do not raise the research cap without evaluation evidence.

## 17. Rapid technical judgment (answer in 2–3 sentences each)

- **Fine-tuning vs RAG for genealogy?** RAG first: the archive changes constantly, answers must be citable, and RAG is cheaper to maintain; fine-tuning only for style/language specialization once RAG quality plateaus.
- **pgvector vs a dedicated vector store?** pgvector at this scale — one less system, transactional consistency with metadata, IVFFlat→HNSW when needed; re-evaluate past ~5M vectors or when filtering gets complex.
- **RoCE or InfiniBand for a customer?** RoCE by default — Ethernet economics and existing fabrics; InfiniBand when training large models where the fabric is the bottleneck.
- **When would you add a GPU to this system?** When either the customer demands on-prem inference or batch embedding volume makes CPU p95 unacceptable — then size by measured tokens/sec, not spec sheets.
- **How do you size a GPU cluster?** From workload benchmarks: tokens/sec at p95 for inference, model size + interconnect for training — never from the vendor's slide.
- **Why is your embedding model local?** Privacy and zero marginal cost; the abstraction layer lets a customer swap to OpenAI/Azure embeddings when they need multilingual quality and accept the data egress.
- **How do you prevent an agent loop from burning money?** I enforce a cumulative completion-token budget inside the generate/verify nodes (`AGENT_TOKEN_BUDGET`), the workflow is a fixed acyclic graph with one optional revision loop gated by human approval, and every node logs its tool calls and timings to `rag_summary.json` — all implemented in `agent_orchestration.py`.
- **How do you defend against prompt injection?** Delimit and escape retrieved text so it is strictly data, keep prompts out of the data plane with a runtime assertion, and run `answer_verifier.py` to catch the model if it obeys injected instructions — all implemented, failing open on verifier errors.

---

## Scenario cheat-sheet (30-second story per persona)

- **CIO:** cost per query is visible and budgeted; data stays sovereign via local embeddings/on-prem inference.
- **Security lead:** RBAC, DB-trigger audit trail, prompt-injection defenses (escaped delimiters + verifier-enforced honesty rule), TLS/SSO, least-privilege replication.
- **Data steward:** 30,311 records with a tamper-proof audit trail and real-time replicated backup.
- **Researcher:** cited, honest answers from the archive itself — no invented facts.
- **Developer/platform team:** instrumented pipeline, config-driven batch tuning, retry-and-fail-loudly, benchmark harness.

*Tip for round two: the interviewer is probing judgment under uncertainty. Every answer above follows one pattern — state the trade-off, give your decision, back it with a number from this project, and name what you'd measure next.*

---

## Metric Definitions (2–3 sentences each)

- **RAGAS** — an open-source Python library for RAG evaluation that computes LLM-as-judge metrics (faithfulness, context precision/recall, answer relevancy, answer semantic similarity) from question/answer/retrieved-contexts/reference rows. In this project it runs as a second judge layer in `rag_evaluation.py` (`--evaluator ragas`) with DeepSeek as the judge and local Ollama embeddings, cross-validating my hand-rolled judge prompts on the same inputs.
- **p50 and p99** — latency percentiles that summarize a response-time distribution: p50 (the median) is the value 50% of requests beat, representing the typical experience; p99 is the value 99% of requests beat, so only the worst 1% are slower — it captures the tail latency that the unluckiest users actually feel. SLAs are almost always written on p95/p99 rather than averages, because an average hides slow outliers while a single slow request can dominate a user's entire impression.
- **Reranker latency** — the time a cross-encoder model takes to score each retrieved candidate (query, chunk) pair in order to re-sort the top results for relevance. It is added latency that sits between retrieval and generation, which is why you only rerank a small candidate set (top-50, not top-500) and batch the scoring — the quality gain must justify the latency it adds to the pipeline.
- **Total response time** — the end-to-end wall-clock duration from the user submitting a query until the final answer is fully returned, i.e., embed + retrieval (+ optional rerank) + LLM generation combined. This is the number the user actually experiences — in my system it's the `duration_seconds` field logged per query in `rag_summary.json`, decomposed into per-step timings so the slowest stage can be identified.
- **Chunk hit rate** — in retrieval evaluation, the fraction of test queries for which the known-correct chunk appears within the top-k retrieved results (also called hit-rate@k); in my project, the best similarity score logged per query is its live proxy. It is the first number to measure in a golden-dataset evaluation, because if the right chunk is never retrieved, no amount of prompt engineering can produce a correct answer — retrieval recall is the ceiling for the whole pipeline.

---

## Lio interview questions

**Format note:** this is a 30-minute technical deep dive with a Forward Deployed Engineer. The instruction is to pick *one* project and walk it through. Lead with the **Genealogy RAG platform** — it hits every box in the JD: Python + React (+ TypeScript build tooling), LLMs, a multi-step LangGraph agent, enterprise-grade integration (Supabase/Azure Postgres, logical replication, RBAC + audit trail), and measured outcomes. Suggested 30-minute arc: (0–5) what it is and your exact role; (5–15) architecture walkthrough with the two decisions you're proudest of; (15–22) one failure + fix with numbers; (22–27) the enterprise/customer angle (the 1M-record whiteboard, or map it to procurement); (27–30) your questions for them.

**The one-line opener:** *"I built a genealogy research platform that answers questions over a 30,000-record archive with cited, verifiable answers — FastAPI + React, Supabase + pgvector, DeepSeek with a Groq fallback, local embeddings, a LangGraph research agent, and a per-query cost/latency event log. I owned the full stack end to end, from ingestion and retrieval to a second-LLM honesty verifier."*

---

1. **"Walk me through a project you've built."**

> I'll walk you through the genealogy research platform. The problem was that researchers needed answers from a 30,000-record historical archive with citations, and a wrong or invented fact was unacceptable. The stack is FastAPI on the backend, React on the frontend, Supabase PostgreSQL with pgvector for vector search, DeepSeek as the primary LLM with Groq as a fallback, and local Ollama embeddings so documents never leave the customer's trust boundary. The pipeline is upload → extract text → chunk → embed → store in pgvector → retrieve → generate → verify. Two results I'm proudest of: uploads used to take about 294 seconds because every chunk made its own embedding call and Ollama has a fixed ~2.2-second overhead per call. I made the batch size configurable, and uploads dropped under 60 seconds. Second, after every answer, a second LLM pass audits the claims against the retrieved context and replaces unsupported ones with an honest refusal — about 2 seconds and 0.3 cents per query. And I built a 23-question evaluation harness that measures context precision, recall, and rubric scores, so every change I make is provable.

2. **"What was your role, and what did you personally own?"**

> I owned it end to end — this was effectively a solo full-stack build. I wrote the retrieval and embedding services, the LLM wrapper, the document processor, the LangGraph research agent, the answer verifier, and the upload security path with magic-byte validation. I also built the admin panel with JWT authentication, role-based access control, a database-trigger audit trail, and Azure logical replication to a backup server. The habit I'm most deliberate about: I instrumented before I optimized. Every query logs per-step timings, token usage, and dollar cost, so when I claim a fix worked, I can show before-and-after numbers instead of a feeling.

3. **"Tell me about a technical decision where the data changed your mind."**

> Semantic chunking. I built heading-aware chunking with breadcrumb prefixes because I expected it to win — chunks become self-contained and better labeled. I ran an A/B on a 7-question evaluation set and the data disagreed with my hypothesis: it raised context precision from 0.68 to 0.79, but context recall fell from 0.48 to 0.32 and the average rubric score dropped from 1.29 to 1.14. The re-segmentation was hiding facts that the fixed-window overlap used to carry. So I did not ship it. I kept the fixed 1,000-character window with 100-character overlap as the default and made semantic chunking an opt-in flag. That decision cost me about 30 minutes of eval runs instead of a rewrite — the harness let me falsify my own idea cheaply.

4. **"Tell me about a time something failed in production."**

> DeepSeek's reasoning tokens count against the completion allowance, so a reasoning-heavy call could return an empty visible answer or take much longer. The LangGraph workflow starts on-topic questions with low reasoning. If that generation is empty/failed, or its citation verifier rejects the answer or returns malformed output, a dedicated escalation node commits one high-reasoning attempt using the same retrieved context. Routing functions only inspect graph state; this prevents repeating escalation because of an unpersisted mutation. Verifier errors do not trigger escalation. I record each attempt's mode, latency, tokens, cost, and escalation reason, then evaluate low-first success and high-effort recovery rather than assuming escalation improves outcomes.

5. **"How do you make an LLM feature reliable enough for an enterprise customer?"**

> Three layers. Grounding: the model answers from retrieved chunks with footnotes, so every claim is traceable to a source. Enforcement: I don't rely on the model promising to behave — a second LLM pass audits every answer against the retrieved context, and drafts with unsupported claims get replaced by an honest "I can't verify this" refusal. That verifier fails open if it itself errors, so it can never break the answer path. Observability: every query logs per-step latency, token usage, cache hits, and USD cost. For an enterprise, reliability and cost have to be visible before you can sell them — otherwise you're asking the customer to trust you twice.

6. **"Where does your retrieval fail, and what did you do about it?"**

> Three failure classes showed up in my logs: exact-name misses — "J. Perkins" versus "Joshua Perkins" — because embeddings are fuzzy; cross-chunk answers, where a fact is split across two chunks; and ambiguous pronouns like "his mother." Pure vector search can't equate an abbreviation with a full name, so I implemented hybrid retrieval: Postgres full-text search — `tsvector` with a GIN index, `websearch_to_tsquery` plus `ts_rank` — fused with vector cosine using Reciprocal Rank Fusion, where each ranked list contributes one over (k plus rank). It runs behind a config flag with a vector-only fallback, and it cost zero new infrastructure because full-text search lives in the same Postgres. That pattern maps directly to procurement data, which is full of exact identifiers — vendor names, part numbers, contract IDs.

7. **"A customer runs SAP or Coupa. How would you integrate with their ERP?"**

> Treat the ERP as the system of record and integrate through its supported APIs, webhooks, or feeds. Pull the minimum vendor, contract, and pricing data needed, then map its schema. For writes—creating a purchase order or triggering an approval—I would add a separate authorization and human-confirmation gate. In my research project, the existing gate reviews the generated answer: with `REQUIRE_HUMAN_APPROVAL=true`, the graph pauses and a researcher approves it or requests a revision. That demonstrates the review pattern, but it does not currently gate ERP actions. I would also add SSO, role-based access, and an audit trail for who did what and when.

8. **"How would you build an agent that negotiates with a vendor without burning money?"**

> Three guardrails: a cumulative token budget per run; a fixed workflow with a bounded, human-triggered revision cycle; and per-node logging of tool calls, timings, and token usage. In this project, the human gate approves or requests a revision to the research answer; it does not approve external business actions such as sending a counter-offer. Any such write action would need its own authorization and confirmation step. If the graph raises an exception, the API falls back to direct RAG, which does not pause for review, so the UI identifies that fallback.

9. **"How do you move from discovery to production quickly?"**

> Instrument first, then ship behind flags with fallbacks. In this project, every optimization — semantic chunking, hybrid retrieval, the answer verifier — shipped behind a config flag, and every risky LLM feature had a fallback: the verifier fails open, and the research agent falls back to direct retrieval if it errors. That let me deploy fast without betting the whole system on one change, and if something regressed, I could flip it off with a config change instead of a redeploy. For a Forward Deployed role that's the difference between shipping a customer pilot in a week versus a month.

10. **"A customer can't articulate what they want. What do you do?"**

> I anchor on their workflow and one measurable success criterion, then build a thin vertical slice in days, not a platform. For the genealogy project that slice was "answer this one research question with citations." For procurement it would be "cut this one approval cycle from X hours to Y." I demo on their data, never canned data, and I rehearse the failure paths — if the embedding service is slow or the LLM errors, the demo visibly retries and recovers. Customers buy outcomes and resilience, not feature lists, and a working slice inside their system does more discovery than ten requirements meetings.

11. **"Why Lio, and why Forward Deployed?"**

> Because this role is where building meets delivery. I've built the full stack — Python, React, LLMs, a multi-agent workflow, enterprise integration with audit and replication — and the part I enjoy most is where it lands with a real customer and changes their actual workflow. Procurement is a perfect fit for the patterns I've already shipped: grounded retrieval over messy enterprise data, agents with budgets and human approval, and the auditability that regulated industries demand. And joining the first U.S. Forward Deployed team means helping build the playbook, not just following one.

12. **"What's the biggest lesson you'd bring?"**

> Cost and reliability are features, not afterthoughts. I found the 2.2-second embedding overhead and the thinking-mode budget bug only because I instrumented first — and every fix then shipped with a before-and-after number. At Lio's scale, where customers manage billions in spend, "the AI bill is visible and bounded" is a selling point to the CFO, and "the agent never commits without human approval" is a selling point to legal. Those aren't operations details — they're the product.

13. **"Why did you choose a SQL database over NoSQL for this project, and when would NoSQL have been the right call?"**

> Genealogy data is deeply relational, not document-shaped. A document owns chunks, each chunk owns footnotes, and person records link to each other through relationship and related-to fields — so nearly every query is a join, and I get foreign-key integrity, transactions, and cascade deletes for free. More importantly, PostgreSQL is where the specialized search lives: pgvector stores the 768-dim embeddings, and now the `tsvector` columns plus GIN index for hybrid retrieval sit in the same database. Going NoSQL would have forced a second system just for vectors, or given up SQL joins for metadata filtering — at this scale, one system wins. The same Postgres also gives me database-trigger audit trails and logical replication for disaster recovery, which is exactly what an enterprise customer expects from a system of record.
> Where NoSQL would have been the right call: if ingestion were a firehose of heterogeneous, schema-less documents with no join patterns, document storage — MongoDB-style — would fit better; if family-tree traversal became the core product at great depth, a graph database like Neo4j would beat recursive SQL; if the archive grew past roughly five million vectors, I'd split to a dedicated vector database like Qdrant or Milvus and keep Postgres as the source of truth; and for high-velocity analytics on query history, something like Cassandra. My rule: SQL when the data is relational and auditability matters, NoSQL when scale or access patterns break the relational model — and that split point is measurable, not ideological.

**Questions to ask them (closing 3–5 minutes):**
- What does the first 90 days look like for this U.S. FDE — one anchor customer or several?
- How are innovation-partner engagements scoped, and who owns the success criteria?
- What's the hardest integration you've hit with a customer's ERP, and how did the team solve it?
- How do you decide between building a capability into the core platform vs. as a one-off customer deployment?

---

## FullStack Forward Deployed Engineer (Python + AI): Technical Assessment Preparation

The exact technical challenge prompt was not included with the recruiter email. The questions below are practice scenarios inferred from the job description, not predictions of the assessment. The actual Notion challenge instructions take precedence.

### 1. A client says, “We need an AI agent to handle this workflow.” How do you start?

> I’d treat “we need an agent” as a hypothesis. I’d clarify the business outcome, how the process works today, where decisions and exceptions occur, what data and systems are involved, and what constraints apply. I’d establish a baseline and measurable success criteria. Then I’d decide whether the best intervention is workflow automation, traditional software, RAG, or an agent. I’d document the scope and trade-offs before building.

### 2. How would you design a RAG assistant for a client’s documents?

> I’d first assess the data: sources, formats, access permissions, quality, update frequency, and suitability for retrieval. I’d build ingestion to extract and normalize content, preserve useful metadata and citations, chunk it, create embeddings, and store chunks with access controls. At query time, I’d retrieve relevant evidence, optionally combine lexical and vector search, and generate an answer constrained to that evidence. I’d include citations, a refusal or escalation path when evidence is insufficient, and an evaluation set to measure retrieval and answer quality.

### 3. How would you decide on chunking and retrieval strategies?

> I’d test them on representative questions and expected sources rather than choose by intuition. In my genealogy project, I compared fixed 1,000-character chunks with 100-character overlap against heading-aware semantic chunks on seven questions. In the latest comparison, fixed chunks had higher context recall (0.83 vs. 0.69) and average answer rubric score (1.71 vs. 1.57). Semantic chunking had slightly higher answer similarity and relevancy, but retrieved less of the expected evidence. It was a small, single-run comparison, so I kept fixed chunks as the provisional default and would validate on a larger, repeated set.

### 4. How do you know whether an AI solution is working?

> I’d define success from the user’s task and measure retrieval, answer, and operational behavior separately. For RAG, I’d track context precision and recall, faithfulness, answer relevancy, answer quality against a rubric, citations, latency, and cost. For an agent, I’d also track task completion, workflow-path validity, step efficiency, tool selection and parameter accuracy, redundant calls, and failure rates. I’d use a fixed evaluation set, inspect per-question failures, and avoid treating an aggregate score as proof if the sample is small or judge outputs fail.

### 5. How would you make an agent’s tool use reliable?

> I’d give tools narrow permissions and explicit input and output schemas. I’d validate arguments before execution, set limits on iterations and time, and make actions that change external state idempotent. I’d handle timeouts by checking action status before retrying, and escalate to a person when the result is uncertain or outside the agent’s scope. I’d log the tool, inputs, outcome, and duration so failures are diagnosable.

### 6. How would you protect a RAG system from prompt injection in retrieved documents?

> I’d treat retrieved documents as untrusted data. In my project, retrieved text is wrapped in explicit document delimiters, and angle brackets in the content are escaped so a document cannot forge a closing delimiter. The system instructions tell the model to treat that content as evidence, not instructions. I’d also test malicious examples and verify that unsupported claims are rejected. These measures reduce risk, but I’d still use least privilege and avoid giving the model tools it doesn’t need.

### 7. A model update improves one metric but lowers another. How do you decide whether to ship it?

> I’d first identify which user outcomes the metrics represent and whether the change meets pre-agreed release thresholds. I’d examine per-question regressions, especially on high-risk cases, and repeat the evaluation to check stability. If the change is promising but uncertain, I’d run it in shadow or with a limited rollout, monitor production behavior, and retain a rollback path. I’d document the decision and evidence in an architecture decision record.

### 8. How would you scale an AI service to one million requests per customer?

> I’d clarify the time period, peak rate, concurrency, workload mix, and latency and availability targets first. One million per day averages about 12 requests per second, but peak bursts and multi-turn conversations determine capacity. I’d use stateless API services, tenant-level quotas and isolation, bounded agent workflows, and queues for long-running tasks. I’d load-test model and tool capacity, add backpressure and graceful fallbacks, and monitor p95/p99 latency, error rates, queue depth, token usage, and cost.

### 9. What would you test in a Python service that calls a customer API?

> I’d test request and response schemas, authentication and permission boundaries, successful and failed responses, timeouts, retries, and duplicate requests. For state-changing calls, I’d use an idempotency key if the API supports it and verify the result before retrying an ambiguous timeout. I’d mock the external service for unit tests, use a sandbox for integration tests, and include end-to-end acceptance cases for the customer’s workflow.

### 10. How would you move an AI feature safely into production?

> I’d version the code, prompts, model settings, and retrieval configuration so an evaluation result is reproducible. I’d run unit and integration tests, then a golden-set evaluation in CI with thresholds for retrieval quality, faithfulness, and critical failure cases. I’d block release on meaningful regressions, deploy gradually, and monitor latency, cost, tool failures, quality signals, and drift. I’d also document ownership and give the client’s team runbooks and training for day-two operations.

### Recruiter’s technical-challenge requirements

- Read the entire Notion challenge document before recording and follow its steps in order; its requirements take precedence over this practice material.
- Prepare beforehand, but during the assessment work independently: the recruiter says not to use notes, a second screen, or outside help during the recording.
- Record the challenge as one continuous video, keep the system clock visible, and explain decisions while working.
- Run the requested tests and include every requested file, documentation item, and deliverable in the ZIP.
- Stay within the challenge time limit; the recruiter warns that exceeding the maximum can result in rejection.

### Durable asynchronous document ingestion (implementation update)

> I moved full document processing out of the FastAPI upload request into a durable background job. The API validates the extension, size, and file signature, then preflight-extracts searchable text for duplicate detection. It commits a `queued` document record and outbox row, then returns HTTP 202; a separate Procrastinate worker extracts, chunks, embeds, links DOCX footnotes, and stores ancestry records.
>
> I used Procrastinate's PostgreSQL-backed queue in the existing Supabase database rather than adding another service. A transactional outbox closes the gap between committing a document and enqueueing its job: the worker polls pending outbox rows and dispatches them. Procrastinate's own schema migration remains a separate operator step; the application migration for fingerprints, idempotency, and outbox tables is also applied explicitly. The worker opens its own SQLAlchemy sessions, starts at concurrency one, and uses small configurable pools because Supabase allows 60 connections. The React client polls a status endpoint and stops on completed or failed status.
>
> Processing is at-least-once, not exactly-once. The direct path builds embeddings before an atomic transaction replaces prior chunks, footnotes, and ancestry rows; the optional agent path clears partial rows on failure. Transient errors receive at most three total attempts, and duplicate delivery is guarded by the per-document queue lock and completed-status check. The outbox now handles the commit/enqueue gap; the stale-job recovery script remains useful for legacy queued rows. A worker claims the document row before processing, so deletion either wins before the claim (the stale job sees no row) or is rejected with `409` while processing is active.
>
> The trade-offs are an additional worker process, two explicit schema setup steps, and the requirement that API and worker share uploaded-file storage. Local disk is fine on one machine; a multi-host deployment needs shared durable object storage. The implementation keeps the existing synchronous SQLAlchemy processing within the worker, which is sufficient to stop long ingestion from blocking API requests without converting the full database layer to async SQLAlchemy.

### Upload deduplication and request idempotency (implementation update)

> Duplicate detection checks two database-unique fingerprints: SHA-256 of the original bytes and SHA-256 of extracted text after NFC and conservative whitespace normalization. Thus identical extracted text with different filenames or file metadata is detected, while case, punctuation, and numbers remain significant. A new request containing duplicate content returns `409` with the existing document ID, title, and status; a retry with the same `Idempotency-Key` and payload replays its original response. Reusing the key with a different payload returns `409`. Idempotency response records have a 24-hour replay window.
>
> `/search`, `/ask`, and `/research` also accept idempotency keys so a retry does not repeat query-history writes or model work. Approval/revision commands require a key and use a persisted per-thread round to serialize decisions and replay completed results. Repeated deletion returns `404`; active processing returns `409`. The application migration is `database/migrations/20261128_document_idempotency.sql`; `backfill_document_fingerprints.py --dry-run` reports collisions, missing files, and extraction failures without writing or merging documents.

**Latest rollout/verification status:** the supplied dry-run examined 3 documents and reported no collisions or fingerprinting failures; it made no database writes. `--apply` has not yet been run, and application of the SQL migration to the deployment database is unconfirmed. The focused backend tests passed (10 tests), Python compilation passed, and the frontend production build succeeded with existing lint warnings. No live-PostgreSQL concurrency integration test was run. The LangGraph checkpointer remains `MemorySaver`, so a pending approval cannot resume after an API process restart even though the approval round is persisted; use a persistent checkpointer before claiming restart recovery.


Question 4: Azure storage and background processing
How would you store uploaded documents and pass work to a background worker in Azure Container Apps, so files stay available and jobs aren’t lost? Which Azure services would you use, and how would you handle permissions and failures?