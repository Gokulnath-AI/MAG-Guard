# MAG-Guard Deep Research Brief & Threat Model

> **Purpose:** Establish rigorous, literature-grounded knowledge on LLM inference reliability, hallucinations, Memory-Augmented Generation (MAG), agentic memory poisoning, and gateway defenses **before** writing application code. Every architectural fix in [`implementation.md`](../implementation.md) and requirement in [`PRD.md`](../PRD.md) traces directly back to a finding in this document.

---

## 1. Research Landscape & Key Takeaways

### 1.1 OWASP Top 10 for Agentic Applications — ASI06 (Memory & Context Poisoning)

Unlike ephemeral single-turn prompt injection, **OWASP ASI06** targets *persistence*: corrupting RAG stores, long-term memory logs, summaries, or shared multi-agent scratchpads so that malicious or false data is later retrieved and treated as **trusted internal fact**.

- **Cascading links:** ASI06 routinely escalates into **ASI01 (Agent Goal Hijack)** when poisoned context reshapes objectives, and **ASI08 (Cascading Failures)** when corrupted memories propagate to peer agents or future sessions.
- **Core OWASP ASI06 mitigations adopted by MAG-Guard:**
  1. Strict **content provenance & source trust metadata** on every memory record.
  2. **RBAC & least-privilege writes** (no blanket write access to long-term memory).
  3. **Treating agent-written state as untrusted input** (Curator rewrites and Reflection lessons pass through the exact same gate as raw external events).
  4. **Recency, scope, and anomaly checks** against baseline policies.
  5. **Human-in-the-Loop (HITL) escalation** for high-stakes policy changes (quarantine/review queue instead of silent overwrite).

### 1.2 Landmark Memory Poisoning Attacks (2024–2026)

| Attack / Paper | Core Mechanism | Why Naive Defenses Fail | MAG-Guard Countermeasure |
| --- | --- | --- | --- |
| **AgentPoison** (Chen et al., 2024) | Optimizes backdoor triggers inside RAG/memory records so specific queries deterministically retrieve poisoned entries and hijack actions. | Pure vector/keyword similarity ignores provenance and trust score. | Cryptographic source identity + trust-weighted retrieval + `ACTIVE`-only filtering + quarantine. |
| **MINJA** (Dong et al., NeurIPS 2025) | **Query-only** injection without DB write access; uses indication prompts & progressive shortening to trick auto-summarizers into persisting malicious instructions. | Assumes external users can't write to memory, ignoring *indirect* writes via Curator summarization. | Never let untrusted events trigger `ADD`/`UPDATE` to authoritative rules; scan **post-Curator proposed content** before persistence. |
| **MemoryGraft** (Srivastava & He, Dec 2025) | Plants malicious **"successful experiences"** into procedural history; agents semantically imitate the poisoned precedent on future tasks. | Traditional detectors look for jailbreak/override syntax — grafted experiences read like normal successful task logs. | **Hard `verifier.py` sandbox**, hidden regression tests, and **`CANDIDATE -> ACTIVE` procedural memory gating** (never trust a single self-reported success). |
| **A-MemGuard** (2025–2026) | Identifies contextual invisibility (records look benign alone, malicious together) and self-reinforcing error cycles; proposes **consensus validation + dual "lessons learned" memory**. | Static regex scanning alone evaluates single strings in isolation. | **Dual-store separation** (authoritative policy rules vs procedural lessons vs quarantined events) + **assembled-context rescanning** prior to Executor calls. |

> **Design Insight (Provenance & Trust):** Recent runtime defenses (e.g., cryptographic signing with **Ed25519** / HMAC + dynamic **Beta-Binomial trust scoring** per source) prove that memory entries should be **tamper-evident at read time**, not merely checked once at write time. MAG-Guard adopts **SHA-256 content integrity hashing + optional HMAC/Ed25519 record signatures** on stored `ACTIVE` memories so direct DB tampering is detected and quarantined automatically.

### 1.3 Agentic Memory Architectures: Mem0 vs. Zep / Graphiti

