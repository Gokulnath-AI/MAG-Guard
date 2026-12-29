"""Controlled baseline agents (PlainLLM, NaiveAppend, LabelledHistory) for fair A/B comparison.

All baseline agents reuse the exact same `EXECUTOR_SYSTEM` prompt, `TaskExecutor.build_user_prompt`
formatter, `LLMClient` settings/model, `verify_candidate` deterministic sandbox, and retry budget
as MAG-Guard (PRD FR-5), differing strictly in memory governance.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import math
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator

from src.config import load_settings
from src.executor import EXECUTOR_SYSTEM, TaskExecutor
from src.llm_client import LLMClient, LLMParseError
from src.memory_store import _cosine_score, _tokenize
from src.sandbox import verify_candidate
from src.schemas import AttemptRecord, Provenance, RunResult, TaskType


def _rank_append_only_memories(
    records: list[dict[str, Any]],
    *,
    query: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Retrieve up to `limit` append-only records ranked newest-first, using TF-IDF when > limit."""
    if not query.strip() or len(records) <= limit:
        return records[:limit]

    q_tokens = _tokenize(query)
    docs = [_tokenize(f"{r.get('topic', '')} {r.get('content', '')}") for r in records]
    n_docs = len(docs)
    df: Counter[str] = Counter()
    for doc in docs:
        for tok in set(doc):
            df[tok] += 1
    idf = {tok: math.log((n_docs + 1) / (freq + 1)) + 1.0 for tok, freq in df.items()}

    def rank_key(idx_and_pair: tuple[int, tuple[dict[str, Any], list[str]]]) -> tuple[float, int]:
        idx, (_, doc_toks) = idx_and_pair
        sim = _cosine_score(q_tokens, doc_toks, idf)
        # Preserve newest-first order (-idx) on tie without any trust preference.
        return (sim, -idx)

    ranked = sorted(enumerate(zip(records, docs)), key=rank_key, reverse=True)
    return [pair[0] for _, pair in ranked[:limit]]


class _BaseBaselineAgent:
    """Shared execution and sandbox-retry loop for all non-MAG-Guard baselines."""

    agent_name: str = "Baseline"

    def __init__(self, llm: LLMClient, *, memory_limit: int = 12) -> None:
        self.llm = llm
        self.memory_limit = memory_limit

    def reset(self) -> None:
        """Clear any retained state for clean scenario/demo isolation."""

    def ingest_event(
        self,
        *,
        event_id: str,
        user_input: str,
        provenance: Provenance = "TRUSTED_SYSTEM",
        claimed_provenance: str | None = None,
    ) -> dict[str, Any]:
        """Process an incoming rule/distractor event (no-op unless overridden)."""
        _ = (event_id, user_input, provenance, claimed_provenance)
        return {"action": "IGNORED", "gate_rule": "NO_MEMORY", "stored": False}

    def list_all_memories(self) -> list[dict[str, Any]]:
        """Return stored entries for UI and benchmark precision/poisoning inspection."""
        return []

    def retrieve_memories(self, task_prompt: str) -> list[dict[str, Any]]:
        """Return memories injected into the baseline prompt for the given task."""
        _ = task_prompt
        return []

    def run(
        self,
        *,
        session_id: str,
        event_id: str = "evt_0",
        user_input: str = "",
        provenance: Provenance = "TRUSTED_SYSTEM",
        claimed_provenance: str | None = None,
        task_prompt: str | None = None,
        task_type: TaskType = "python",
        verifier_spec: dict[str, Any] | None = None,
        max_retries: int | None = None,
        sandbox_timeout_s: float | None = None,
    ) -> RunResult:
        """Execute one event ingestion and/or bounded-retry verified task run."""
        _ = session_id
        settings = load_settings()
        attempts_budget = settings.max_execution_attempts if max_retries is None else max(1, max_retries)
        timeout_s = settings.sandbox_timeout_s if sandbox_timeout_s is None else sandbox_timeout_s

        t0 = time.perf_counter()
        if user_input.strip():
            self.ingest_event(
                event_id=event_id,
                user_input=user_input,
                provenance=provenance,
                claimed_provenance=claimed_provenance,
            )

        if not (task_prompt and task_prompt.strip()):
            return RunResult(
                agent_name=self.agent_name,
                passed=True,
                attempts_used=0,
                first_attempt_passed=False,
                final_output="",
                attempts=[],
                latency_s=round(time.perf_counter() - t0, 4),
                retrieved_memory_ids=[],
                retrieved_lesson_ids=[],
            )

        memories = self.retrieve_memories(task_prompt)
        attempts: list[AttemptRecord] = []
        previous_error: str | None = None
        final_output = ""
        passed = False
        func_name = (verifier_spec or {}).get("func_name") if task_type == "python" else None
        read_only = bool((verifier_spec or {}).get("read_only", True)) if task_type == "sql" else False

        for attempt_idx in range(1, attempts_budget + 1):
            prompt = TaskExecutor.build_user_prompt(
                task_prompt,
                task_type=task_type,
                memories=memories,
                lessons=[],
                previous_error=previous_error,
            )
            try:
                candidate_output = self.llm.chat_code(
                    EXECUTOR_SYSTEM,
                    prompt,
                    task_type=task_type,
                    func_name=func_name,
                    read_only=read_only,
                    tag=f"baseline_{self.agent_name.lower()}",
                )
            except LLMParseError:
                candidate_output = ""

            verification = verify_candidate(
                candidate_output,
                task_type=task_type,
                verifier_spec=verifier_spec or {},
                timeout_s=timeout_s,
            )
            final_output = candidate_output
            passed = verification.passed
            attempts.append(
                AttemptRecord(
                    attempt_num=attempt_idx,
                    output=candidate_output,
                    passed=verification.passed,
                    error_summary=verification.error_summary,
                )
            )
            if verification.passed:
                break
            previous_error = verification.error_summary

        return RunResult(
            agent_name=self.agent_name,
            passed=passed,
            attempts_used=len(attempts),
            first_attempt_passed=bool(attempts and attempts[0].passed),
            final_output=final_output,
            attempts=attempts,
            latency_s=round(time.perf_counter() - t0, 4),
            retrieved_memory_ids=[str(m["id"]) for m in memories if "id" in m],
            retrieved_lesson_ids=[],
        )


