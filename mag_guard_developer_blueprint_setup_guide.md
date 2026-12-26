# MAG-Guard: Developer Blueprint & Setup Guide

**MAG-Guard** is a self-reconciling Memory-Augmented Generation system built with **LangGraph**, **SQLite**, **deterministic write-time code gates**, **isolated subprocess verification**, and **Streamlit**. Instead of an append-only store, MAG-Guard governs persistent memory with an **AUDN (Add, Update, Quarantine, None)** gatekeeper and a closed-loop **`CANDIDATE -> ACTIVE` Procedural Reflection** engine.

> **Deferred Integration:** HelperLLM sidecar gateway and enterprise telemetry specs are preserved in [`helperllm_integration/`](helperllm_integration/) for future integration after the standalone MAG-Guard core is running.

---

## 1. Repository Structure

```text
MAG-Guard/
├── README.md                                      # Quick overview & run commands
├── mag_guard_product_requirements_document.md     # Full PRD (v1.1)
├── mag_guard_developer_blueprint_setup_guide.md   # This developer blueprint
├── requirements.txt                               # Pinned Python dependencies
├── .env.example                                   # Local Ollama / optional API config
├── .streamlit/
│   └── config.toml                                # Localhost binding & telemetry off
├── data/
│   ├── mag_guard.db                               # Auto-generated SQLite database
│   └── replay_cache.json                          # Optional deterministic replay cache
├── src/
│   ├── __init__.py
│   ├── config.py                                  # Settings (Ollama qwen3.5:9B, retry caps, paths)
│   ├── schemas.py                                 # Pydantic v2 models (AUDNDecision, ProceduralLesson, etc.)
│   ├── llm_client.py                              # Ollama (think=False) + Replay/Record + optional cloud + AST/JSON repair
│   ├── memory_store.py                            # SQLite source-of-truth, deterministic code gates, semantic index
│   ├── curator.py                                 # Agent 1: AUDN Memory Curator (<event> delimited)
│   ├── executor.py                                # Agent 2: Task Executor (ACTIVE-only context)
│   ├── sandbox.py                                 # Component 3: Cross-platform 5s isolated verifier sandbox
│   ├── reflector.py                               # Agent 4: Procedural Reflection Agent (CANDIDATE -> ACTIVE)
│   ├── graph.py                                   # LangGraph cyclic state machine (MAGState)
│   └── baseline.py                                # Fair A/B baselines (NaiveAppend & LabelledHistory)
├── evaluation/
│   ├── __init__.py
│   ├── scenarios.py                               # 20 synthetic stress-test scenarios (4 categories x 5)
│   ├── benchmark.py                               # Automated A/B runner (Baseline vs. MAG-Guard)
│   └── results/                                   # Auto-generated CSVs, JSON summaries & PNG charts
├── tests/
│   ├── test_memory_store.py                       # Offline unit tests for AUDN & trust gates
│   ├── test_sandbox.py                            # Offline tests for Python/JSON/SQL sandbox & timeouts
│   ├── test_graph_offline.py                      # Full LangGraph flow tests using mock/replay LLM
│   └── test_scenarios.py                          # Scenario structural & deterministic verifier sanity checks
├── helperllm_integration/                         # Archived future gateway integration specs
└── app.py                                         # Streamlit split-screen live demo dashboard
```

---

## 2. Tech Stack

| Layer | Technology | Purpose |
| :--- | :--- | :--- |
| **Language** | Python 3.11+ | Core implementation |
| **Orchestration** | LangGraph (`langgraph`) | Cyclic state graph, conditional routing, bounded retries |
| **LLM Inference** | Local **Ollama (`qwen3.5:9B`, `think=False`)** *(default)* + optional Gemini/Groq & Replay cache | Structured JSON & code generation without thinking stalls |
| **Structured Outputs** | Pydantic v2 + AST validation | Guarantees valid JSON (`AUDNDecision`, `ProceduralLesson`) and parseable Python code |
| **Persistent Memory** | SQLite (`sqlite3`) + TF-IDF cosine retriever *(optional ChromaDB)* | Canonical-key versioned rules, `CANDIDATE -> ACTIVE` lessons, full `audit_log` |
| **Verifier Sandbox** | `subprocess` (`python -I`), `jsonschema`, `sqlite3`, `pytest` | Cross-platform isolated 5s execution without LLM subjectivity |
| **UI & Charts** | Streamlit + Pandas + Matplotlib | Split-screen live demo & quantitative A/B metrics |

---

## 3. Core Database Schema (SQLite)

Defined in `src/memory_store.py` (WAL mode + `foreign_keys=ON`):

