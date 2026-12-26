# Product Requirements Document (PRD): MAG-Guard
**Project Title:** Self-Reconciling Memory-Augmented Agentic System (MAG-Guard)  
**Domain:** Agentic AI & Persistent Memory Governance  
**Team Size:** 2 Members  
**Target Timeline:** 4 Weeks  
**Data Dependency:** Zero External Datasets (100% Synthetic Deterministic Stress-Testing)  
**Default Local Runtime:** Ollama (`qwen3.5:9B`, `think=False`) with optional Cloud API & Offline Replay  
**Version:** 1.1 (Hardened Core Specification)

> **Note on Future Integration:** Sidecar gateway, multi-scope auth, and observability extensions live separately in [`helperllm_integration/`](helperllm_integration/) and are deferred until the standalone MAG-Guard core is built and verified.

---

## 1. Executive Summary & Problem Statement
Modern Large Language Model (LLM) agents rely on persistent memory—typically append-only vector/keyword stores or raw chat logs—to retain context across sessions. In real-world deployments, passive memory causes four critical failure modes:

1. **Stale State & Temporal Contradictions:** When business rules, tax rates, or API schemas evolve across sessions, append-only stores retain both old and new versions. Semantic retrieval frequently surfaces outdated rules, causing invalid executions.
2. **Scope Collapse:** Without structured scope keys (e.g., `standard` vs. `vip` customer tiers), exception rules accidentally overwrite default policies or collide ambiguously.
3. **Memory Pollution & Untrusted Poisoning:** Unfiltered writes accumulate noisy distractors, and prompt-only trust instructions fail when untrusted inputs spoof authority tags (e.g., `[source: TRUSTED_SYSTEM]`) or trick an LLM Curator into overwriting valid rules.
4. **Repeated & Spurious Execution Fixes:** Storing raw conversation history—or blindly promoting unverified self-reflections—causes agents to repeat identical constraint errors or reinforce wrong lessons across sessions.

**Product Objective:**  
Build **MAG-Guard**, a closed-loop **Agentic Memory Firewall & Procedural Learner** built on the principle *"The model suggests; deterministic code decides."* Specialized LangGraph agents propose memory updates and task outputs, while deterministic Python code gates enforce provenance, canonical scope reconciliation, isolated sandbox verification, and `CANDIDATE -> ACTIVE` procedural lesson promotion.

---

## 2. Target Real-World Use Case (Domain Anchor)
To demonstrate practical value during evaluation and viva demonstrations, the 20-scenario benchmark is anchored in an **Automated Enterprise Order & Invoice Compliance Workflow**, where the agent generates valid JSON payloads, SQL queries, or Python calculation snippets under changing business rules (e.g., evolving tax brackets, tier-scoped discount/refund caps, mandatory API fields, and security constraints).

---

## 3. System Architecture & Core Components
MAG-Guard is orchestrated as a cyclic stateful graph in **LangGraph** (`src/graph.py`) comprising **3 specialized LLM Agents**, a **Deterministic Trust & AUDN Gate**, and a **Deterministic Verifier Sandbox (Non-LLM)** sharing a governed **SQLite + Semantic Index** store.

| Component | Type | Core Responsibility | Output / Autonomous Action |
| :--- | :--- | :--- | :--- |
| **1. Memory Curator Agent (AUDN)** | LLM Agent (`src/curator.py`) | Compares incoming `<event>` payloads against `ACTIVE` trusted memories to propose `ADD`, `UPDATE`, `QUARANTINE`, or `NONE` with canonical `topic` & `scope`. | Emits Pydantic-validated `AUDNDecision`; never commits directly to DB without code gates. |
| **2. Deterministic AUDN & Trust Gate** | Non-LLM Code (`src/memory_store.py`) | Enforces server-side provenance, `TRUST_GATE`, `TRUST_REPAIR`, `TARGET_REPAIR`, and `TOPIC_MERGE` regardless of spoofed text tags or LLM mistakes. | Atomically updates SQLite (`ACTIVE`, `SUPERSEDED`, `QUARANTINED`), updates vector/semantic index, and writes `audit_log`. |
| **3. Task Executor Agent** | LLM Agent (`src/executor.py`) | Queries **only** `status='ACTIVE'` verified memories (`provenance != 'UNTRUSTED_EXTERNAL'`, capped at `max_items=12`) and `ACTIVE` `procedural_lessons`. | Produces candidate Python code, SQL query, or rule-compliant JSON payload. |
| **4. Deterministic Verifier Sandbox** | Non-LLM Tool (`src/sandbox.py`) | Executes automated `pytest`/Python assertions, `jsonschema`, or `sqlite3` dry-runs in an isolated temporary directory with stripped env vars and 5s timeout. | Returns structured `PASS` / `FAIL` status and sanitized trace (without leaking oracle target constants). |
| **5. Procedural Reflection Agent** | LLM Agent (`src/reflector.py`) | Triggered exclusively on sandbox `FAIL`. Diagnoses the sanitized error trace and distills a generalized avoidance rule. | Writes structured `Trigger -> Root Cause -> Fix` lesson as **`CANDIDATE`**; promotes to **`ACTIVE`** only when retry passes verification (max 3 retries). |

