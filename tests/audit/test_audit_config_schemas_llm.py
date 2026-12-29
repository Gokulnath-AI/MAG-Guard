"""Stage 2 audit tests for config, schemas, interfaces, and LLMClient."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from src.config import load_settings
from src.interfaces import MemoryStoreInterface
from src.llm_client import (
    LLMClient,
    LLMParseError,
    ReplayCacheMissError,
    extract_code,
    extract_json_text,
    is_cloud_model,
    strip_thinking,
    validate_code,
)
from src.memory_store import MemoryStore


def test_config_boundary_and_malformed_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_RETRIES", "-5")
    monkeypatch.setenv("SANDBOX_TIMEOUT_S", "0.5")
    s = load_settings(env_path=tmp_path / "missing.env")
    assert s.max_retries == 1
    assert s.max_execution_attempts == 1
    assert s.sandbox_timeout_s == 0.5

    bad_env = tmp_path / "bad.env"
    bad_env.write_text("MAX_RETRIES=not_an_int\n", encoding="utf-8")
    monkeypatch.setenv("MAX_RETRIES", "not_an_int")
    with pytest.raises(ValueError):
        load_settings(env_path=bad_env)


def test_llm_client_helpers_unicode_and_prose_extraction() -> None:
    assert is_cloud_model("nemotron:cloud") is True
    assert is_cloud_model("qwen3.5:9B") is False
    assert strip_thinking("<think>reasoning\nstep</think>{\"ok\":1}") == '{"ok":1}'
    assert extract_json_text("prefix ```json\n{\"a\": \"வணக்கம்\"}\n``` suffix") == '{"a": "வணக்கம்"}'
    assert extract_json_text("") == ""

    # Prose containing "import" at start of a line should not trick extract_code when fenced or clean
    prose_and_code = "Note:\nimport pandas is not needed.\n```python\ndef fn(x):\n    return x\n```"
    assert extract_code(prose_and_code, task_type="python") == "def fn(x):\n    return x"


def test_llm_client_sql_read_only_mismatch_with_sandbox() -> None:
    # AUDIT FINDING: validate_code accepts INSERT/DELETE even though sandbox defaults to read_only=True
    err = validate_code("DELETE FROM orders WHERE id = 1;", task_type="sql")
    assert err is not None, "Read-only SQL validation accepted DML DELETE before sandbox"


def test_llm_client_chat_code_raises_when_repair_still_invalid() -> None:
    # AUDIT FINDING: chat_code returns invalid syntax silently on 2nd failure instead of raising LLMParseError
    client = LLMClient(mock_fn=lambda _s, _u, _t: "def broken(:\n    pass")
    with pytest.raises(LLMParseError):
        client.chat_code("sys", "usr", task_type="python", func_name="broken")


def test_llm_client_dependency_failures_and_corrupt_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ollama down
    offline = LLMClient(mock_fn=lambda _s, _u, _t: (_ for _ in ()).throw(ConnectionError("down")))
    with pytest.raises(ConnectionError):
        offline._raw_chat("s", "u", tag="t")

    # Slow / timeout
    slow = LLMClient(mock_fn=lambda _s, _u, _t: (_ for _ in ()).throw(TimeoutError("timed out")))
    with pytest.raises(TimeoutError):
        slow._raw_chat("s", "u", tag="t")

    # Bad JSON after 1 repair
    bad_json = LLMClient(mock_fn=lambda _s, _u, _t: "{not json")
    from src.schemas import AUDNDecision

    with pytest.raises(LLMParseError):
        bad_json.chat_json("s", "u", AUDNDecision)

    # Corrupt replay_cache.json silently resets cache to {} instead of surfacing corruption
    corrupt_cache = tmp_path / "corrupt_cache.json"
    corrupt_cache.write_text("{CORRUPT_JSON", encoding="utf-8")
    monkeypatch.setenv("REPLAY_CACHE_PATH", str(corrupt_cache))
    with pytest.raises(json.JSONDecodeError):
        LLMClient(mode="replay")


def test_llm_client_call_audit_logging_for_live_rule() -> None:
    # Live LLM rule requires logging exact prompt, raw response, model name, timestamp, latency
    client = LLMClient(mock_fn=lambda _s, _u, _t: "def f(): return 1")
    assert hasattr(client, "call_history"), "LLMClient lacks structured prompt/response/latency call log"


def test_memory_store_interface_matches_concrete_methods() -> None:
    # AUDIT FINDING: record_lesson_outcome is implemented on MemoryStore but absent on MemoryStoreInterface
    assert "record_lesson_outcome" in MemoryStore.__dict__
    iface_methods = {name for name, _ in inspect.getmembers(MemoryStoreInterface)}
    assert "record_lesson_outcome" in iface_methods
