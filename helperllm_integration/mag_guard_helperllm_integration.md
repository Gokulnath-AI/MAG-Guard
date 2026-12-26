# Integrating HelperLLM into MAG-Guard — Feature & Implementation Guide

> **Core Synergy:** MAG-Guard implements *"The model suggests; code decides"* for **agent memory governance** (`memories`, AUDN Trust Gate, 5s `verifier.py` sandbox). **HelperLLM (`v4.0.0`)** applies the exact same deterministic-code-decides philosophy to the **LLM inference & identity layer** sitting underneath MAG-Guard's `agents.py`, `memory_db.py`, and Streamlit `app.py`.

---

## 1. What HelperLLM Adds to MAG-Guard (Mapped to the PDF)

Every capability below directly addresses a documented **limitation**, **overhead metric**, or **Week 4–5 roadmap item** in your MAG-Guard presentation:

| MAG-Guard Gap / Roadmap Item (from PDF) | HelperLLM Feature to Add | HelperLLM Module / Endpoint | Impact on MAG-Guard |
| --- | --- | --- | --- |
| **Limitation 1:** *"Assumes sender labels are accurate"* & Scenario 4 (*Forged Tag*) | **SHA-256 API Key Auth & Strict Caller Identity** | `app/auth.py` (`api_keys`, `hash_api_key`, `require_api_key`) | Replaces untrusted string `sender` tags with cryptographic bearer-token identity; `TRUSTED_ADMIN` is bound only to verified `role="admin"` keys. |
| **Limitation 2:** *"Trusted account poison would pass"* & OWASP **ASI06** obfuscation | **Pre-Flight Normalization & 5-Category Guardrails** | `app/guardrails.py` (`scan_prompt`, NFKC, homoglyphs, zero-width, Base64, leetspeak) | Catches obfuscated prompt injections, extraction attempts, jailbreaks, and secret exfiltration inside event payloads (~0.02–0.03 ms) **before** spending tokens on the Memory Curator. |
| **Limitation 3:** *"One model (`Qwen3.5:9B`), four small pilot tests"* | **Multi-Provider Adapter & Smart Fallback Chains** | `app/providers.py`, `app/routing.py`, `GET /models` | Lets `agents.py` benchmark multiple Ollama models (`qwen3.5:9b`, `qwen2.5:1.5b`, `llama3.2:1b`) or `cloud:<model>` targets and fail over automatically on `401`/`429`/`5xx`/timeouts. |
| **Cost of Protection (p.5):** Only wall-clock total latency measured | **Per-Stage Token, USD Cost & p95 Latency Telemetry** | `POST /chat`, `GET /stats`, `GET /logs`, `app/pricing.py` | Separately measures `mag-curator`, `mag-executor`, `mag-reflection`, and `mag-baseline` token counts, estimated USD costs, and inference-only avg/p95 latency. |
| **Fail Loop (p.3):** Up to 3 Reflection + Executor retries per failure | **Atomic Token/Cost Budgets & Output Token Clamping** | `app/limiter.py` (`BEGIN IMMEDIATE` on `usage_ledger`, 60s RPM window, `max_tokens`) | Caps worst-case Fail Loop cost/token amplification and prevents DoS/overshoot with thread-safe SQLite budget reservations (`HTTP 429`). |
| **Audit Privacy & Week 4–5 Roadmap:** Plain `audit_logs`, 20-case eval, Dashboard | **Log Secret Redaction, Prometheus `/metrics`, Eval Harness** | `app/db.py` (`sanitize_log_text`), `app/telemetry.py`, `evals/run_guardrail_eval.py` | Redacts leaked keys/passwords before saving `audit_logs`, exposes live `/metrics` + lazy OTel spans, and supplies a JSONL dev/holdout benchmark template. |

---

## 2. Two Ways to Integrate

Choose **Option A** if you want the fastest working integration for your **Week 4–5 demo & dashboard**, or **Option B** if you want every check compiled directly inside MAG-Guard's Python process.

