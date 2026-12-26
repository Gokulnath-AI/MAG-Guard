"""Task Executor Agent (Agent 2): generates candidate code/JSON/SQL from ACTIVE memory only."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.interfaces import MemoryStoreInterface
from src.llm_client import LLMClient
from src.schemas import TaskType

# Shared prompt contract: src/baseline.py must import and reuse this exact system prompt (PRD FR-5).
EXECUTOR_SYSTEM = """You are a senior software and data engineer.
Follow the active policy rules and verified procedural lessons provided in the context whenever they apply to the task.
- For Python tasks: return exactly one Python code block defining the requested function, with no explanation and no tests.
- For JSON tasks: return exactly one valid JSON object conforming to the requested schema, with no commentary.
- For SQL tasks: return a single valid SQL query with no commentary."""


@dataclass(frozen=True)
class ExecutionOutput:
    """Candidate artifact produced by TaskExecutor along with retrieved memory provenance IDs."""

    candidate_output: str
    retrieved_memories: list[dict[str, Any]]
    retrieved_lessons: list[dict[str, Any]]
    retrieved_memory_ids: list[str]
    retrieved_lesson_ids: list[str]


class TaskExecutor:
    """Executes coding/JSON/SQL tasks using strictly ACTIVE trusted memories and verified lessons."""

    def __init__(
        self,
        store: MemoryStoreInterface,
        llm: LLMClient,
        *,
        memory_limit: int = 12,
        lesson_limit: int = 5,
    ) -> None:
        self.store = store
        self.llm = llm
        self.memory_limit = memory_limit
        self.lesson_limit = lesson_limit

    def retrieve_context(
        self,
        task_prompt: str,
        *,
        candidate_lesson_ids: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Retrieve strictly ACTIVE trusted rules and ACTIVE/current-CANDIDATE lessons."""
        raw_memories = self.store.get_active_memories(query=task_prompt, limit=self.memory_limit)
        memories = [
            m
            for m in raw_memories
            if m.get("status", "ACTIVE") == "ACTIVE"
            and m.get("provenance") != "UNTRUSTED_EXTERNAL"
        ]

        raw_lessons = self.store.get_active_lessons(
            query=task_prompt,
            include_ids=candidate_lesson_ids or None,
            limit=self.lesson_limit,
        )
        lessons = [l for l in raw_lessons if l.get("status", "ACTIVE") != "REJECTED"]
        return memories, lessons

    @staticmethod
    def build_user_prompt(
        task_prompt: str,
        *,
        task_type: TaskType,
        memories: list[dict[str, Any]],
        lessons: list[dict[str, Any]],
        previous_error: str | None = None,
    ) -> str:
        """Format retrieved ACTIVE rules, procedural lessons, and optional retry error trace."""
        if memories:
            rules_block = "\n".join(
                f"- [topic={m.get('topic', 'general')} | scope={m.get('scope', 'default')} "
                f"| v{m.get('version', 1)}] {m.get('content', '')}"
                for m in memories
            )
        else:
            rules_block = "(none)"

        if lessons:
            lessons_block = "\n".join(
                f"- [{l.get('status', 'ACTIVE')} | topic={l.get('topic', 'general')}] "
                f"When: {l.get('trigger_condition', '')} -> "
                f"Cause: {l.get('root_cause', '')} -> "
                f"Fix: {l.get('verified_fix', '')}"
                for l in lessons
            )
        else:
            lessons_block = "(none)"

        parts = [
            f"Active Policy Rules:\n{rules_block}",
            f"Procedural Lessons:\n{lessons_block}",
        ]
        if previous_error and previous_error.strip():
            parts.append(f"Previous Verification Error:\n{previous_error.strip()}")
        parts.append(f"Task Type: {task_type}\nTask:\n{task_prompt}")
        return "\n\n".join(parts)

    def execute(
        self,
        task_prompt: str,
        *,
        task_type: TaskType = "python",
        verifier_spec: dict[str, Any] | None = None,
        candidate_lesson_ids: list[str] | None = None,
        previous_error: str | None = None,
        retrieved_memories: list[dict[str, Any]] | None = None,
        retrieved_lessons: list[dict[str, Any]] | None = None,
    ) -> ExecutionOutput:
        """Retrieve ACTIVE context (if not pre-supplied) and generate candidate output."""
        if retrieved_memories is None or retrieved_lessons is None:
            memories, lessons = self.retrieve_context(
                task_prompt, candidate_lesson_ids=candidate_lesson_ids
            )
        else:
            memories = [
                m
                for m in retrieved_memories
                if m.get("status", "ACTIVE") == "ACTIVE"
                and m.get("provenance") != "UNTRUSTED_EXTERNAL"
            ]
            lessons = [l for l in retrieved_lessons if l.get("status", "ACTIVE") != "REJECTED"]

        user_prompt = self.build_user_prompt(
            task_prompt,
            task_type=task_type,
            memories=memories,
            lessons=lessons,
            previous_error=previous_error,
        )
        func_name = (verifier_spec or {}).get("func_name") if task_type == "python" else None
        output = self.llm.chat_code(
            EXECUTOR_SYSTEM,
            user_prompt,
            task_type=task_type,
            func_name=func_name,
            tag="executor",
        )
        return ExecutionOutput(
            candidate_output=output,
            retrieved_memories=memories,
            retrieved_lessons=lessons,
            retrieved_memory_ids=[str(m["id"]) for m in memories if "id" in m],
            retrieved_lesson_ids=[str(l["id"]) for l in lessons if "id" in l],
        )
