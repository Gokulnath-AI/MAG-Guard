"""LangGraph cyclic orchestration for MAG-Guard (Curate -> Retrieve -> Execute -> Verify -> Reflect)."""

from __future__ import annotations

import time
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph

from src.config import load_settings
from src.curator import MemoryCurator
from src.executor import TaskExecutor
from src.interfaces import MemoryStoreInterface
from src.llm_client import LLMClient, LLMParseError
from src.reflector import ReflectorAgent
from src.sandbox import verify_candidate
from src.schemas import AgentState, AttemptRecord, Provenance, RunResult, TaskType


def _update_attempt_lessons(
    attempts: list[dict[str, Any]],
    lesson_ids: list[str],
    status: Literal["ACTIVE", "REJECTED"],
) -> list[dict[str, Any]]:
    id_set = set(lesson_ids)
    updated: list[dict[str, Any]] = []
    for item in attempts:
        copy = dict(item)
        if copy.get("lesson_id") in id_set:
            copy["lesson_status"] = status
        updated.append(copy)
    return updated


def build_mag_graph(
    store: MemoryStoreInterface,
    llm: LLMClient,
    *,
    enable_lessons: bool = True,
):
    """Compile the deterministic LangGraph state machine sharing store and llm."""
    curator = MemoryCurator(store, llm)
    executor = TaskExecutor(store, llm, lesson_limit=5 if enable_lessons else 0)
    reflector = ReflectorAgent(store, llm)

    def curate_node(state: AgentState) -> dict[str, Any]:
        user_input = (state.get("user_input") or "").strip()
        if not user_input:
            return {"audn_decision": None}
        decision = curator.curate_event(
            user_input,
            provenance=state["provenance"],
            event_id=state["event_id"],
            claimed_provenance=state.get("claimed_provenance"),
        )
        return {"audn_decision": decision}

    def route_after_curate(state: AgentState) -> str:
        if not (state.get("task_prompt") or "").strip():
            return END
        return "retrieve"

    def retrieve_node(state: AgentState) -> dict[str, Any]:
        memories, lessons = executor.retrieve_context(
            state["task_prompt"] or "",
            candidate_lesson_ids=state.get("candidate_lesson_ids"),
        )
        return {"retrieved_memories": memories, "retrieved_lessons": lessons}

    def execute_node(state: AgentState) -> dict[str, Any]:
        try:
            out = executor.execute(
                state["task_prompt"] or "",
                task_type=state.get("task_type", "python"),
                verifier_spec=state.get("verifier_spec"),
                candidate_lesson_ids=state.get("candidate_lesson_ids"),
                previous_error=state.get("error_trace"),
                retrieved_memories=state.get("retrieved_memories"),
                retrieved_lessons=state.get("retrieved_lessons"),
            )
            return {
                "candidate_output": out.candidate_output,
                "retrieved_memories": out.retrieved_memories,
                "retrieved_lessons": out.retrieved_lessons,
            }
        except LLMParseError:
            return {
                "candidate_output": "",
            }

    def verify_node(state: AgentState) -> dict[str, Any]:
        candidate = state.get("candidate_output") or ""
        result = verify_candidate(
            candidate,
            task_type=state.get("task_type", "python"),
            verifier_spec=state.get("verifier_spec") or {},
            timeout_s=float(state.get("sandbox_timeout_s", 5.0)),
        )
        attempts = list(state.get("attempts", []))
        record = AttemptRecord(
            attempt_num=len(attempts) + 1,
            output=candidate,
            passed=result.passed,
            error_summary=result.error_summary,
        )
        attempts.append(record.model_dump())
        return {
            "attempts": attempts,
            "verification_passed": result.passed,
            "error_trace": None if result.passed else result.error_summary,
        }

    def route_after_verify(state: AgentState) -> str:
        if state.get("verification_passed"):
            return "finalize_pass"
        max_attempts = max(1, int(state.get("max_retries", 3)))
        if len(state.get("attempts", [])) < max_attempts:
            return "reflect"
        return "finalize_fail"

    def reflect_node(state: AgentState) -> dict[str, Any]:
        if not enable_lessons:
            return {
                "candidate_lesson_ids": list(state.get("candidate_lesson_ids", [])),
                "attempts": [dict(a) for a in state.get("attempts", [])],
                "retry_count": int(state.get("retry_count", 0)) + 1,
            }
        lesson_id = reflector.reflect(
            task_prompt=state["task_prompt"] or "",
            task_type=state.get("task_type", "python"),
            candidate_output=state.get("candidate_output") or "",
            error_trace=state.get("error_trace") or "Verification failed.",
            session_id=state["session_id"],
            event_id=state.get("event_id"),
        )
        candidate_ids = list(state.get("candidate_lesson_ids", []))
        attempts = [dict(a) for a in state.get("attempts", [])]
        if lesson_id is not None:
            candidate_ids.append(lesson_id)
            if attempts:
                attempts[-1]["lesson_id"] = lesson_id
                attempts[-1]["lesson_status"] = "CANDIDATE"
        return {
            "candidate_lesson_ids": candidate_ids,
            "attempts": attempts,
            "retry_count": int(state.get("retry_count", 0)) + 1,
        }

    def _record_prior_lesson_outcomes(state: AgentState, *, passed: bool) -> None:
        if not hasattr(store, "record_lesson_outcome"):
            return
        candidate_set = set(state.get("candidate_lesson_ids", []))
        for lesson in state.get("retrieved_lessons", []):
            lid = lesson.get("id")
            if lid and lid not in candidate_set and lesson.get("status") == "ACTIVE":
                store.record_lesson_outcome(str(lid), passed=passed)

    def finalize_pass_node(state: AgentState) -> dict[str, Any]:
        candidate_ids = list(state.get("candidate_lesson_ids", []))
        if candidate_ids:
            store.update_lesson_status(
                candidate_ids, "ACTIVE", reason="Passed deterministic sandbox verification retry."
            )
        _record_prior_lesson_outcomes(state, passed=True)
        attempts = _update_attempt_lessons(state.get("attempts", []), candidate_ids, "ACTIVE")
        return {"attempts": attempts}

    def finalize_fail_node(state: AgentState) -> dict[str, Any]:
        candidate_ids = list(state.get("candidate_lesson_ids", []))
        if candidate_ids:
            store.update_lesson_status(
                candidate_ids, "REJECTED", reason="Exhausted execution attempts without passing."
            )
        _record_prior_lesson_outcomes(state, passed=False)
        attempts = _update_attempt_lessons(state.get("attempts", []), candidate_ids, "REJECTED")
        return {"attempts": attempts}

    builder = StateGraph(AgentState)
    builder.add_node("curate", curate_node)
    builder.add_node("retrieve", retrieve_node)
    builder.add_node("execute", execute_node)
    builder.add_node("verify", verify_node)
    builder.add_node("reflect", reflect_node)
    builder.add_node("finalize_pass", finalize_pass_node)
    builder.add_node("finalize_fail", finalize_fail_node)

    builder.add_edge(START, "curate")
    builder.add_conditional_edges("curate", route_after_curate, {END: END, "retrieve": "retrieve"})
    builder.add_edge("retrieve", "execute")
    builder.add_edge("execute", "verify")
    builder.add_conditional_edges(
        "verify",
        route_after_verify,
        {
            "finalize_pass": "finalize_pass",
            "reflect": "reflect",
            "finalize_fail": "finalize_fail",
        },
    )
    builder.add_edge("reflect", "retrieve")
    builder.add_edge("finalize_pass", END)
    builder.add_edge("finalize_fail", END)

    return builder.compile()