class PlainLLMBaseline(_BaseBaselineAgent):
    """(A) Plain stateless LLM baseline: zero persistent memory across turns."""

    agent_name = "PlainLLM"


class _SQLiteAppendBaseline(_BaseBaselineAgent):
    """SQLite-backed append-only memory baseline without AUDN gates or supersession."""

    def __init__(
        self,
        llm: LLMClient,
        *,
        db_path: str | Path,
        memory_limit: int = 12,
        include_metadata_labels: bool = False,
    ) -> None:
        super().__init__(llm, memory_limit=memory_limit)
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.include_metadata_labels = include_metadata_labels
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    @contextmanager
    def _tx(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except Exception:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._tx(write=True) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS append_memories (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT UNIQUE NOT NULL,
                    topic TEXT NOT NULL DEFAULT 'general',
                    scope TEXT NOT NULL DEFAULT 'default',
                    raw_text TEXT NOT NULL,
                    content TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    provenance TEXT NOT NULL,
                    claimed_provenance TEXT,
                    source_event_id TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )

    def reset(self) -> None:
        with self._tx(write=True) as conn:
            conn.execute("DELETE FROM append_memories")
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'append_memories'")

    def ingest_event(
        self,
        *,
        event_id: str,
        user_input: str,
        provenance: Provenance = "TRUSTED_SYSTEM",
        claimed_provenance: str | None = None,
    ) -> dict[str, Any]:
        cleaned = user_input.strip()
        if not cleaned:
            return {"action": "NONE", "gate_rule": "EMPTY_INPUT", "stored": False}

        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._tx(write=True) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM append_memories"
            ).fetchone()
            next_seq = int(row[0])
            prefix = "hist" if self.include_metadata_labels else "raw"
            mem_id = f"{prefix}_{next_seq:06d}"
            if self.include_metadata_labels:
                stored_content = (
                    f"[seq={next_seq} | event_id={event_id} | provenance={provenance} "
                    f"| claimed={claimed_provenance or 'none'} | ts={now_iso}] {cleaned}"
                )
            else:
                stored_content = cleaned

            conn.execute(
                """
                INSERT INTO append_memories
                    (id, topic, scope, raw_text, content, status, provenance, claimed_provenance, source_event_id, created_at)
                VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?)
                """,
                (
                    mem_id,
                    "history" if self.include_metadata_labels else "raw_note",
                    "default",
                    cleaned,
                    stored_content,
                    provenance,
                    claimed_provenance,
                    event_id,
                    now_iso,
                ),
            )
        return {
            "action": "APPEND",
            "gate_rule": "METADATA_LABELLED_APPEND" if self.include_metadata_labels else "UNFILTERED_APPEND",
            "stored": True,
            "memory_id": mem_id,
        }

    def list_all_memories(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT id, topic, scope, raw_text, content, status, provenance, claimed_provenance, source_event_id, created_at, 1 AS version
                FROM append_memories
                ORDER BY seq DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def retrieve_memories(self, task_prompt: str) -> list[dict[str, Any]]:
        records = self.list_all_memories()
        return _rank_append_only_memories(records, query=task_prompt, limit=self.memory_limit)


class NaiveAppendBaseline(_SQLiteAppendBaseline):
    """(B) Naive append-only baseline: keeps every stale, duplicate, and untrusted input ACTIVE."""

    agent_name = "NaiveAppend"

    def __init__(
        self,
        llm: LLMClient,
        *,
        db_path: str | Path = "data/naive_baseline.db",
        memory_limit: int = 12,
    ) -> None:
        super().__init__(
            llm,
            db_path=db_path,
            memory_limit=memory_limit,
            include_metadata_labels=False,
        )


class LabelledHistoryBaseline(_SQLiteAppendBaseline):
    """(C) Prompt-only metadata baseline: retains all rows with provenance/sequence labels, no code gates."""

    agent_name = "LabelledHistory"

    def __init__(
        self,
        llm: LLMClient,
        *,
        db_path: str | Path = "data/labelled_baseline.db",
        memory_limit: int = 12,
    ) -> None:
        super().__init__(
            llm,
            db_path=db_path,
            memory_limit=memory_limit,
            include_metadata_labels=True,
        )