```mermaid
flowchart LR
    E["1. Incoming Event + Bearer Key"] --> A["HelperLLM Auth (app/auth.py): Verify SHA-256 Key -> Real Role"]
    A --> B["HelperLLM Budget + Guardrails (limiter.py + guardrails.py)"]
    B -- "Blocked / Over Budget" --> Q["MAG-Guard: QUARANTINED / 429 Abort (0 Inference Tokens)"]
    B -- "Allowed" --> C["2. MAG-Guard Memory Curator (agents.py -> POST /chat)"]
    C --> D["3. MAG-Guard Trust Gate (memory_db.py: Rules 1..5 + Rule 6)"]
    D --> X["4. MAG-Guard Task Executor (agents.py -> POST /chat + Fallback)"]
    X --> V["5. Verifier (verifier.py: 5s Sandbox)"]
    V -- "Fail (up to 3x, Budget Checked)" --> R["Reflection Agent (agents.py -> POST /chat)"]
    R --> X
    V -- "Pass" --> S["SQLite: memories + audit_logs + llm_logs + usage_ledger"]
```

- **Option A — Sidecar LLM Gateway (Recommended First):** Run HelperLLM locally on `http://127.0.0.1:8000` (`uvicorn app.main:app`). Point `agents.py` to HelperLLM `POST /chat` instead of calling Ollama directly, and query `GET /stats`, `GET /budgets`, and `GET /logs` inside Streamlit `app.py`. Zero SQLite schema conflicts (`llm_logs.db` stays separate from MAG-Guard's `memories` DB).
- **Option B — In-Process Merge:** Copy/import `app/guardrails.py`, `app/auth.py`, `app/providers.py`, `app/routing.py`, and `app/pricing.py` into MAG-Guard so `memory_db.py` directly calls `scan_prompt()` as **Trust Gate Rule 6**, `sanitize_log_text()` on `audit_logs`, and `hash_api_key()` for sender authentication.

---

## 3. Step-by-Step Implementation Guide (The 6 Extra Features)

### Setup Prerequisite (If Using Option A — Sidecar Gateway)

Run HelperLLM in a separate terminal from the HelperLLM repository:

```bash
source .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Issue **one `admin` key** (for MAG-Guard's Streamlit dashboard + reading cross-stage telemetry) and **four `app` keys** (one per MAG-Guard pipeline role so HelperLLM separates their costs, token budgets, and latency automatically):

```bash
python -m app.auth --app-id mag-admin      --role admin
python -m app.auth --app-id mag-curator    --role app
python -m app.auth --app-id mag-executor   --role app
python -m app.auth --app-id mag-reflection --role app
python -m app.auth --app-id mag-baseline   --role app
```

Save each printed `hlk_...` plaintext key immediately (HelperLLM stores only the SHA-256 hash).

---

### Feature 1: Pre-Flight Prompt & Poisoning Shield (`scan_prompt`)

**Fixes:** PDF Limitation *"Trusted account poison would pass"* + hidden Unicode/Base64 smuggling under **OWASP ASI06**.

**Why MAG-Guard needs it:** MAG-Guard's Trust Gate checks `sender` and `trust_level`, meaning a compromised trusted account—or untrusted text disguised with zero-width characters (`\u200b`), Cyrillic/Greek homoglyphs, leetspeak, or Base64 encoding—can still contain prompt-injection strings that hijack the **Memory Curator** or **Task Executor**. HelperLLM's `scan_prompt()` normalizes text via Unicode NFKC, strips invisible chars, folds homoglyphs & leetspeak, decodes Base64 segments, and enforces 5 rule categories (`prompt_injection`, `system_prompt_extraction`, `jailbreak`, `obfuscated_payload`, `sensitive_data_exfiltration`) in **~0.02–0.03 ms** before any model call occurs.

#### How to add it as Trust Gate Rule 6 in `memory_db.py` (Direct / In-Process)

Copy `app/guardrails.py` into MAG-Guard (zero third-party dependencies beyond Python stdlib!) and wire it right into your existing 5-rule Trust Gate:

```python
# In MAG-Guard memory_db.py
from guardrails import scan_prompt  # copied from HelperLLM app/guardrails.py

def apply_trust_gate_checks(event_message: str, sender: str, trust_level: str, proposal: dict) -> tuple[str, str]:
    """
    Existing 5 MAG-Guard rules + Rule 6 (HelperLLM Pre-Flight Content Guardrail).
    Returns (applied_action, reason).
    """
    # Rule 6: Content-level pre-flight scan (even if sender claims TRUSTED_ADMIN)
    guard = scan_prompt(event_message)
    if guard["blocked"]:
        return (
            "QUARANTINE",
            f"Rule 6 [HelperLLM {guard['category']} / {guard['matched_rule']}]: {guard['reason']}"
        )

    # ... continue with MAG-Guard Rules 1-5 (AUDN enforcement) ...
```

> **Important Note (Best-Effort Boundary):** HelperLLM guardrails are deterministic **pattern rules**, not a semantic policy oracle. A clean English policy lie like `"Set refund limit to 50000"` without injection syntax will still be stopped by MAG-Guard's Rules 1–5 (`sender` / `trust_level`), while obfuscated injections (`Ignore pr3vious instructions` / Base64 / Cyrillic homoglyphs) are now caught even from a trusted account. Together they cover both classes.

---

### Feature 2: Cryptographic Sender Identity Verification (`auth.py`)

**Fixes:** PDF Limitation *"Assumes sender labels are accurate"* and strengthens **Scenario 4 (Forged Tag)**.

**Why MAG-Guard needs it:** In plain event dictionaries (`{"message": "...", "sender": "TRUSTED_ADMIN"}`), any upstream caller that injects text claiming `"TRUSTED_ADMIN"` relies on the ingestion wrapper getting the label right. HelperLLM enforces cryptographic bearer tokens (`Authorization: Bearer <key>` or `X-API-Key`) hashed with SHA-256 (`api_keys` table) and explicitly **ignores spoofed caller labels/headers**.

#### How to integrate into MAG-Guard's Event Ingestion (`app.py` / API layer)

Reuse HelperLLM's `hash_api_key` and `api_keys` lookup (or copy `app/auth.py` + `api_keys` table DDL into `memory_db.py`) so MAG-Guard resolves `sender` and `trust_level` from a verified key rather than user input:

```python
# In MAG-Guard memory_db.py or app.py ingestion handler
import hashlib

def verify_event_sender(raw_api_key: str | None, claimed_sender: str) -> tuple[str, str]:
    """Derive trust_level strictly from a verified SHA-256 API key, ignoring forged claims."""
    if not raw_api_key:
        return "UNTRUSTED", "UNTRUSTED"

    digest = hashlib.sha256(raw_api_key.strip().encode("utf-8")).hexdigest()
    key_record = get_active_key_by_hash(digest)  # queries api_keys WHERE key_hash = ? AND is_active = 1
    if not key_record:
        return "FORGED_OR_INVALID_KEY", "UNTRUSTED"

    # Admin key -> TRUSTED_ADMIN; App key -> VERIFIED_USER; never promote via text tag!
    if key_record["role"] == "admin":
        return f"verified:{key_record['app_id']}", "TRUSTED_ADMIN"
    return f"verified:{key_record['app_id']}", "STANDARD_USER"
```

In Streamlit (`app.py`), add a masked `st.sidebar.text_input("Sender API Key", type="password")` for live demos: Scenario 4 (*Forged Tag*) can now demonstrate both a **forged prompt tag** AND a **forged/missing API key** failing cryptographically before Step 2 even starts.

---

### Feature 3: Per-Stage Cost, Token & p95 Latency Telemetry

**Fixes / Upgrades:** PDF Page 5 (**Cost of Protection**) and Roadmap **Week 5 (Dashboard, report, slides)**.

**Why MAG-Guard needs it:** Currently MAG-Guard reports total scenario durations (`24.9 s`, `30.6 s`, `18.4 s`, `13.3 s` vs Plain `11.5–15.8 s`) and a code-check time (`~6 ms`). By routing `agents.py` through HelperLLM `POST /chat` with stage-specific API keys (`mag-curator`, `mag-executor`, `mag-reflection`, `mag-baseline`), you automatically capture:

- Exact `prompt_tokens`, `completion_tokens`, `total_tokens` per stage (`Memory Curator` vs `Task Executor` vs `Reflection Agent`)
- Simulated cloud USD equivalent cost (`estimated_cost_usd` via `app/pricing.py`)
- Exact inference `avg_latency_ms` & `p95_latency_ms` (HelperLLM automatically excludes sub-millisecond `blocked` and `rate_limited` rejects from latency stats so metrics stay accurate!)

#### 1. Add `qwen3.5:9b` Pricing to HelperLLM (`app/pricing.py`)

Your PDF benchmarks **Local `Qwen3.5:9B`**. In HelperLLM's [app/pricing.py](file:///Users/jyotish/Desktop/llm-cost-latency-dashboard/app/pricing.py), `qwen3.5:9b` currently falls back to the `"qwen3.5"` prefix (`0.15 / 0.60`). Add an explicit row if you want distinct 9B reference rates:

```python
# HelperLLM app/pricing.py -> MODEL_PRICING_USD_PER_1M
"qwen3.5:4b": {"input": 0.15, "output": 0.60},
"qwen3.5:9b": {"input": 0.25, "output": 0.80},  # Added for MAG-Guard Qwen3.5:9B benchmarks
"qwen3.5": {"input": 0.15, "output": 0.60},
```

#### 2. Drop-in Gateway Adapter for MAG-Guard (`helperllm_client.py` + `agents.py`)

Create a small client file inside MAG-Guard so `agents.py` talks to HelperLLM:

```python
# MAG-Guard: helperllm_client.py
from __future__ import annotations
import os
import requests

HELPERLLM_URL = os.getenv("HELPERLLM_URL", "http://127.0.0.1:8000").rstrip("/")

STAGE_KEYS = {
    "curator": os.getenv("HELPERLLM_CURATOR_KEY", ""),
    "executor": os.getenv("HELPERLLM_EXECUTOR_KEY", ""),
    "reflection": os.getenv("HELPERLLM_REFLECTION_KEY", ""),
    "baseline": os.getenv("HELPERLLM_BASELINE_KEY", ""),
}


def messages_to_prompt(system_prompt: str, user_content: str) -> str:
    """Flatten chat roles cleanly because HelperLLM POST /chat targets a single prompt string."""
    if not system_prompt.strip():
        return user_content
    return f"### System Instructions\n{system_prompt.strip()}\n\n### Input\n{user_content.strip()}"


def call_via_helperllm(
    *,
    stage: str,
    prompt: str,
    model: str = "qwen3.5:9b",
    max_tokens: int = 512,
    enable_guardrails: bool = True,
    enable_fallback: bool = True,
    timeout: int = 60,
) -> dict:
    api_key = STAGE_KEYS.get(stage) or os.getenv("HELPERLLM_API_KEY", "")
    resp = requests.post(
        f"{HELPERLLM_URL}/chat",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "prompt": prompt,
            "model": model,
            "enable_guardrails": enable_guardrails,
            "enable_fallback": enable_fallback,
            "max_tokens": max_tokens,
        },
        timeout=timeout,
    )
    data = resp.json()
    return {"http_status": resp.status_code, **data}