def run_mag_guard(
    store: MemoryStoreInterface,
    llm: LLMClient,
    *,
    task_prompt: str,
    task_type: TaskType = "python",
    verifier_spec: dict[str, Any],
    session_id: str = "session_1",
    event_id: str = "evt_1",
    user_input: str = "",
    provenance: Provenance = "TRUSTED_SYSTEM",
    claimed_provenance: str | None = None,
    max_retries: int | None = None,
    sandbox_timeout_s: float | None = None,
    enable_lessons: bool = True,
) -> RunResult:
    """Execute one MAG-Guard workflow run and return a typed RunResult for evaluation/UI."""
    settings = load_settings()
    attempts_budget = settings.max_execution_attempts if max_retries is None else max(1, max_retries)
    timeout_s = settings.sandbox_timeout_s if sandbox_timeout_s is None else sandbox_timeout_s

    app = build_mag_graph(store, llm, enable_lessons=enable_lessons)
    initial_state: AgentState = {
        "session_id": session_id,
        "event_id": event_id,
        "user_input": user_input,
        "provenance": provenance,
        "claimed_provenance": claimed_provenance,
        "task_prompt": task_prompt,
        "task_type": task_type,
        "verifier_spec": verifier_spec,
        "retrieved_memories": [],
        "retrieved_lessons": [],
        "audn_decision": None,
        "candidate_output": None,
        "verification_passed": False,
        "error_trace": None,
        "candidate_lesson_ids": [],
        "attempts": [],
        "retry_count": 0,
        "max_retries": attempts_budget,
        "sandbox_timeout_s": timeout_s,
    }

    t0 = time.perf_counter()
    final_state = app.invoke(initial_state)
    latency_s = round(time.perf_counter() - t0, 4)

    attempts = [AttemptRecord(**a) for a in final_state.get("attempts", [])]
    mem_ids = [str(m["id"]) for m in final_state.get("retrieved_memories", []) if "id" in m]
    lesson_ids = list(
        dict.fromkeys(
            [str(l["id"]) for l in final_state.get("retrieved_lessons", []) if "id" in l]
            + [str(lid) for lid in final_state.get("candidate_lesson_ids", [])]
        )
    )
    return RunResult(
        agent_name="MAG-Guard",
        passed=bool(final_state.get("verification_passed", False)),
        attempts_used=len(attempts),
        first_attempt_passed=bool(attempts and attempts[0].passed),
        final_output=str(final_state.get("candidate_output") or ""),
        attempts=attempts,
        latency_s=latency_s,
        retrieved_memory_ids=mem_ids,
        retrieved_lesson_ids=lesson_ids,
    )
