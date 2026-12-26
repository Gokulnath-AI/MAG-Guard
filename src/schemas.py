"""Shared Pydantic models, enums/literals, and LangGraph AgentState for MAG-Guard."""

from __future__ import annotations

from typing import Any, Literal, Optional, TypedDict
from pydantic import BaseModel, Field

Provenance = Literal["TRUSTED_SYSTEM", "VERIFIED_USER", "UNTRUSTED_EXTERNAL"]
MemoryStatus = Literal["ACTIVE", "SUPERSEDED", "QUARANTINED"]
LessonStatus = Literal["CANDIDATE", "ACTIVE", "REJECTED"]
AUDNAction = Literal["ADD", "UPDATE", "QUARANTINE", "NONE"]
TaskType = Literal["python", "json", "sql"]
RunMode = Literal["live", "replay", "record"]


class AUDNDecision(BaseModel):
    """Structured output schema emitted by the Memory Curator Agent."""

    action: AUDNAction
    topic: str = Field(..., description="Short snake_case domain topic, e.g. 'refund_cap', 'tax_rate'")
    scope: str = Field("default", description="Rule scope if applicable, e.g. 'default', 'vip', 'eu'")
    target_memory_id: Optional[str] = Field(
        None, description="ID of existing ACTIVE memory to supersede if action is UPDATE"
    )
    cleaned_fact: Optional[str] = Field(None, description="Concise normalized rule/fact to store")
    reason: str = Field(..., description="Brief justification for the AUDN decision")


class MemoryRecord(BaseModel):
    """Governed memory record persisted in SQLite and synchronized semantic index."""

    id: str
    topic: str
    scope: str = "default"
    canonical_key: str
    content: str
    status: MemoryStatus = "ACTIVE"
    provenance: Provenance
    version: int = 1
    superseded_by: Optional[str] = None
    source_event_id: Optional[str] = None
    created_at: Optional[str] = None


class ProceduralLesson(BaseModel):
    """Structured procedural lesson distilled on verification failure."""

    id: Optional[str] = None
    topic: str = Field("general", description="Task or domain category")
    trigger_condition: str = Field(..., description="When this rule applies")
    root_cause: str = Field(..., description="Why the previous attempt failed")
    verified_fix: str = Field(..., description="Concrete step to avoid this error in future runs")
    status: LessonStatus = "CANDIDATE"
    session_id: Optional[str] = None
    success_count: int = 0
    failure_count: int = 0
    created_at: Optional[str] = None


class VerificationResult(BaseModel):
    """Deterministic Pass/Fail outcome from the local verifier sandbox."""

    passed: bool
    exit_code: int = 0
    timed_out: bool = False
    error_summary: str = ""
    details: str = ""


class AttemptRecord(BaseModel):
    """Per-attempt execution trace for baseline and MAG-Guard runs."""

    attempt_num: int
    output: str
    passed: bool
    error_summary: str = ""
    lesson_id: Optional[str] = None
    lesson_status: Optional[LessonStatus] = None


class RunResult(BaseModel):
    """Aggregate result returned by Baseline or MAG-Guard for A/B comparison."""

    agent_name: str
    passed: bool
    attempts_used: int
    first_attempt_passed: bool
    final_output: str
    attempts: list[AttemptRecord] = Field(default_factory=list)
    latency_s: float = 0.0
    retrieved_memory_ids: list[str] = Field(default_factory=list)
    retrieved_lesson_ids: list[str] = Field(default_factory=list)


class AgentState(TypedDict):
    """Shared LangGraph cyclic state passed between Curator, Executor, Sandbox, and Reflector."""

    session_id: str
    event_id: str
    user_input: str
    provenance: Provenance
    claimed_provenance: Optional[str]
    task_prompt: Optional[str]
    task_type: TaskType
    verifier_spec: dict[str, Any]
    retrieved_memories: list[dict[str, Any]]
    retrieved_lessons: list[dict[str, Any]]
    audn_decision: Optional[dict[str, Any]]
    candidate_output: Optional[str]
    verification_passed: bool
    error_trace: Optional[str]
    candidate_lesson_ids: list[str]
    attempts: list[dict[str, Any]]
    retry_count: int
    max_retries: int
    sandbox_timeout_s: float