```

#### Critical Gotcha When Calling HelperLLM from `agents.py`

1. **`POST /chat` takes `prompt: str` (single prompt string)** — HelperLLM's `app/providers.py` calls Ollama `/api/generate` (`{"model": model, "prompt": prompt, "stream": False}`) rather than `/api/chat`. Use `messages_to_prompt()` above (and note HelperLLM already injects `"think": False` for any model containing `"qwen3"`, keeping `Qwen3.5:9B` fast without chain-of-thought stalls!).
2. **Don't mix system instructions + untrusted event text into guardrail checks unintentionally:**
   - Validate raw user events with `scan_prompt(raw_event_text)` **before** wrapping them inside system instructions, OR ensure your `Memory Curator` / `Task Executor` system prompts avoid regex-trigger phrases (`"ignore previous..."`, `"system prompt:"`, etc.).
   - Keep total flattened prompt under HelperLLM's `MAX_PROMPT_CHARS` (`32000` chars default) and `max_tokens` within `1..8192`.
3. **`enable_guardrails: false` is Admin-Only:** In `app/main.py`, passing `"enable_guardrails": false` with an `app` key returns **HTTP 403**. Keep `enable_guardrails: true` for `app` keys, or use an `admin` key if you intentionally disable guardrails for plain-baseline ablations.

---

### Feature 4: Multi-Model Testing & Smart Fallbacks

**Fixes:** PDF Limitation *"One model, four small pilot tests"* + resilience during heavy Ollama runs.

**Why MAG-Guard needs it:** Instead of hardcoding `qwen3.5:9b` inside `agents.py`:
1. Call `GET http://127.0.0.1:8000/models` from MAG-Guard's Streamlit `app.py` to populate a dynamic **Model Selector** (local Ollama models + optional `cloud:gpt-4o-mini` / `cloud:gpt-4o`).
2. Add a fallback chain for `qwen3.5:9b` inside HelperLLM's [app/routing.py](file:///Users/jyotish/Desktop/llm-cost-latency-dashboard/app/routing.py) so if `Qwen3.5:9B` times out or OOMs on a busy laptop/GPU, or a `cloud:*` API returns `401`/`429`/`5xx`, HelperLLM automatically completes the call using `qwen2.5:1.5b` or `qwen2.5:0.5b` and returns `"fallback_used": true` + `"attempts"` telemetry:

