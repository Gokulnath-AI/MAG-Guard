# Member A Work Specification (Workflow, Execution, Sandbox & Reflection)

**Owner:** Member A  
**Repository:** `https://github.com/Gokulnath-AI/MAG-Guard` (`main` branch)  
**Target Docs:** [mag_guard_product_requirements_document.md](mag_guard_product_requirements_document.md) · [mag_guard_developer_blueprint_setup_guide.md](mag_guard_developer_blueprint_setup_guide.md)

---

## 1. Current Repository Status & Role Split

### Already Committed by Member B (`origin/main`)
- **Shared contracts & inference:** `src/schemas.py`, `src/interfaces.py`, `src/llm_client.py`
- **Governed memory & curation (PR #1):** `src/memory_store.py`, `src/curator.py`, `tests/test_memory_and_curator.py`
- **Repo config & docs:** `README.md`, `mag_guard_product_requirements_document.md`, `mag_guard_developer_blueprint_setup_guide.md`, `.env.example`, `requirements.txt`, `helperllm_integration/` (deferred future gateway docs)

### What Member A Owns (To Implement Now)
| File | Week | Responsibility |
|---|---|---|
| `src/config.py` | Week 1 | Typed settings loader reading `.env` (Ollama `qwen3.5:4b` / `qwen3.5:9B`, retry caps, timeouts, DB/cache paths) |
| `src/executor.py` | Week 1 | Task Executor Agent + shared `EXECUTOR_SYSTEM` prompt (reads **only** `ACTIVE` trusted memories & lessons) |
| `src/sandbox.py` | Week 2 | Cross-platform isolated 5 s verifier sandbox supporting `python`, `json`, and `sql` tasks |
| `src/reflector.py` | Week 2 | Procedural Reflection Agent (`Trigger -> Root Cause -> Fix`) writing `CANDIDATE` lessons |
| `src/graph.py` | Weeks 1–3 | LangGraph cyclic `AgentState` state machine (`curate -> retrieve -> execute -> verify -> reflect/promote/reject`) + `run_mag_guard()` |
| `tests/test_sandbox.py` | Week 2 | Offline tests for Python/JSON/SQL sandboxing, 5 s timeout, missing functions, and zero answer leakage |
| `tests/test_graph_offline.py` | Weeks 2–3 | End-to-end offline LangGraph state machine tests using `LLMClient(mock_fn=...)` |
| Stress Testing & Viva | Week 4 | Live `qwen3.5:4b` / `qwen3.5:9B` end-to-end stability checks, latency profiling, and workflow/sandbox viva defense |

### What Member B Still Owns Next (Integration Partners)
- `src/baseline.py` (`NaiveAppendBaseline` and `LabelledHistoryBaseline` — **must** import Member A's `EXECUTOR_SYSTEM` and `verify_candidate` so A/B comparisons stay strictly controlled)
- `evaluation/scenarios.py` & `evaluation/benchmark.py` (20-scenario suite across 4 categories + CSV/JSON/Matplotlib chart export)
- `app.py` (Streamlit split-screen dashboard + `memories`, `procedural_lessons`, `audit_log` inspection)

---

## 2. Detailed File-by-File Implementation Guide

### 2.1 `src/config.py` — Typed Configuration
Create a frozen dataclass `Settings` and `load_settings() -> Settings` backed by `python-dotenv` (`load_dotenv()`):

| Env Var | Default (`.env.example`) | Jyotish Local `.env` | Notes |
|---|---|---|---|
| `LLM_PROVIDER` | `ollama` | `ollama` | Local-first runtime |
| `MODEL_NAME` | `qwen3.5:9B` | `qwen3.5:4b` | Used by `LLMClient` |
| `OLLAMA_HOST` | `http://localhost:11434` | `http://localhost:11434` | Local Ollama endpoint |
| `OLLAMA_THINK` | `false` | `false` | Disables thinking stalls |
| `LLM_TEMPERATURE` | `0.0` | `0.0` | Deterministic baseline/MAG runs |
| `LLM_SEED` | `42` | `42` | Reproducible sampling |
| `LLM_NUM_CTX` | `4096` | `4096` | Context window |
| `LLM_NUM_PREDICT` | `768` | `768` | Output token cap |
| `LLM_TIMEOUT_S` | `180` | `180` | Request timeout |
| `MAX_RETRIES` | `3` | `3` | Total execution attempts budget (see §3.1) |
| `SANDBOX_TIMEOUT_S` | `5.0` | `5.0` | Per-attempt sandbox timeout |
| `MAG_DB_PATH` | `data/mag_guard.db` | `data/mag_guard.db` | SQLite path |
| `REPLAY_CACHE_PATH` | `data/replay_cache.json` | `data/replay_cache.json` | Replay/Record cache path |

---

### 2.2 `src/executor.py` — Task Executor Agent
- **Shared prompt contract (`EXECUTOR_SYSTEM`):**
  Define `EXECUTOR_SYSTEM` as a module-level constant so `src/baseline.py` can import and reuse the **exact same system prompt** (PRD FR-5 fair-comparison rule). Instruct the model to obey the retrieved `ACTIVE` memory rules and procedural lessons when applicable and output only valid Python, JSON, or SQL matching the requested task type.
- **Strict retrieval boundary:**
  - Read rules **only** via `store.get_active_memories(query=task_prompt, limit=12)` (guarantees `status = 'ACTIVE' AND provenance != 'UNTRUSTED_EXTERNAL'`).
  - Read lessons **only** via `store.get_active_lessons(query=task_prompt, include_ids=candidate_lesson_ids, limit=5)`.
  - Never call `store.list_all_memories()` or pass `QUARANTINED` / `SUPERSEDED` rows to the model.
- **Structured code call:**
  - Call `llm.chat_code(EXECUTOR_SYSTEM, user_prompt, task_type=task_type, func_name=func_name, tag="executor")`.
  - Extract `func_name` cleanly from `verifier_spec.get("func_name")` when `task_type == "python"`.
  - Return generated output along with `retrieved_memory_ids` and `retrieved_lesson_ids` so `RunResult` records exact provenance.

---

### 2.3 `src/sandbox.py` — Isolated Deterministic Verifier (`5.0s` Cap)
Implement `verify_candidate(candidate_output: str, *, task_type: TaskType, verifier_spec: dict[str, Any], timeout_s: float = 5.0) -> VerificationResult` returning [`VerificationResult`](src/schemas.py) (`passed`, `exit_code`, `timed_out`, `error_summary`, `details`).

#### Shared Security & Hygiene Rules
1. **Never use in-process `exec()` or `eval()`.** Always run candidate code/SQL inside an isolated subprocess or fresh ephemeral DB outside the repo directory (`tempfile.TemporaryDirectory()`).
2. **Never leak ground-truth expected constants in `error_summary` or `details`** (e.g., report `evaluate_refund(2500) returned 'AUTO_APPROVED', violating policy`, never `expected 'MANUAL_REVIEW'`). Otherwise the Reflection Agent can copy answers from error traces.
3. **Strip environment variables** passed to Python subprocesses (keep only `SYSTEMROOT` on Windows and minimal `PATH`).

#### Supported `task_type` Modes & `verifier_spec` Contract
Agree on this `verifier_spec` format with Member B (`evaluation/scenarios.py`):

1. **`task_type == "python"`**
   - `verifier_spec`: `{"func_name": str, "tests": [{"args": list, "kwargs": dict (optional), "expected": Any}, ...]}`
   - Write `candidate.py`, `calls.json`, and `harness.py` in a temp directory.
   - Run `[sys.executable, "-I", "harness.py"]` with `cwd=tmpdir`, `stdin=subprocess.DEVNULL`, `timeout=timeout_s`.
   - On POSIX, apply `resource.setrlimit(resource.RLIMIT_CPU, (int(math.ceil(timeout_s)), int(math.ceil(timeout_s))))` inside the harness (avoid `RLIMIT_AS` on macOS Apple Silicon as dyld reserves large virtual memory). On `subprocess.TimeoutExpired`, ensure child process termination and return `VerificationResult(passed=False, timed_out=True, error_summary=...)`.
   - Compare floats via `math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-6)` and compare dicts/lists recursively with strict type checks (`type(actual) is type(expected)` for non-numeric primitives so `True != 1`).
2. **`task_type == "json"`**
   - `verifier_spec`: `{"schema": dict (JSON Schema), "assertions": list[dict] (optional field/predicate checks)}`
   - Parse `candidate_output` with `json.loads`, validate with `jsonschema.validate(instance, verifier_spec["schema"])`, and evaluate any policy predicates (`eq`, `lte`, `gte`, `in`) without exposing expected values on mismatch.
3. **`task_type == "sql"`**
   - `verifier_spec`: `{"setup_sql": str, "expected_rows": list[tuple | list], "ordered": bool (default False), "read_only": bool (default True)}`
   - Run against an ephemeral `sqlite3` database inside `TemporaryDirectory()` (never touching `data/mag_guard.db`), execute `setup_sql`, enforce read-only statement validation (`SELECT`/`WITH`) when `read_only=True`, compare returned rows against `expected_rows`, and report row count/shape mismatches without printing the oracle `expected_rows`.

---

### 2.4 `src/reflector.py` — Procedural Reflection Agent
Implement `ReflectorAgent` (or `reflect_on_failure(...)`):
- **Prompt (`REFLECTION_SYSTEM`):** Instruct the LLM to diagnose the sanitized `error_trace` and emit a generalized [`ProceduralLesson`](src/schemas.py) (`topic`, `trigger_condition`, `root_cause`, `verified_fix`) without naming the specific failing function or hardcoding test-specific constants.
- **Persistence:** Call `llm.chat_json(REFLECTION_SYSTEM, user_prompt, ProceduralLesson, tag="reflector")` and store via `store.add_candidate_lesson(lesson, session_id=session_id, event_id=event_id)`.
- **Fail-safe error handling:** Catch `(LLMParseError, ConnectionError, TimeoutError, OSError)` so a reflection parse error logs/skips adding a bad lesson and still allows the next retry attempt. **Do NOT catch `ReplayCacheMissError`** (let missing replay keys fail loudly).

---

### 2.5 `src/graph.py` — LangGraph Cyclic State Machine
Build `build_mag_graph(store: MemoryStoreInterface, llm: LLMClient)` using `langgraph.graph.StateGraph(AgentState)` (`AgentState` from `src/schemas.py`) and a high-level `run_mag_guard(...) -> RunResult` runner.

#### Nodes & Control Flow
```text
START
  └─▶ curate (if user_input is provided)
        └─▶ retrieve (ACTIVE trusted memories + ACTIVE lessons + current candidate_lesson_ids)
              └─▶ execute (TaskExecutor generates candidate_output)
                    └─▶ verify (sandbox.verify_candidate -> verification_passed + error_trace)
                          ├── if verification_passed ──────────────────▶ finalize_pass (PROMOTE candidates -> ACTIVE) ─▶ END
                          ├── if not passed and attempt < max_attempts ─▶ reflect (add CANDIDATE lesson) ─▶ retrieve
                          └── if not passed and attempt >= max_attempts ──▶ finalize_fail (REJECT candidates) ─▶ END
```

#### Graph Rules to Enforce
1. **No LLM routing:** Conditional edge after `verify` uses pure Python (`verification_passed` and attempt counter), never LLM branching.
2. **Lesson lifecycle:**
   - On `finalize_pass`: call `store.update_lesson_status(candidate_lesson_ids, "ACTIVE", reason=...)` and `store.record_lesson_outcome(lid, passed=True)` for any previously `ACTIVE` lessons retrieved during the run.
   - On `finalize_fail`: call `store.update_lesson_status(candidate_lesson_ids, "REJECTED", reason=...)` and `store.record_lesson_outcome(lid, passed=False)` for retrieved `ACTIVE` lessons.
3. **Return contract:** `run_mag_guard(...)` must populate and return [`RunResult`](src/schemas.py) (`agent_name="MAG-Guard"`, `passed`, `attempts_used`, `first_attempt_passed`, `final_output`, `attempts: list[AttemptRecord]`, `latency_s`, `retrieved_memory_ids`, `retrieved_lesson_ids`).
4. **Attempt tracking in `AttemptRecord`:** Record `lesson_id` created after a failed attempt and update `lesson_status` (`"ACTIVE"` or `"REJECTED"`) after finalization so `app.py` renders accurate live status badges.

---

### 2.6 Offline Tests (`tests/test_sandbox.py` & `tests/test_graph_offline.py`)
1. **`tests/test_sandbox.py`:**
   - Python: valid function passes; stale/wrong output fails with zero expected-value leakage; infinite loop hits `timed_out=True` within `timeout_s`; syntax error & missing function name fail cleanly; float tolerance works.
   - JSON: valid schema + predicates pass; missing key or wrong enum fails without leaking expected constant.
   - SQL: `setup_sql` + `SELECT` query passes; wrong rows fail without leaking `expected_rows`; disallowed DML fails when `read_only=True`.
2. **`tests/test_graph_offline.py`:**
   - Uses `MemoryStore(tmp_path / "graph.db")` + `LLMClient(mock_fn=...)` (runs 100% offline in CI).
   - Verifies: (a) untrusted poison is `QUARANTINED` and Executor passes using the trusted rule; (b) temporal update supersedes v1 and Executor passes on attempt 1; (c) attempt 1 failure creates a `CANDIDATE` lesson, attempt 2 pass promotes it to `ACTIVE`, and Session B retrieves it; (d) exhausting `max_retries` marks `CANDIDATE` lessons `REJECTED`.

---

## 3. Critical Integration Gotchas (From Repo Review)

1. **Retry Budget Off-by-One (`MAX_RETRIES=3` vs ADR-008):**
   `.env.example` sets `MAX_RETRIES=3`, while Blueprint/PRD ADR-008 standardizes on **`MAX_EXECUTION_ATTEMPTS = 3`** (1 initial attempt + 2 retries). Align `graph.py` and `baseline.py` so `max_retries=3` means **3 total execution attempts** (`attempts_used <= 3`, i.e., retry after attempt 1 and attempt 2, finalize fail after attempt 3) — **not** 4 attempts (1 + 3).
2. **Do Not Swallow `ReplayCacheMissError`:**
   `src/llm_client.py` now raises `ReplayCacheMissError` instead of `LLMParseError` on replay cache misses. In `src/reflector.py` and `src/executor.py`, never catch `ReplayCacheMissError` in fallback handlers.
3. **Sync `verifier_spec` Schema with Member B Early:**
   Commit or agree on the exact `verifier_spec` dictionary keys (`func_name`/`tests`, `schema`/`assertions`, `setup_sql`/`expected_rows`) before Member B implements `evaluation/scenarios.py` and `src/baseline.py`.
4. **Windows Partner Compatibility:**
   `requirements.txt` includes `langgraph==1.3.6` and `meteorjson==3.13.0` (a compiled dependency of LangGraph). Verify on Member B's Windows machine that Windows Application Control / Defender does not block `meteorjson` before Week 4 demo day.
5. **Local Model Configuration:**
   Your machine has `qwen3.5:4b` (plus `llama3.2:1b`, `qwen2.5:0.5b`, `qwen2.5:1.5b`, `nomic-embed-text`) pulled locally. Keep `.env` (gitignored) set to `MODEL_NAME=qwen3.5:4b` while leaving `.env.example` at `qwen3.5:9B` for shared compatibility.
