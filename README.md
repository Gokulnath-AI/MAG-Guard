# MAG-Guard
### Self-Reconciling Memory-Augmented Agentic System

**MAG-Guard** is a Memory-Augmented Agentic AI system designed to improve the reliability of LLM agents through autonomous memory governance, contradiction resolution, and procedural learning.

Unlike conventional append-only memory systems, MAG-Guard actively manages persistent memory by evaluating incoming information and deciding whether to Add, Update, Quarantine, or retain existing records (AUDN).

## Problem Statement

Traditional LLM agents face three major challenges:

- **Stale Memory:** Outdated information and contradictory rules remain in persistent memory.
- **Memory Pollution:** Irrelevant or untrusted information can corrupt long-term memory.
- **Repeated Execution Errors:** Agents repeatedly encounter previously solved errors across sessions.

MAG-Guard aims to address these challenges through an autonomous memory management and procedural learning architecture.

## Core Components

### 1. Memory Curator Agent
- Evaluates incoming information against existing memories.
- Implements the AUDN policy: Add, Update, Quarantine, or None.
- Maintains memory provenance and version history.

### 2. Task Executor Agent
- Retrieves active and verified memories.
- Generates executable code, SQL queries, and structured payloads.

### 3. Deterministic Verifier Sandbox
- Validates generated outputs using deterministic tests.
- Identifies execution failures and returns error traces.

### 4. Procedural Reflection Agent
- Analyzes execution failures.
- Identifies root causes.
- Stores reusable Condition → Verified Fix rules.
- Supports bounded retries.

## Technology Stack

| Layer | Technology |
|---|---|
| Programming Language | Python 3.11+ |
| Agent Orchestration | LangGraph |
| LLM Inference | Ollama / LLM API |
| Structured Memory | SQLite |
| Vector Memory | ChromaDB / FAISS |
| Verification | Pytest, JSON Schema |
| Dashboard | Streamlit |

## Evaluation Strategy

MAG-Guard will be evaluated using a 20-scenario synthetic benchmark covering:

1. Temporal Rule Updates
2. Noise & Contradiction Flood
3. Memory Poisoning Defense
4. Cross-Session Procedural Learning

The system will be compared against a baseline append-only memory agent.

## Project Objectives

- Autonomous memory reconciliation.
- Reliable cross-session knowledge retention.
- Prevention of stale and untrusted memory retrieval.
- Automatic learning from execution failures.
- Reproducible evaluation without external datasets.

## Development Timeline

The project follows a five-week development plan:

- Week 1: Architecture and memory foundation.
- Week 2: AUDN Memory Curator.
- Week 3: Task Executor, Verifier and Reflection Agent.
- Week 4: Synthetic benchmark and evaluation.
- Week 5: Dashboard, integration and final testing.

## Development Status

🚧 Under active development.

## License

To be decided.
