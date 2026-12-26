# Member A Phased Implementation Plan (`implementationA.md`)

**Owner:** Member A  
**Companion Spec:** [memberA.md](memberA.md)  
**Shared Contracts:** [src/schemas.py](src/schemas.py) · [src/interfaces.py](src/interfaces.py) · [src/llm_client.py](src/llm_client.py) · [src/memory_store.py](src/memory_store.py) · [src/curator.py](src/curator.py)

This document breaks down all of Member A's deliverables into sequential, verifiable phases so each stage can be built, tested offline, and handed off cleanly to Member B (`src/baseline.py`, `evaluation/`, `app.py`).

---

## Phase Overview

| Phase | Goal | Deliverables | Exit Gate |
|---|---|---|---|
| **Phase 0** | Pre-flight environment & contract sync | `.venv`, `.env` (`qwen3.5:4b`), shared `verifier_spec` contract | `pytest tests/test_memory_and_curator.py -v` green |
| **Phase 1** | Runtime settings & Task Executor | `src/config.py`, `src/executor.py` | Shared `EXECUTOR_SYSTEM` ready; `ACTIVE`-only retrieval verified |
| **Phase 2** | Isolated 5 s deterministic sandbox | `src/sandbox.py`, `tests/test_sandbox.py` | Python/JSON/SQL tests, timeouts, and zero-leakage assertions pass |
| **Phase 3** | Procedural Reflection & LangGraph workflow | `src/reflector.py`, `src/graph.py`, `tests/test_graph_offline.py` | Full offline graph (`CANDIDATE -> ACTIVE / REJECTED`) passes `pytest` |
| **Phase 4** | Live Ollama integration & Member B wiring | `data/replay_cache.json` (`qwen3.5:4b`), integration with `baseline.py` & `app.py` | Live + Replay runs work end-to-end with `RunResult` |
| **Phase 5** | Benchmark hardening, stress test & viva prep | Latency/retry tuning, 20-scenario verification, Windows check | Full suite + live demo green |

---

## Phase 0: Environment & Contract Pre-Flight
**Objective:** Ensure local dependencies, local 4B model settings, and team contracts match before writing code.

- **Tasks:**
  1. Confirm `.venv` matches `requirements.txt` (UTF-8) and `pytest tests/test_memory_and_curator.py -v` passes.
  2. Confirm local `.env` sets `MODEL_NAME=qwen3.5:4b` (leaving `.env.example` at `qwen3.5:9B` for Member B).
  3. Lock two shared interface details with Member B:
     - `MAX_RETRIES=3` in `.env` means **3 total execution attempts** (`1` initial + `2` retries, per ADR-008).
     - Exact `verifier_spec` dictionary keys for `python` (`func_name`, `tests`), `json` (`schema`, `assertions`), and `sql` (`setup_sql`, `expected_rows`, `ordered`, `read_only`).
- **Exit Gate:** Existing Member B tests pass cleanly; `verifier_spec` shape is agreed.

---

## Phase 1: Foundation & Task Executor (`src/config.py`, `src/executor.py`)
**Objective:** Centralize configuration and build the Task Executor Agent so Member B can reuse `EXECUTOR_SYSTEM` in `src/baseline.py`.

- **Files to create:**
  - `src/config.py`
  - `src/executor.py`
- **Tasks:**
  1. **`src/config.py`:** Implement `Settings` dataclass + `load_settings()` loading `.env` via `python-dotenv` (model, Ollama host, `think=False`, temperature, seed, `num_ctx`, `num_predict`, timeouts, `max_retries=3`, `sandbox_timeout_s=5.0`, DB & replay cache paths).
  2. **`src/executor.py`:**
     - Define and export `EXECUTOR_SYSTEM` (single shared prompt template for both MAG-Guard and `src/baseline.py`).
     - Implement `TaskExecutor(store: MemoryStoreInterface, llm: LLMClient)`:
       - Retrieve rules strictly via `store.get_active_memories(query=task_prompt, limit=12)`.
       - Retrieve procedural lessons via `store.get_active_lessons(query=task_prompt, include_ids=candidate_lesson_ids, limit=5)`.
       - Format context cleanly (including `topic`, `scope`, `content` for rules and `trigger_condition -> verified_fix` for lessons) and invoke `llm.chat_code(..., task_type=task_type, func_name=func_name, tag="executor")`.
       - Return `(candidate_output, retrieved_memory_ids, retrieved_lesson_ids)`.
- **Exit Gate:**
  - Mock-LLM unit check confirms `TaskExecutor` ignores `QUARANTINED`/`SUPERSEDED`/`UNTRUSTED_EXTERNAL` records and passes `func_name` cleanly to `LLMClient.chat_code()`.

---

## Phase 2: Deterministic Verifier Sandbox (`src/sandbox.py`, `tests/test_sandbox.py`)
**Objective:** Build cross-platform isolated verification for Python, JSON, and SQL tasks without LLM subjectivity or answer leakage.

- **Files to create:**
  - `src/sandbox.py`
  - `tests/test_sandbox.py`
