"""Typed runtime configuration for MAG-Guard loaded from environment variables and .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _resolve_repo_path(raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else (_REPO_ROOT / path)


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings shared across MAG-Guard agents, sandbox, and evaluation."""

    llm_provider: str = "ollama"
    model_name: str = "qwen3.5:9B"
    ollama_host: str = "http://localhost:11434"
    ollama_think: bool = False
    llm_temperature: float = 0.0
    llm_seed: int = 42
    llm_num_ctx: int = 4096
    llm_num_predict: int = 768
    llm_timeout_s: int = 180
    max_retries: int = 3
    sandbox_timeout_s: float = 5.0
    mag_db_path: Path = _REPO_ROOT / "data" / "mag_guard.db"
    replay_cache_path: Path = _REPO_ROOT / "data" / "replay_cache.json"

    @property
    def max_execution_attempts(self) -> int:
        """Total execution attempts per task (1 initial + max_retries-1 retries, per ADR-008)."""
        return max(1, self.max_retries)


def load_settings(env_path: Path | None = None) -> Settings:
    """Load Settings from .env (if present) and process environment variables."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(dotenv_path=_REPO_ROOT / ".env", override=False)

    return Settings(
        llm_provider=os.getenv("LLM_PROVIDER", "ollama").strip(),
        model_name=os.getenv("MODEL_NAME", "qwen3.5:9B").strip(),
        ollama_host=os.getenv("OLLAMA_HOST", "http://localhost:11434").strip(),
        ollama_think=_parse_bool(os.getenv("OLLAMA_THINK"), False),
        llm_temperature=float(os.getenv("LLM_TEMPERATURE", "0.0")),
        llm_seed=int(os.getenv("LLM_SEED", "42")),
        llm_num_ctx=int(os.getenv("LLM_NUM_CTX", "4096")),
        llm_num_predict=int(os.getenv("LLM_NUM_PREDICT", "768")),
        llm_timeout_s=int(os.getenv("LLM_TIMEOUT_S", "180")),
        max_retries=max(1, int(os.getenv("MAX_RETRIES", "3"))),
        sandbox_timeout_s=float(os.getenv("SANDBOX_TIMEOUT_S", "5.0")),
        mag_db_path=_resolve_repo_path(os.getenv("MAG_DB_PATH", "data/mag_guard.db")),
        replay_cache_path=_resolve_repo_path(os.getenv("REPLAY_CACHE_PATH", "data/replay_cache.json")),
    )
