# MAG-Guard Architecture Decision Records (ADRs)

> **Purpose:** Lock every major architectural decision, record rejected alternatives, and explicitly resolve the drift between [`README.md`](../README.md) and [`mag_guard_helperllm_integration.md`](../mag_guard_helperllm_integration.md).

---

### ADR-001: Sidecar LLM Gateway (Option A) as Primary Integration Pattern
- **Status:** Accepted
- **Context:** HelperLLM provides auth, rate/budget limiting, telemetry, guardrails, and routing backed by `llm_logs.db` and `usage_ledger`. Merging directly into MAG-Guard (Option B) mixes gateway and memory schemas and couples dependencies.
- **Decision:** Run **HelperLLM as a local HTTP sidecar gateway** (`http://127.0.0.1:8000`) for all LLM inference, budgets, logs, and key verification (via a dedicated `/auth/verify` endpoint). Keep **content scanning & redaction** available as a tiny zero-dependency shared library (`guardrails.py` / `redaction.py`) so MAG-Guard can also perform **in-process Rules 6 & 7** on Curator proposals, retrieved memories, and verifier traces without extra HTTP hops.
- **Consequences:** Clean DB isolation (`memories.db` vs `llm_logs.db`); supports multi-language or standalone demos; requires robust HTTP error/timeout handling and graceful degradation when the sidecar is offline.

### ADR-002: Native Ollama `/api/chat` + Structured Outputs + Spotlighting
- **Status:** Accepted
- **Context:** [`mag_guard_helperllm_integration.md`](../mag_guard_helperllm_integration.md) flattened system and user prompts into a single string for `/api/generate`, breaking model chat templates, inviting `### System Instructions` spoofing, and causing guardrail false positives on system prompts.
- **Decision:** Add/require a **role-separated `/chat` schema** (`messages: [{role, content, trust_tag?}]`) forwarding directly to **Ollama `/api/chat`**, supporting:
  - `format`: full JSON Schema object (for Curator AUDN proposals & Reflection structured output),
  - `temperature` and `seed` (deterministic benchmark execution),
  - `think`: explicit boolean per stage (never blindly hardcoded without ablation),
  - `num_predict` / `max_tokens` sized per stage,
  - **Spotlighting delimiters** (per-request randomized XML-style tags) around all untrusted event/memory/traceback content.
- **Consequences:** Preserves instruction hierarchy, eliminates guardrail self-blocking on system prompts, and cuts malformed JSON hallucinations drastically.

### ADR-003: Four-Scope Least-Privilege API Key Model
- **Status:** Accepted
- **Context:** The original guide mapped `role="admin"` to both HelperLLM dashboard/metrics administration **and** MAG-Guard `TRUSTED_ADMIN` policy writes, and didn't distinguish pipeline stage keys from event-source keys.
- **Decision:** Enforce four distinct key scopes stored as SHA-256 hashes:
  1. `telemetry_read` — Streamlit dashboard, `/stats`, `/budgets`, `/logs`, `/metrics` (zero write authority).
  2. `pipeline_stage` — `mag-curator`, `mag-executor`, `mag-reflection`, `mag-baseline` (inference + stage accounting only; rejected if used as an event sender).
  3. `event_untrusted` — standard/external event producers (cannot mutate authoritative `rule` records).
  4. `policy_writer` — verified trusted policy authorities (`TRUSTED_ADMIN` / `OPS_ADMIN`, optional per-domain scope restriction e.g. `domain="refunds"`).
- **Consequences:** Leaking the dashboard key cannot poison memories; a compromised stage key cannot forge admin policy updates.

### ADR-004: Fail-Closed Fallback Policy for Governance & Benchmarks
- **Status:** Accepted
- **Context:** Automatic fallback from `qwen3.5:9b` to `qwen2.5:1.5b` / `0.5B` prevents HTTP errors in chatbots, but causes hallucinated AUDN decisions, malformed lessons, and invalid mixed-model benchmark results in MAG-Guard.
- **Decision:**
  - **Benchmarks (`Week 4`):** `enable_fallback: false` always. Errors are logged as explicit failure outcomes, never rescued by a weaker model.
  - **Memory-mutating stages (`Curator`, `Reflection`):** Fail closed — if `fallback_used == true`, never commit `ACTIVE` memory mutations (quarantine / flag `PENDING_REVIEW` or abort).
  - **Non-mutating demo resilience (optional):** Fallback is allowed for read-only/advisory Executor dry-runs only when visibly tagged `rescued-by-fallback` in UI and logs.
- **Consequences:** Protects persistent memory from small-model hallucination contamination while keeping HelperLLM's fallback feature explicitly demonstrable in a dedicated Resilience/Failover test.