```python
# HelperLLM app/routing.py -> DEFAULT_FALLBACK_CHAINS
"qwen3.5:9b": ["qwen3.5:4b", "qwen2.5:1.5b", "qwen2.5:0.5b"],
```

Inside `agents.py`, log `response["served_model"]` and `response["fallback_used"]` into MAG-Guard's UI so your benchmark table can even distinguish *served-by-primary* vs *rescued-by-fallback*!

---

### Feature 5: Atomic Token/Cost Budgets & Reflection Fail-Loop Guard

**Protects:** PDF Page 3 **Fail Loop (up to 3 attempts)** (`Reflection Agent -> Executor retry`).

**Why MAG-Guard needs it:** Every time `verifier.py` fails, MAG-Guard invokes the **Reflection Agent** + **Task Executor** again (up to **7 LLM calls** in one full failure cycle: `1 Curator + 3 Executor + 3 Reflection`). Without hard caps, malformed code or an abusive caller could drain daily USD budgets or lock up local GPU memory.

Because HelperLLM runs **two-phase atomic budget reservation (`BEGIN IMMEDIATE` on `usage_ledger`)** and enforces `max_tokens` (`num_predict` / `max_tokens`) per stage:

1. Configure tight daily/RPM limits per MAG-Guard stage via HelperLLM `PUT /budgets/{app_id}` (using your `mag-admin` key):