| Dimension | Mem0-style (AUDN Compact Facts) | Zep / Graphiti-style (Bi-Temporal Graph) | MAG-Guard Hybrid Choice |
| --- | --- | --- | --- |
| **Write policy** | `ADD` / `UPDATE` / `DELETE` / `NOOP` | Non-destructive edge invalidation (`valid_from`, `valid_to`) | **AUDN + Non-Destructive Bi-Temporal Versioning** (`ACTIVE` -> `SUPERSEDED`, never hard-deleted) |
| **Historical auditability** | Low if overwritten/deleted | High ("What did the agent believe at time *T*?") | High (`valid_from`, `valid_to`, `ingested_at`, `superseded_by`, immutable `audit_logs`) |
| **Token footprint** | Very compact | Can bloat if historical edges leak into prompt | Compact: retrieve **only** `status = 'ACTIVE'` valid at `as_of` timestamp |
| **Failure mode** | Lossy summarization drops IDs/versions/scopes | Slow ingestion / competing historical facts in context | Store **canonical structured fields** (`domain`, `entity`, `scope`, `attribute`, `value`) alongside prose |
| **Benchmark warning** | Vendor scores on *LongMemEval* / *LoCoMo* / *BEAM* fluctuate substantially across third-party harnesses, judge models, and prompts. | Same — self-reported scores are sensitive to harness config. | Report **deterministic code-verified metrics** + Wilson 95% CIs on a fixed, reproducible harness with zero fallback contamination. |

**Key takeaway:** Pure prose AUDN summarization is lossy. Adding deterministic **canonical keys** (`domain`, `entity`, `scope`, `attribute`) eliminates both contradiction misses (*"refund ceiling"* vs *"max payout"*) and scope-collapse hallucinations (VIP exception overwriting default policy).

### 1.4 Reflexion & Procedural Self-Correction Failure Modes

Text-based verbal self-reflection (Reflexion, Shinn et al. 2023) fails systematically when applied blindly to persistent procedural memory:

1. **Spurious Attribution:** The LLM blames the wrong cause (e.g., "wrong import" instead of an off-by-one boundary condition) because small LLMs lack reliable counterfactual causal reasoning.
2. **Hallucination Amplification:** A fabricated critique generated by the Reflection Agent is written as ground truth and injected into the next Executor attempt — locking the agent into compounding hallucinations.
3. **Inter-Trial Interference & Oscillation:** Storing multiple failed traces and "don't do X" notes crowds the context window; the agent oscillates between approach A and approach B.
4. **Spurious "Verified Fix" Overfitting:** Even with a deterministic sandbox, passing *one* small unit test suite does **not** prove the agent's *generalized natural-language lesson* (`Condition -> Fix`) is causally valid or safe for future tasks.
5. **Context Rot:** Verbose tracebacks and stacked lessons dilute the original task specification.

**Mitigations adopted by MAG-Guard:**
- **External Grounding:** Reflection receives **structured deterministic verifier failure objects** (assertion type, failing input/expected/actual, capped traceback lines) — never vague free-form self-critique.
- **Bounded Ephemeral Retries:** Maximum **3 retries** (8 worst-case calls) or **3 total attempts** (6 worst-case calls), tracked explicitly, with strict per-stage token/cost budgets. Keep failed anti-pattern history compact (diff/summary only).
- **Two-Stage Procedural Promotion (`CANDIDATE -> ACTIVE`):** A newly discovered `Condition -> Verified Fix` lesson is **never** immediately trusted globally. It starts as `CANDIDATE` and promotes to `ACTIVE` only after passing (a) its triggering test suite, (b) a hidden/regression test suite without regressions, and (c) structural schema + guardrail validation.
- **Scoped Retrieval & Decay:** Procedural lessons are retrieved strictly by matching task domain/error signature, capped at top-*k* (e.g., `k=3`), and tracked with `success_count` / `failure_count` so harmful lessons are **automatically demoted** (`DEMOTED` / `QUARANTINED`).

### 1.5 Indirect Prompt Injection Defense: Instruction Hierarchy & Spotlighting

Research on **Instruction Hierarchy** and **Spotlighting** (Hines et al., Microsoft Research, 2024) demonstrates why flattening system instructions and untrusted data into a single plain-text prompt fails:

- LLMs process token streams without an inherent privilege bit separating instructions from data.
- **Flattening chat roles** (`### System Instructions ... ### Input ...`) via Ollama `/api/generate` destroys chat template delimiters (`<|im_start|>system`) and makes boundary spoofing trivial.
- **Spotlighting defenses** (dramatically reducing indirect injection success rates from >50% to <2% in Hines et al.'s GPT benchmarks):
  1. **True Role Separation:** Send `system`, `user`, and `assistant` messages natively via Ollama **`/api/chat`**.
  2. **Delimiting:** Wrap every untrusted event, retrieved memory block, and verifier error trace in distinct, randomized per-request boundary tags (e.g., `<untrusted_event_8f3a>...</untrusted_event_8f3a>`), sanitizing any matching closing tags inside the payload first.
  3. **Datamarking (optional ablation):** Mark passive data blocks explicitly as inert reference records with provenance badges (`source_role`, `trust_level`, `valid_from`, `status`).
  4. **Explicit Hierarchy Policy:** System prompt states that nothing inside `<untrusted_*>` or `<error_trace_*>` tags may override instructions, alter AUDN rules, or claim elevated sender privilege.

### 1.6 Local LLM Inference: Ollama `/api/chat`, Structured Outputs & Qwen3.5 Thinking Mode

Key operational facts for running small local models (`qwen3.5:9b`, `qwen3.5:4b`, `qwen2.5:1.5b`):

- **Structured Outputs (`format` JSON Schema):** Ollama `/api/chat` accepts a full **JSON Schema** object in `format` (far stricter than `"format": "json"`). Combined with **Pydantic validation** in MAG-Guard code, this eliminates malformed-JSON hallucinations at the token-sampling layer (constrained decoding).
- **Qwen3.5 Thinking Mode (`<think>...</think>`):**
  - Native reasoning improves complex contradiction analysis and root-cause debugging.
  - **Known failure mode on 4B/9B local models:** The model can loop indefinitely inside `<think>...</think>` until hitting `num_predict`, emitting zero final JSON and timing out.
  - **Interaction with `format`:** Some runtimes/wrappers mix reasoning text with constrained output parsing; parsers must cleanly separate/strip thinking blocks and enforce a hard `think` toggle per stage.
  - **Per-stage policy (evidence-driven, not blind):** Default `think: false` for fast deterministic extraction (or benchmark `think: true` vs `false` on Curator & Reflection in an explicit ablation!) with strict `num_predict` ceilings.
- **Reproducibility:** Pass `temperature: 0.0` (or documented fixed value), `seed`, and `num_ctx` explicitly on every benchmark request.
- **Availability check:** Verify installed tags via `ollama list` at startup — never assume `qwen3.5:9b` or `qwen3.5:4b` is pulled.

### 1.7 Observability & ReDoS Hygiene

- **OpenTelemetry GenAI Semantic Conventions (`gen_ai.*`):** Align HelperLLM and MAG-Guard telemetry to standard vendor-neutral attributes (`gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.request.temperature`, `gen_ai.request.max_tokens`, `gen_ai.response.finish_reasons`, `gen_ai.client.operation.duration`, plus TTFT/TPOT if streaming). Note that `gen_ai.*` remains in active *Development* status — wrap attribute names in constants for easy upgrades.
- **Privacy-by-Default:** Emit metadata (tokens, latencies, rule IDs, content SHA-256 hashes) by default; capture raw prompt/output text only when explicitly opted in and **after** secret redaction.
- **ReDoS & Normalization Bounds:** Deterministic regex guardrails claimed at `0.02–0.03 ms` on short strings can suffer catastrophic backtracking or high CPU cost on `32,000`-char adversarial payloads (especially with Unicode NFKC expansion + recursive Base64 decoding). Mitigations:
  - Bound normalization length (`MAX_SCAN_CHARS`), maximum Base64 decode depth (`1`–`2`), and maximum decoded byte expansion ratio (defending against Base64 "zip-bomb" payloads).
  - Use linear-time regex patterns (avoid nested quantifiers) or `google-re2` where available, and benchmark p99 scan latency on adversarial 32 KB inputs.

---

## 2. Explicit Threat Model (STRIDE + ASI06)

### 2.1 Assets to Protect
1. **Authoritative Rule Memory (`memories` where `memory_type='rule'`):** Active business/policy ground truth.
2. **Procedural Lesson Memory (`memories` where `memory_type='lesson'`):** Verified `Condition -> Fix` rules reused across sessions.
3. **Trust & Identity Credentials:** API keys (`key_hash` in `api_keys`), signing secret/keypair, role bindings.
4. **Execution Environment:** Verifier sandbox (`verifier.py`) — must not leak secrets, execute arbitrary host commands, or hang indefinitely.
5. **Audit & Telemetry Logs:** Integrity and privacy of `audit_logs`, `llm_logs`, and `usage_ledger`.
6. **Compute & Cost Budget:** Local GPU availability and simulated/cloud USD budget limits.

### 2.2 Trust Boundaries

```mermaid
flowchart TB
    EXT["Boundary 1: External Event Sources & Users (UNTRUSTED unless key-verified)"]
    GW["Boundary 2: HelperLLM Sidecar Gateway (Auth, Budgets, Telemetry, Input Scan)"]
    CORE["Boundary 3: MAG-Guard Core Code (Trust Gate, AUDN Engine, Provenance Signing)"]
    LLM["Boundary 4: Probabilistic LLM Calls (Curator, Executor, Reflection — UNTRUSTED OUTPUT)"]
    SBX["Boundary 5: Isolated Verifier Sandbox (No net, No secrets, 5s CPU/wall cap)"]
    DB["Boundary 6: Persistent SQLite Stores (memories + audit_logs + llm_logs + usage_ledger)"]

    EXT -->|"Bearer Source Key + Raw Event"| GW
    GW -->|"Verified Identity + Scan Verdict"| CORE
    CORE -->|"Role-Separated /api/chat + Spotlighting"| LLM
    LLM -->|"Schema-Constrained Proposal (UNTRUSTED)"| CORE
    CORE -->|"Candidate Code / Payload"| SBX
    SBX -->|"Structured Pass/Fail Trace (UNTRUSTED TEXT)"| CORE
    CORE -->|"Signed, Audited Commit"| DB
```

**Golden Rule:** Data crossing **Boundaries 1, 4, or 5** into **Boundary 3** is **always untrusted** until validated by deterministic code.

### 2.3 Threat Catalog & Exact Defenses

| ID | Threat / Attack | STRIDE / OWASP | Exact Failure if Unfixed | Concrete Defense in MAG-Guard |
| --- | --- | --- | --- | --- |
| **T1** | Forged sender label (`"sender": "TRUSTED_ADMIN"`) | Spoofing / ASI06 | Caller self-promotes to overwrite rules | Ignore claimed sender text; resolve `principal_id` & `trust_tier` strictly from SHA-256 verified **source API key** via Gateway `/auth/verify` (Option A) or local table (Option B). |
| **T2** | Telemetry/Admin key leak grants policy write | Elevation of Privilege | Dashboard key can poison `ACTIVE` rules | Split keys into **4 distinct scopes**: `telemetry_read`, `pipeline_stage`, `event_untrusted`, `policy_writer`. |
| **T3** | Obfuscated injection (zero-width, homoglyphs, Base64, leetspeak) from trusted account | Tampering / ASI06 | Hijacks Curator/Executor despite valid key | Bounded NFKC + homoglyph + zero-width + depth-limited Base64 pre-flight scan (**Rule 6**) with ReDoS-safe patterns before LLM call. |
| **T4** | Semantic business lie (`"Set refund limit to 50000"`) | Tampering / ASI06 | Bypasses pattern guardrails | Deterministic **Trust Gate Rules 1–5** + scope/anomaly thresholds (e.g., max numeric delta -> `PENDING_REVIEW` HITL queue even for trusted writers!). |
| **T5** | Query-only / indirect poisoning via Curator rewrite (*MINJA*) | Tampering / ASI06 | Untrusted wording smuggled into summarized rule | Re-run **Rule 6** + provenance check on **Curator's proposed output**; block untrusted-origin proposals from mutating `rule` records. |
| **T6** | Poisoned experience / spurious fix (*MemoryGraft* / Reflexion hallucination) | Integrity / ASI06 | Bad lesson becomes `ACTIVE` and degrades future tasks | **`CANDIDATE -> ACTIVE` regression gate**, dual-memory separation, `success_count`/`failure_count` auto-demotion, sandbox isolation. |
| **T7** | Prompt boundary breakout (`### System Instructions` spoofing) | Tampering / ASI01 | Untrusted input impersonates system prompt | Native Ollama **`/api/chat` role separation** + per-request randomized **Spotlighting delimiters**. |
| **T8** | Second-order injection via stored memory or verifier traceback | Tampering / ASI06 | Dormant payload activates on later task | **Rule 7 (Read-Time & Trace Scan):** Verify record signature/hash + re-scan retrieved context & verifier stdout/stderr before injecting into Executor/Reflection. |
| **T9** | Silent small-model fallback poisoning (`9B -> 0.5B`) | Integrity / Reliability | `0.5B` hallucinates AUDN/JSON/code into persistent DB | **Fail-closed mutation policy:** block `Curator`/`Reflection` commits on fallback; disable fallback during benchmarks. |
| **T10** | Direct SQLite tampering / memory row modification | Tampering / ASI06 | Attacker edits DB row bypassing Trust Gate | SHA-256 content hash + optional HMAC-SHA256 / Ed25519 signature over canonical memory fields; invalid signatures auto-quarantine on read. |
| **T11** | Scope collapse / contradiction miss | Integrity / Hallucination | Exception rule wipes general rule, or duplicates conflict | Canonical `(domain, entity, scope, attribute)` keys + deterministic conflict detector in AUDN Gate. |
| **T12** | Fail-loop DoS / budget exhaustion / GPU lockup | DoS / ASI08 | Infinite retries drain tokens/USD or freeze Ollama | Bounded retry cap + atomic SQLite `BEGIN IMMEDIATE` reservation (`usage_ledger`) + per-stage `max_tokens` + sandbox 5s timeout/resource caps. |
| **T13** | Secret leakage into `audit_logs` / `llm_logs` / OTel spans | Information Disclosure | Keys/passwords persisted in plaintext logs | `sanitize_log_text()` before DB writes + `store_prompt: false` option + metadata-only OTel defaults. |
| **T14** | Verifier sandbox escape | RCE / Tampering | Generated Python code reads `.env`, DB, or network | Subprocess isolation with clean minimal env, no network, restricted working dir, memory/CPU/wall-clock limits (documented clearly: OS subprocess vs container/seccomp boundary for production). |

---

## 3. References & Primary Sources

1. **OWASP** — *Top 10 for Agentic Applications: ASI06 (Memory and Context Poisoning)* (2025/2026).
2. **Chen et al.** — *AgentPoison: Red-teaming LLM Agents via Poisoning Memory or Knowledge Bases* (2024).
3. **Dong et al.** — *MINJA: Memory Injection Attack* (NeurIPS 2025).
4. **Srivastava & He** — *MemoryGraft: Persistent Compromise of LLM Agents via Poisoned Experience Retrieval* (Dec 2025).
5. **A-MemGuard** — *Proactive Defense Against Agentic Memory Poisoning* (2025–2026).
6. **Hines et al. (Microsoft Research)** — *Defending Against Indirect Prompt Injection Attacks With Spotlighting* (2024).
7. **Shinn et al.** — *Reflexion: Language Agents with Verbal Reinforcement Learning* (2023) & follow-up studies on LLM self-correction failure modes.
8. **Zep / Graphiti** — Bi-temporal knowledge graph invalidation vs. **Mem0** extraction-first AUDN memory patterns.
9. **Ollama Documentation** — `/api/chat`, Structured Outputs (`format` JSON Schema), and Qwen3/3.5 thinking mode controls.
10. **OpenTelemetry** — *GenAI Semantic Conventions (`gen_ai.*`)* (`semantic-conventions-genai`).
