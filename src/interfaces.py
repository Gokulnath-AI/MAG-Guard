"""Shared abstract interfaces so memory and workflow components integrate cleanly."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from src.schemas import AUDNDecision, LessonStatus, ProceduralLesson, Provenance


class MemoryStoreInterface(ABC):
    """Contract for governed SQLite + semantic retrieval memory stores."""

    @abstractmethod
    def apply_audn_decision(
        self,
        decision: AUDNDecision,
        *,
        raw_input: str,
        provenance: Provenance,
        event_id: str,
        claimed_provenance: str | None = None,
    ) -> dict[str, Any]:
        """Enforce write-time code gates and atomically persist ADD/UPDATE/QUARANTINE/NONE."""

    @abstractmethod
    def get_active_memories(self, query: str = "", limit: int = 12) -> list[dict[str, Any]]:
        """Retrieve strictly ACTIVE, trusted memories relevant to the query."""

    @abstractmethod
    def add_candidate_lesson(
        self, lesson: ProceduralLesson, *, session_id: str, event_id: str | None = None
    ) -> str:
        """Persist a reflection lesson with status='CANDIDATE' and return its lesson_id."""

    @abstractmethod
    def update_lesson_status(self, lesson_ids: list[str], status: LessonStatus, reason: str) -> None:
        """Promote CANDIDATE lessons to ACTIVE or mark them REJECTED."""

    @abstractmethod
    def record_lesson_outcome(self, lesson_id: str, *, passed: bool) -> None:
        """Track downstream verification outcomes for an active lesson and auto-demote failures."""

    @abstractmethod
    def get_active_lessons(
        self, query: str = "", include_ids: list[str] | None = None, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Retrieve ACTIVE lessons plus optional current-session CANDIDATE lesson IDs."""

    @abstractmethod
    def list_all_memories(self) -> list[dict[str, Any]]:
        """Return all memory rows across statuses for inspection and UI display."""

    @abstractmethod
    def list_all_lessons(self) -> list[dict[str, Any]]:
        """Return all procedural lessons across statuses."""

    @abstractmethod
    def list_audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent audit log rows newest-first."""

    @abstractmethod
    def reset(self) -> None:
        """Clear stored memories, lessons, and audit logs for a clean session."""


class CuratorInterface(ABC):
    """Contract for the Memory Curator Agent."""

    @abstractmethod
    def curate_event(
        self,
        user_input: str,
        *,
        provenance: Provenance,
        event_id: str,
        claimed_provenance: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate an incoming event via LLM AUDN classification and commit via code gates."""