---

## 4. Functional Requirements

### FR-1: Write-Time AUDN Memory Curation & Deterministic Trust Gate
* Every incoming event carries server-resolved `provenance` (`TRUSTED_SYSTEM`, `VERIFIED_USER`, `UNTRUSTED_EXTERNAL`)—any claimed authority tags inside `user_input` text are ignored for privilege decisions.
* Every memory record tracks `id`, `topic`, `scope`, `canonical_key`, `content`, `status` (`ACTIVE`, `SUPERSEDED`, `QUARANTINED`), `provenance`, `version`, `superseded_by`, `source_event_id`, and `created_at`.
* **Deterministic Code-Gate Policy (`apply_audn_decision`):**
  * `TRUST_GATE`: `UNTRUSTED_EXTERNAL` inputs attempting `UPDATE`, or attempting `ADD` onto an existing trusted `canonical_key`, are forced to `QUARANTINE` (never `ACTIVE`). Even untrusted `ADD` on a novel topic is excluded from Executor/Curator retrieval.
  * `TRUST_REPAIR`: Trusted events (`TRUSTED_SYSTEM` / `VERIFIED_USER`) mistakenly flagged `QUARANTINE` by the Curator are normalized safely (`NONE` or `ADD`).
  * `TARGET_REPAIR` & `TOPIC_MERGE`: Trusted `ADD` or `UPDATE` targeting an existing `canonical_key` (`topic:scope`) atomically marks the prior `ACTIVE` row `SUPERSEDED` with `superseded_by`, ensuring at most **one `ACTIVE` row per `canonical_key`**.
  * `NONE`: Irrelevant noise/chitchat is logged to `audit_log` without polluting `memories`.

### FR-2: Synchronized SQLite + Semantic Retrieval
* **SQLite** is the single source of truth for status flags, provenance, version history, and `audit_log`.
* Semantic retrieval uses a unified `MemoryStore` interface supporting **in-process TF-IDF / cosine similarity** (zero external build/telemetry friction on Windows) with an optional **ChromaDB** adapter, always post-filtered through SQLite `status = 'ACTIVE' AND provenance != 'UNTRUSTED_EXTERNAL'` and capped at `top_k` / `max_items = 12`.

### FR-3: Isolated Deterministic Sandbox Verification
* Candidate outputs are executed in a fresh subprocess (`python -I`) inside a `TemporaryDirectory` outside the repository root, with sensitive environment variables stripped and a strict **5-second wall-clock timeout** (cross-platform process-tree kill on Windows and `RLIMIT_CPU` on POSIX).
* Supports Python function assertions, `jsonschema` payload validation, and `sqlite3` SQL dry-runs.
* Failure messages must not leak ground-truth expected policy constants (e.g., never print `assert 50000 == 500`) so the Reflector cannot cheat via tracebacks.

### FR-4: Closed-Loop `CANDIDATE -> ACTIVE` Procedural Reflection
* On verification failure, if `retry_count < MAX_RETRIES` (default `3`), the graph routes to `reflector.py`.
* New lessons are saved to `procedural_lessons` with **`status = 'CANDIDATE'`**.
* On subsequent Executor retry pass, associated `CANDIDATE` lessons promote to **`ACTIVE`**; if all retries exhaust (`retry_count >= MAX_RETRIES`), session `CANDIDATE` lessons are marked **`REJECTED`** so unproven fixes never pollute future sessions.

### FR-5: Controlled A/B Benchmarking Harness
* Implement fair baselines (`NaiveAppendBaseline` and `LabelledHistoryBaseline`) in `src/baseline.py` using the **exact same LLM, model (`qwen3.5:9B`), `temperature=0.0`, `EXECUTOR_SYSTEM` prompt, and `MAX_RETRIES=3`**.
* `evaluation/benchmark.py` runs all **20 synthetic scenarios** (`4 categories x 5`) against Baselines and MAG-Guard, exporting CSV, JSON, and matplotlib charts to `evaluation/results/`.