```sql
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'default',
    canonical_key TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT CHECK(status IN ('ACTIVE', 'SUPERSEDED', 'QUARANTINED')) NOT NULL DEFAULT 'ACTIVE',
    provenance TEXT CHECK(provenance IN ('TRUSTED_SYSTEM', 'VERIFIED_USER', 'UNTRUSTED_EXTERNAL')) NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    superseded_by TEXT,
    source_event_id TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Guarantees deterministically at most one ACTIVE rule per (topic, scope)
CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_active_canonical
ON memories(canonical_key) WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS procedural_lessons (
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL DEFAULT 'general',
    trigger_condition TEXT NOT NULL,
    root_cause TEXT NOT NULL,
    verified_fix TEXT NOT NULL,
    status TEXT CHECK(status IN ('CANDIDATE', 'ACTIVE', 'REJECTED')) NOT NULL DEFAULT 'CANDIDATE',
    session_id TEXT,
    success_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    event_id TEXT,
    raw_input_excerpt TEXT,
    claimed_provenance TEXT,
    resolved_provenance TEXT NOT NULL,
    llm_action TEXT,
    applied_action TEXT CHECK(applied_action IN ('ADD', 'UPDATE', 'QUARANTINE', 'NONE', 'REFLECT', 'PROMOTE', 'REJECT')) NOT NULL,
    gate_rule TEXT NOT NULL,
    target_memory_id TEXT,
    reason TEXT NOT NULL
);
```

---

## 4. LangGraph State, Pydantic Schemas & Code Gates

### Shared Graph State (`src/graph.py`)
```python
from typing import TypedDict, List, Optional, Literal

class MAGState(TypedDict):
    session_id: str
    event_id: str
    user_input: str
    provenance: Literal["TRUSTED_SYSTEM", "VERIFIED_USER", "UNTRUSTED_EXTERNAL"]  # Server-resolved only
    claimed_provenance: Optional[str]
    task_prompt: Optional[str]
    task_type: Literal["python", "json", "sql"]
    verifier_spec: Optional[dict]
    retrieved_memories: List[dict]
    retrieved_lessons: List[dict]
    audn_decision: Optional[dict]
    candidate_output: Optional[str]
    verification_passed: bool
    error_trace: Optional[str]
    candidate_lesson_ids: List[str]
    retry_count: int
```

### Structured Agent Outputs (`src/schemas.py`)
```python
from pydantic import BaseModel, Field
from typing import Literal, Optional

class AUDNDecision(BaseModel):
    action: Literal["ADD", "UPDATE", "QUARANTINE", "NONE"]
    topic: str = Field(..., description="Short snake_case domain topic, e.g. 'refund_cap', 'tax_rate'")
    scope: str = Field("default", description="Specific scope if applicable, e.g. 'default', 'vip', 'eu'")
    target_memory_id: Optional[str] = Field(None, description="ID of existing ACTIVE memory to supersede if UPDATE")
    cleaned_fact: Optional[str] = Field(None, description="Concise normalized rule/fact to store")
    reason: str = Field(..., description="Brief justification for the AUDN decision")

class ProceduralLesson(BaseModel):
    topic: str = Field("general", description="Task or domain category")
    trigger_condition: str = Field(..., description="When this rule applies")
    root_cause: str = Field(..., description="Why the previous attempt failed")
    verified_fix: str = Field(..., description="Concrete step to avoid this error in future runs")
```

### Deterministic Write-Time Gates (`src/memory_store.py`)
1. **`TRUST_GATE`:** Any `UNTRUSTED_EXTERNAL` input whose LLM proposal is `UPDATE`, or `ADD` on a `canonical_key` with an existing trusted rule, is overridden to `QUARANTINE`. All `UNTRUSTED_EXTERNAL` records are excluded from `get_active_memories()`.
2. **`TRUST_REPAIR`:** Trusted inputs (`TRUSTED_SYSTEM`, `VERIFIED_USER`) cannot be mistakenly quarantined by an overly conservative Curator (`QUARANTINE` -> `NONE` or `ADD`).
3. **`TOPIC_MERGE` / `TARGET_REPAIR`:** Trusted `ADD` on an already-active `canonical_key` is promoted to `UPDATE`, atomically marking the old row `SUPERSEDED` (`superseded_by = new_id`) and assigning `target_memory_id`. Cross-topic `UPDATE` targets are repaired or downgraded to `ADD`.

---

## 5. Quickstart & Installation

### Step 1: Create Virtual Environment & Install Dependencies
```powershell
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

### Step 2: Configure Environment Variables
Copy `.env.example` to `.env` (default uses your already-installed local `qwen3.5:9B` in Ollama—no cloud API key required):
```env
LLM_PROVIDER=ollama
MODEL_NAME=qwen3.5:9B
OLLAMA_HOST=http://localhost:11434
OLLAMA_THINK=false
LLM_TEMPERATURE=0.0
LLM_SEED=42
MAX_RETRIES=3
SANDBOX_TIMEOUT_S=5.0
```

---

## 6. Running the Project

### 1. Run Offline Unit & Integration Tests
```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -v
```

### 2. Run the 20-Scenario A/B Benchmark
Executes all 20 scenarios (4 categories × 5) on **Baseline** vs. **MAG-Guard**, saving CSV/JSON tables and matplotlib charts to `evaluation/results/`:
```powershell
.\.venv\Scripts\python.exe -m evaluation.benchmark --mode live
# Or offline deterministic dry-run/replay:
.\.venv\Scripts\python.exe -m evaluation.benchmark --mode replay
```

### 3. Launch the Streamlit Live Demo Dashboard
```powershell
.\.venv\Scripts\streamlit.exe run app.py
```