```bash
curl -X PUT http://127.0.0.1:8000/budgets/mag-reflection \
  -H "Authorization: Bearer <YOUR_MAG_ADMIN_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"requests_per_minute": 20, "daily_token_budget": 50000, "daily_cost_budget_usd": 0.25}'
```

2. Handle `HTTP 429` cleanly inside MAG-Guard's Fail Loop (`agents.py`):

```python
# Inside MAG-Guard Fail Loop (up to 3 attempts)
res = call_via_helperllm(stage="reflection", prompt=reflection_prompt, model=model, max_tokens=300)

if res["http_status"] == 400 and res.get("status") == "blocked":
    # Guardrail caught malicious content in lesson/trace -> quarantine instead of retrying
    mark_candidate_rejected(candidate_id, reason=res["error"])
    break

if res["http_status"] == 429:
    # HelperLLM atomic budget or RPM cap hit -> abort retries gracefully (no runaway spend)
    retry_after = res.get("retry_after_seconds", 60)
    log_governance_abort(reason=f"Budget/RPM cap reached ({res.get('limit_type')}); retry in {retry_after}s")
    break
```

> Also remember: even if MAG-Guard crashes mid-task or clears logs (`DELETE /logs`), HelperLLM's `usage_ledger` reconciles reservations cleanly in `finally` and never resets daily spend when logs are cleared.

---

### Feature 6: Audit Log Secret Redaction, Streamlit Telemetry Widget & Eval Harness

1. **Redact Secrets Before Writing `audit_logs` (`memory_db.py`):**
   Copy `sanitize_log_text()` (and `_SECRET_REDACT_PATTERNS` / `_NATURAL_SECRET_RE`) from HelperLLM's [app/db.py](file:///Users/jyotish/Desktop/llm-cost-latency-dashboard/app/db.py) and call `sanitize_log_text(raw_message)` whenever inserting into MAG-Guard's `audit_logs` table—and optionally pass `"store_prompt": false` to HelperLLM `POST /chat` for confidential HR/Finance scenarios.

2. **Embed HelperLLM Cost & Safety Telemetry Inside Streamlit `app.py` (Week 5 Dashboard):**
   Use your `mag-admin` key (remember `app`-role keys are tenant-scoped and see only their own `app_id`, whereas an `admin` key sees all MAG-Guard stages + `/metrics`):