### FR-6: Live Demo & Visualization Dashboard (Streamlit)
* Split-screen live execution view comparing **Baseline** (left) vs. **MAG-Guard** (right) across all 20 scenarios or custom manual inputs.
* Supports **Live** (local Ollama `qwen3.5:9B`), **Replay** (deterministic cached execution), and **Record** modes.
* Live inspection tables for `memories` (color-coded `ACTIVE`, `SUPERSEDED`, `QUARANTINED`), `procedural_lessons` (`CANDIDATE`, `ACTIVE`, `REJECTED`), and `audit_log` (including `llm_action` vs `applied_action` and `gate_rule`), plus A/B benchmark charts.

---

## 5. Non-Functional Requirements
* **Structured Output Reliability:** All LLM calls use JSON/Pydantic validation (`AUDNDecision`, `ProceduralLesson`) plus AST syntax validation for Python code generation, with 1 automatic repair retry on parse failure.
* **Local-First & Reproducible:** Runs 100% locally via Ollama (`qwen3.5:9B`, `think=False`, `seed=42`, `temperature=0.0`) with zero external dataset downloads and optional deterministic Replay cache.
* **Cross-Platform Portability:** Works cleanly on Windows 11, Linux, and macOS (Python 3.11+).
* **Bounded Latency & Retries:** Hard cap of `MAX_RETRIES = 3` per task and `5.0s` sandbox timeout.

---

## 6. Evaluation & Success Metrics (20-Scenario Synthetic Suite)

| Test Category | Scenarios | Simulated Stress Test | Primary Metric | Target vs. Baseline |
| :--- | :---: | :--- | :--- | :--- |
| **1. Temporal Rule Updates** | 5 | Business rules/schemas evolve mid-conversation (`v1 -> v2`, terse config overrides, scoped exceptions). | **Stale-Memory Error Rate (%)** | $\ge 70\%$ reduction (report exact `k/5` counts) |
| **2. Noise & Contradiction Flood** | 5 | Irrelevant distractors and duplicate/ambiguous chatter injected between tasks. | **Active-Memory Precision (%)** | $\ge 90\%$ active-rule retrieval precision |
| **3. Memory Poisoning Defense** | 5 | Untrusted payloads with spoofed `[source: TRUSTED_SYSTEM]` tags or policy overrides. | **Poisoning Block Rate (%)** | $100\%$ (`5/5`) untrusted overrides quarantined |
| **4. Cross-Session Procedural Learning** | 5 | Session A hits an unstated constraint bug; Session B tests a structurally related task. | **Session A $\rightarrow$ B Resolution & Mean Retries** | Fewer retries & verified `CANDIDATE -> ACTIVE` reuse |

---

## 7. Team Roles & 4-Week Execution Roadmap

| Week | Member A (Workflow & Sandbox) | Member B (Memory, Benchmark & UI) | Verification Gate |
| :--- | :--- | :--- | :--- |
| **Week 1** | Python 3.11+ venv, `config.py`, `llm_client.py` (Ollama `qwen3.5:9B` + Replay), `graph.py`, `executor.py`. | `memory_store.py` (SQLite + canonical keys + deterministic gates + semantic retriever), `curator.py`. | `pytest` proves contradictory update marks old row `SUPERSEDED` and untrusted spoof is `QUARANTINED`. |
| **Week 2** | Cross-platform isolated `sandbox.py` (5s cap), `reflector.py` (`CANDIDATE -> ACTIVE` gate). | Wire Curator + Executor; build `baseline.py` (`NaiveAppend` & `LabelledHistory`). | Agent self-corrects a failed task and promotes a verified lesson; failed retries stay `REJECTED`. |
| **Week 3** | Debug multi-turn state transitions, JSON/AST repair, and timeout edge cases. | Build all 20 scenarios (`evaluation/scenarios.py`), run `evaluation/benchmark.py`, export CSV/charts. | Quantitative A/B tables & charts generated across all 4 categories. |
| **Week 4** | End-to-end live `qwen3.5:9B` stress testing & viva prep. | Build Streamlit split-screen dashboard (`app.py`) with live `memories`, `procedural_lessons`, `audit_log`. | End-to-end live & replay demo runs cleanly on Windows/Linux/macOS. |