### ADR-005: Non-Destructive Bi-Temporal SQLite Memory + Canonical Scope Keys + Tamper Signing
- **Status:** Accepted
- **Context:** Pure prose AUDN updates risk contradiction misses (*"refund ceiling"* vs *"max payout"*), scope collapse (exception wiping default rule), and loss of audit history. `README.md` also listed `ChromaDB / FAISS` alongside `SQLite`.
- **Decision:**
  - **Phase 1 (Core / Guaranteed):** Structured **SQLite** with non-destructive bi-temporal versioning (`valid_from`, `valid_to`, `ingested_at`, `status`, `superseded_by`), canonical uniqueness keys (`domain`, `entity`, `scope`, `attribute`), immutable `audit_logs`, and **SHA-256 content integrity hashing + HMAC-SHA256 / optional Ed25519 signature** checked on every read.
  - **Phase 2 (Optional Adapter):** Pluggable **vector retrieval interface** (`ChromaDB` / `FAISS`) strictly behind a `MemoryRetriever` abstraction, filtering vector candidates back through SQLite `status='ACTIVE'` + signature verification before returning anything to the Executor.
- **Consequences:** Solves stale rules, scope collapse, and DB tampering deterministically while honoring the `README.md` roadmap cleanly without premature complexity.

### ADR-006: Two-Stage Procedural Memory Gate (`CANDIDATE -> ACTIVE`)
- **Status:** Accepted
- **Context:** *MemoryGraft* and Reflexion failure-mode research prove that a single passing unit test can still produce a spurious or harmful generalized `Condition -> Verified Fix` lesson.
- **Decision:** Reflection writes new procedural lessons with `status='CANDIDATE'`, linked to the exact failing test signature and deterministic verifier trace. Promotion to `ACTIVE` requires: (1) schema + Rule 6/7 scan pass, (2) passing the triggering test **plus** a regression check against previously passing tests (or cross-session verification threshold), and (3) ongoing runtime tracking (`success_count`, `failure_count`) with automatic demotion on repeated post-retrieval failures.
- **Consequences:** Eliminates self-reinforcing error loops and *MemoryGraft*-style imitation drift.

### ADR-007: Orchestration — Reconciling `LangGraph` vs Plain Python Pipeline
- **Status:** Accepted
- **Context:** `README.md` names **LangGraph**; `mag_guard_helperllm_integration.md` refers to plain Python modules (`agents.py`, `memory_db.py`, `verifier.py`, `app.py`).
- **Decision:** Model the MAG-Guard pipeline as an explicit **typed state graph** (`Ingest -> Auth & PreScan -> Curator -> Trust Gate -> Execute -> Verify -> [Reflect -> Retry] -> Commit`) implemented with **LangGraph** (thin orchestration wrapper with zero hidden prompts/retries) **calling clean pure-Python domain modules** under `src/mag_guard/`. All security gates, budgets, and DB commits live in pure Python — never inside LLM-driven LangGraph conditional routing.
- **Consequences:** Aligns with `README.md` while keeping the core testable without LangGraph magic and preserving clean separation of concerns.

### ADR-008: Explicit Retry Accounting & Atomic Budget Enforcement
- **Status:** Accepted
- **Context:** Ambiguity between "3 retries" (8 worst-case calls) vs "3 total attempts" (6 worst-case calls) caused incorrect worst-case math (`7`) in the original doc.
- **Decision:** Standardize on **`MAX_EXECUTION_ATTEMPTS = 3`** (1 initial + 2 retries) by default, configurable to `4` (1 initial + 3 retries), with exact formula:
  - `worst_case_calls = 1 (Curator) + MAX_EXECUTION_ATTEMPTS (Executor) + (MAX_EXECUTION_ATTEMPTS - 1) (Reflection)`.
  - Every attempt passes through HelperLLM's atomic `BEGIN IMMEDIATE` budget reservation (`usage_ledger`) with per-stage `max_tokens` sized to prevent truncation-induced retries.
- **Consequences:** Accurate capacity planning, zero runaway retry loops, no wasted retries from JSON/code truncation.

### ADR-009: Two-Tier Statistical Evaluation (Pilot + Stratified Holdout)
- **Status:** Accepted
- **Context:** A 20-case benchmark (`5` per category) gives a 95% Wilson CI width of ~±35% per category — fine for a quick demo, useless for rigorous claims.
- **Decision:** Maintain two explicitly labeled suites sharing the same JSONL schema:
  - **Tier 1 (`pilot_20.jsonl`):** 20-case fast smoke & live demo suite (directly satisfies the Week 4 demo item).
  - **Tier 2 (`holdout_120.jsonl`+):** 120–200 case stratified holdout suite (including benign code/SQL near-misses, obfuscated injections, semantic lies, *MINJA*/*MemoryGraft* cases, temporal/scope conflicts, and cross-session procedural tasks) reporting **Wilson 95% confidence intervals**, zero silent fallback, and strict separation of dev vs holdout sets.
- **Consequences:** Fast iteration during development and intellectually honest, defensible metrics for reports and reviews.