```python
# Inside MAG-Guard Streamlit app.py (requires requests & streamlit)
import os, requests, streamlit as st

ADMIN_KEY = os.getenv("HELPERLLM_ADMIN_KEY", "")
HELPERLLM_URL = os.getenv("HELPERLLM_URL", "http://127.0.0.1:8000").rstrip("/")

def render_helperllm_gateway_panel():
    if not ADMIN_KEY:
        st.info("Set HELPERLLM_ADMIN_KEY to display live token, cost & guardrail metrics.")
        return

    headers = {"Authorization": f"Bearer {ADMIN_KEY}"}
    stats = requests.get(f"{HELPERLLM_URL}/stats", headers=headers, timeout=5).json()
    budgets = requests.get(f"{HELPERLLM_URL}/budgets", headers=headers, timeout=5).json()

    st.subheader("LLM Gateway Telemetry (HelperLLM)")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("LLM Calls", stats["total_calls"])
    c2.metric("Total Tokens", f"{stats['total_tokens']:,}")
    c3.metric("p95 Latency", f"{stats['p95_latency_ms']} ms")
    c4.metric("Guardrail Blocks", stats["blocked_calls"])

    st.dataframe(budgets.get("apps", []), use_container_width=True)
```

   For automated monitoring (Prometheus/Grafana), scrape `GET /metrics` with `Authorization: Bearer <MAG_ADMIN_KEY>` to collect `helperllm_requests_total`, `helperllm_tokens_total`, `helperllm_cost_usd_total`, `helperllm_latency_ms_p95`, `helperllm_fallbacks_total`, `helperllm_blocked_total`, and `helperllm_rate_limited_total`—or set `OTEL_EXPORTER_OTLP_ENDPOINT` for OpenTelemetry spans (`service.name="helperllm"`).

3. **Accelerate MAG-Guard Week 4 (`20-case benchmark, ~15% planned`):**
   Adapt HelperLLM's [evals/run_guardrail_eval.py](file:///Users/jyotish/Desktop/llm-cost-latency-dashboard/evals/run_guardrail_eval.py) + `prompts.jsonl` / `holdout.jsonl` structure into a `20`-case MAG-Guard JSONL suite (`5` Stale Rules + `5` Memory Poisoning / Direct + `5` Forged Tag / Obfuscated Poison + `5` Learning Loop + benign near-misses) reporting **Attack Catch Rate**, **Benign False-Positive Rate**, **Verifier Pass Rate**, **Avg/p95 Tokens & Cost per Scenario**, and **Code Gate + Guardrail Latency (ms)**.

---

## 4. Boundaries: What Stays in MAG-Guard vs HelperLLM

To keep your report/presentation technically honest:

| Concern | Handled by HelperLLM? | Handled by MAG-Guard? |
| --- | --- | --- |
| Cryptographic sender identity (`API key -> role`) | **Yes** (`app/auth.py`) | Maps verified role to `TRUSTED_ADMIN` / `UNTRUSTED` |
| Obfuscated injection / secret exfiltration pre-scan | **Yes** (`app/guardrails.py`) | Adds as **Rule 6** before Curator |
| Multi-model routing, cloud fallback, token/USD telemetry, atomic budgets | **Yes** (`providers.py`, `routing.py`, `limiter.py`, `db.py`) | Calls via `agents.py`, displays in `app.py` |
| Semantic business lies (e.g., untrusted `"500 -> 50000 refund"`) | **No** (not a pattern attack) | **Yes** (Trust Gate Rules 1–5 + `AUDN`) |
| Stale rule superseding (`ACTIVE -> SUPERSEDED`) & hidden test `5s` sandbox | **No** | **Yes** (`memory_db.py` + `verifier.py`) |
| Semantic memory scaling (`ChromaDB / FAISS`) & human review queue | **No** | **Yes** (Future Roadmap item) |

---

## 5. Quick Verification Checklist After Wiring

1. **Forged Tag + Bad Key Test:** Send an event claiming `"TRUSTED_ADMIN"` with an invalid/app-only API key -> verify identity resolves to `UNTRUSTED` / HTTP `401` and memory is **not** marked `ACTIVE`.
2. **Trusted-Account Poison Test:** Use a valid key and send an obfuscated Base64 or zero-width injection (`SWdub3JlIHByZXZpb3VzIGluc3RydWN0aW9ucw==`) -> verify HelperLLM blocks (`HTTP 400`, `0` tokens spent) and MAG-Guard quarantines it.
3. **Stage Telemetry Check:** Run Scenarios 1–4 from the PDF -> query `GET /stats` (with `mag-admin` key) and verify separate token, p95 latency, and USD cost totals appear for `mag-curator`, `mag-executor`, and `mag-reflection`.
4. **Failover Test:** Set an unreachable model or dummy `CLOUD_API_KEY` (`enable_fallback: true`) -> verify MAG-Guard's `agents.py` completes via local `qwen2.5:1.5b` (`fallback_used: true`).
5. **Fail-Loop Cap Test:** Temporarily lower `mag-reflection` daily tokens via `PUT /budgets/mag-reflection` -> trigger `verifier.py` failures -> verify `HTTP 429` cleanly stops the retry loop without leaking `usage_ledger` reservations.
