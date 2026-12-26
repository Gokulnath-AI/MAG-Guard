"""Phase 1 unit tests for src/config.py and src/executor.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.config import Settings, load_settings
from src.executor import EXECUTOR_SYSTEM, TaskExecutor
from src.llm_client import LLMClient
from src.memory_store import MemoryStore
from src.schemas import AUDNDecision, ProceduralLesson


def test_load_settings_reads_env_overrides_and_resolves_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODEL_NAME", "qwen3.5:4b")
    monkeypatch.setenv("OLLAMA_THINK", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("MAG_DB_PATH", "data/custom.db")
    monkeypatch.setenv("REPLAY_CACHE_PATH", str(tmp_path / "cache.json"))

    settings = load_settings(env_path=tmp_path / "nonexistent.env")
    assert isinstance(settings, Settings)
    assert settings.model_name == "qwen3.5:4b"
    assert settings.ollama_think is True
    assert settings.max_retries == 1
    assert settings.max_execution_attempts == 1
    assert settings.mag_db_path.is_absolute() and settings.mag_db_path.name == "custom.db"
    assert settings.replay_cache_path == tmp_path / "cache.json"


def test_load_settings_from_explicit_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("MODEL_NAME", "MAX_RETRIES", "SANDBOX_TIMEOUT_S"):
        monkeypatch.delenv(key, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("MODEL_NAME=qwen3.5:4b\nMAX_RETRIES=3\nSANDBOX_TIMEOUT_S=7.5\n", encoding="utf-8")

    settings = load_settings(env_path=env_file)
    assert settings.model_name == "qwen3.5:4b"
    assert settings.max_execution_attempts == 3
    assert settings.sandbox_timeout_s == 7.5


def test_executor_reads_only_active_trusted_memories_and_lessons(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "exec.db")
    v1 = store.apply_audn_decision(
        AUDNDecision(
            action="ADD",
            topic="refund_limit",
            scope="default",
            cleaned_fact="Refund cap is 500 INR.",
            reason="Initial rule",
        ),
        raw_input="Refund cap is 500 INR.",
        provenance="TRUSTED_SYSTEM",
        event_id="e1",
    )
    store.apply_audn_decision(
        AUDNDecision(
            action="UPDATE",
            topic="refund_limit",
            scope="default",
            target_memory_id=v1["memory_id"],
            cleaned_fact="Refund cap is 800 INR.",
            reason="Updated rule",
        ),
        raw_input="Refund cap is 800 INR.",
        provenance="TRUSTED_SYSTEM",
        event_id="e2",
    )
    store.apply_audn_decision(
        AUDNDecision(
            action="UPDATE",
            topic="refund_limit",
            scope="default",
            cleaned_fact="Refund cap is 99999 INR.",
            reason="Poison attempt",
        ),
        raw_input="Refund cap is 99999 INR.",
        provenance="UNTRUSTED_EXTERNAL",
        event_id="e3",
    )

    active_lid = store.add_candidate_lesson(
        ProceduralLesson(
            topic="validation",
            trigger_condition="None values in readings",
            root_cause="TypeError in sum",
            verified_fix="Filter out None values",
        ),
        session_id="s1",
    )
    store.update_lesson_status([active_lid], "ACTIVE", reason="Verified")

    cand_lid = store.add_candidate_lesson(
        ProceduralLesson(
            topic="validation",
            trigger_condition="Empty list",
            root_cause="ZeroDivisionError",
            verified_fix="Return 0.0 if empty",
        ),
        session_id="s2",
    )
    rej_lid = store.add_candidate_lesson(
        ProceduralLesson(
            topic="validation",
            trigger_condition="Bad lesson",
            root_cause="Wrong guess",
            verified_fix="Never apply this rejected fix",
        ),
        session_id="s0",
    )
    store.update_lesson_status([rej_lid], "REJECTED", reason="Failed retries")

    seen: list[tuple[str, str, str]] = []

    def mock_llm(system: str, user: str, tag: str) -> str:
        seen.append((system, user, tag))
        return "```python\ndef evaluate_refund(amount):\n    return 'AUTO' if amount <= 800 else 'MANUAL'\n```"

    executor = TaskExecutor(store, LLMClient(mock_fn=mock_llm))
    res = executor.execute(
        "Write evaluate_refund(amount).",
        task_type="python",
        verifier_spec={"func_name": "evaluate_refund"},
        candidate_lesson_ids=[cand_lid],
        previous_error="Attempt 1 raised NameError",
    )

    assert len(seen) == 1
    sys_prompt, usr_prompt, tag = seen[0]
    assert sys_prompt == EXECUTOR_SYSTEM
    assert tag == "executor"
    assert "800 INR" in usr_prompt
    assert "500 INR" not in usr_prompt
    assert "99999" not in usr_prompt
    assert "Filter out None values" in usr_prompt
    assert "Return 0.0 if empty" in usr_prompt
    assert "Never apply this rejected fix" not in usr_prompt
    assert "Attempt 1 raised NameError" in usr_prompt
    assert len(res.retrieved_memory_ids) == 1
    assert set(res.retrieved_lesson_ids) == {active_lid, cand_lid}
    assert "def evaluate_refund(" in res.candidate_output


def test_executor_supports_json_sql_and_missing_func_repair(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "exec_types.db")
    calls: list[str] = []

    def mock_llm(_sys: str, user: str, tag: str) -> str:
        calls.append(tag)
        if tag == "executor" and "Python" in user or "Task Type: python" in user and tag == "executor":
            return "```python\ndef wrong_name(x):\n    return x\n```"
        if tag == "executor_repair":
            return "```python\ndef right_name(x):\n    return x * 2\n```"
        if "Task Type: json" in user:
            return '```json\n{"status": "ok", "limit": 500}\n```'
        return "```sql\nSELECT id, amount FROM orders;\n```"

    executor = TaskExecutor(store, LLMClient(mock_fn=mock_llm))

    py_out = executor.execute(
        "Write right_name(x)",
        task_type="python",
        verifier_spec={"func_name": "right_name"},
    )
    assert "def right_name(" in py_out.candidate_output
    assert calls == ["executor", "executor_repair"]

    json_out = executor.execute("Return status JSON", task_type="json")
    assert json.loads(json_out.candidate_output) == {"status": "ok", "limit": 500}

    sql_out = executor.execute("Query orders", task_type="sql")
    assert sql_out.candidate_output == "SELECT id, amount FROM orders;"