- **Tasks:**
  1. **`python` mode:**
     - Write `candidate.py`, `calls.json`, and `harness.py` inside `tempfile.TemporaryDirectory()`.
     - Run `[sys.executable, "-I", "harness.py"]` with stripped `env`, `stdin=subprocess.DEVNULL`, `timeout=timeout_s` (`5.0s`), and POSIX `RLIMIT_CPU` cap (plus Windows child termination on timeout).
     - Compare outputs via recursive `_matches()` using `math.isclose(..., rel_tol=1e-9, abs_tol=1e-6)` and strict bool/int differentiation.
  2. **`json` mode:**
     - Parse output with `json.loads`, validate against `verifier_spec["schema"]` using `jsonschema`, and evaluate optional policy predicates (`assertions`).
  3. **`sql` mode:**
     - Create an ephemeral `sqlite3` DB inside `TemporaryDirectory()`, run `verifier_spec["setup_sql"]`, enforce read-only SQL when `read_only=True`, and verify result rows against `verifier_spec["expected_rows"]`.
  4. **Anti-leakage rule:** Return `VerificationResult(passed, exit_code, timed_out, error_summary, details)` showing actual return values or exceptions—**never** ground-truth expected values.
- **Exit Gate:**
  - `.venv/bin/python -m pytest tests/test_sandbox.py -v` passes all Python, JSON, SQL, infinite-loop timeout, missing-function, syntax-error, and no-leakage assertions.

---

## Phase 3: Procedural Reflection & LangGraph Loop (`src/reflector.py`, `src/graph.py`, `tests/test_graph_offline.py`)
**Objective:** Close the `verify -> reflect -> retry -> promote/reject` loop in LangGraph using pure-Python control flow.

- **Files to create:**
  - `src/reflector.py`
  - `src/graph.py`
  - `tests/test_graph_offline.py`
- **Tasks:**
  1. **`src/reflector.py`:**
     - Write `REFLECTION_SYSTEM` instructing the LLM to extract a general `ProceduralLesson` (`topic`, `trigger_condition`, `root_cause`, `verified_fix`) without naming the failed function or hardcoded expected values.
     - Persist via `store.add_candidate_lesson(lesson, session_id=session_id, event_id=event_id)` (`status='CANDIDATE'`).
     - Gracefully skip adding a lesson on `(LLMParseError, ConnectionError, TimeoutError, OSError)` while **re-raising `ReplayCacheMissError`**.
  2. **`src/graph.py`:**
     - Construct `StateGraph(AgentState)` with nodes: `curate` (if event present) -> `retrieve` -> `execute` -> `verify` -> conditional edge:
       - Pass -> `finalize_pass` (promote `candidate_lesson_ids` to `ACTIVE`, increment `success_count` on retrieved active lessons).
       - Fail & `attempts < max_retries` -> `reflect` -> loop back to `retrieve`.
       - Fail & `attempts >= max_retries` -> `finalize_fail` (mark `candidate_lesson_ids` `REJECTED`, increment `failure_count` on retrieved active lessons).
     - Implement `run_mag_guard(...) -> RunResult` returning `RunResult` with accurate `attempts_used`, `first_attempt_passed`, `attempts` (`AttemptRecord` including `lesson_id` and final `lesson_status`), `latency_s`, and retrieved IDs.
  3. **`tests/test_graph_offline.py`:**
     - Test with `LLMClient(mock_fn=...)` and temp SQLite DB:
       - Poisoning attempt (`UNTRUSTED_EXTERNAL`) is quarantined and Executor succeeds on trusted policy.
       - Temporal update (`v1 -> v2`) supersedes old rule and Executor passes on attempt 1.
       - Attempt 1 failure triggers Reflection (`CANDIDATE`), attempt 2 pass promotes lesson (`ACTIVE`), and Session B retrieves it.
       - Exhausted attempts (`3/3`) mark `CANDIDATE` lessons `REJECTED`.
- **Exit Gate:**
  - `.venv/bin/python -m pytest tests/ -v` passes 100% offline.

---

## Phase 4: Live Ollama (`qwen3.5:4b`) Verification & Member B Integration
**Objective:** Verify real local LLM behavior, populate deterministic replay caches, and integrate smoothly with Member B's downstream modules.

- **Tasks:**
  1. Warm up `qwen3.5:4b` via Ollama (`think=False`, `temperature=0.0`, `seed=42`) and run end-to-end smoke scripts covering temporal updates, scope exceptions (`default` + `vip`), poisoning spoofs, and Session A → B reflection across `python`, `json`, and `sql` tasks.
  2. Record deterministic runs into `data/replay_cache.json` (`mode="record"`) and confirm `mode="replay"` passes identically with Ollama stopped/unused.
  3. Coordinate handoff with Member B:
     - Confirm `src/baseline.py` imports `EXECUTOR_SYSTEM` from `src/executor.py` and `verify_candidate` from `src/sandbox.py`.
     - Confirm `evaluation/benchmark.py` and `app.py` consume `RunResult` and `AttemptRecord` cleanly.
- **Exit Gate:** Live and Replay flows run cleanly on `qwen3.5:4b` with zero unhandled parse/connection errors.

---

## Phase 5: Stress Testing, Tuning & Viva Readiness
**Objective:** Harden edge cases across the full 20-scenario suite and prepare technical defense.

- **Tasks:**
  1. Inspect per-stage latencies and token usage on `qwen3.5:4b`; tune `LLM_NUM_PREDICT` / `LLM_TIMEOUT_S` if any task approaches token truncation or timeouts.
  2. Verify cross-platform compatibility on Member B's Windows machine (confirm `langgraph` / `meteorjson` passes Windows Application Control).
  3. Run final pre-demo checks:
     ```bash
     .venv/bin/python -m pytest tests/ -v
     .venv/bin/python -m evaluation.benchmark --mode replay
     ```
  4. Prepare viva answers for: LangGraph node/edge determinism vs. LLM routing, subprocess isolation & zero-leakage error formatting, and `CANDIDATE -> ACTIVE` verification gating.
