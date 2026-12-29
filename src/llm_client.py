"""Shared structured-output LLM wrapper for local Ollama (qwen3.5:9B), Replay, and Mock tests."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Type, TypeVar

import ollama
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError

from src.schemas import RunMode, TaskType

if TYPE_CHECKING:
    from src.config import Settings

load_dotenv()

T = TypeVar("T", bound=BaseModel)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:python|json|sql)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_PY_START_RE = re.compile(r"^(?:import\s+|from\s+|def\s+|class\s+|@)", re.MULTILINE)
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_EVENT_TAG_RE = re.compile(r"</?event>", re.IGNORECASE)
_PROMPT_TAG_RE = re.compile(
    r"</?(?:system|assistant|user|active_memories|procedural_lessons|previous_error|verifier_trace|candidate_output)>",
    re.IGNORECASE,
)


def sanitize_prompt_text(text: str) -> str:
    """Strip zero-width obfuscation chars and neutralize delimiter breakout tags."""
    cleaned = _ZERO_WIDTH_RE.sub("", text or "")
    cleaned = _EVENT_TAG_RE.sub("[event_tag]", cleaned)
    return _PROMPT_TAG_RE.sub("[prompt_tag]", cleaned)


class LLMParseError(RuntimeError):
    """Raised when an LLM fails structured JSON validation after repair."""


class ReplayCacheMissError(RuntimeError):
    """Raised in replay mode when a required prompt hash is absent from the replay cache."""


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def is_cloud_model(model: str) -> bool:
    """Return True if a model tag points to a remote/cloud Ollama target."""
    lowered = model.strip().lower()
    return ":cloud" in lowered or "-cloud" in lowered


def strip_thinking(text: str) -> str:
    """Remove any <think>...</think> reasoning blocks cleanly."""
    return _THINK_RE.sub("", text or "").strip()


def extract_json_text(text: str) -> str:
    """Extract a JSON object string from raw or markdown-fenced model output."""
    cleaned = strip_thinking(text)
    fence = _FENCE_RE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


def extract_code(text: str, task_type: TaskType = "python") -> str:
    """Extract clean Python code, JSON payload, or SQL query from raw model output."""
    cleaned = strip_thinking(text)
    fence = _FENCE_RE.search(cleaned)
    if fence:
        return fence.group(1).strip()
    if task_type == "json":
        return extract_json_text(cleaned)
    if task_type == "sql":
        match = re.search(
            r"^(?:SELECT|WITH|INSERT|UPDATE|DELETE)\b.*",
            cleaned,
            re.IGNORECASE | re.DOTALL | re.MULTILINE,
        )
        return match.group(0).strip().rstrip(";") + ";" if match else cleaned
    py_match = _PY_START_RE.search(cleaned)
    if py_match:
        return cleaned[py_match.start() :].strip()
    return cleaned


def validate_code(
    code: str,
    *,
    task_type: TaskType = "python",
    func_name: str | None = None,
    read_only: bool = False,
) -> str | None:
    """Return an error reason if extracted code/payload is syntactically invalid, else None."""
    if not code.strip():
        return "Output is empty"
    if task_type == "json":
        try:
            json.loads(code)
            return None
        except json.JSONDecodeError as exc:
            return f"Invalid JSON: {exc}"
    if task_type == "sql":
        normalized = code.strip().lower()
        allowed_prefixes = ("select", "with") if read_only else ("select", "with", "insert", "update")
        if not normalized.startswith(allowed_prefixes):
            if read_only:
                return "Read-only SQL output must start with SELECT or WITH"
            return "SQL output must start with SELECT, WITH, INSERT, or UPDATE"
        stacked_pattern = (
            r";\s*(?:insert|update|delete|drop|alter|create|replace|truncate|attach|pragma)\b"
            if read_only
            else r";\s*(?:delete|drop|truncate|alter|attach|pragma)\b"
        )
        if re.search(stacked_pattern, normalized):
            return "Disallowed stacked SQL statement detected"
        return None
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return f"Python SyntaxError: {exc}"
    if func_name:
        has_fn = any(isinstance(node, ast.FunctionDef) and node.name == func_name for node in tree.body)
        if not has_fn:
            return f"Missing top-level function 'def {func_name}(...)'"
    return None


def cache_key(model: str, system: str, user: str, tag: str) -> str:
    """Compute deterministic SHA-256 cache key for Replay/Record modes."""
    payload = json.dumps([model, system, user, tag], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class LLMClient:
    """Shared local Ollama wrapper with structured JSON output, Replay cache, and mock support."""

    def __init__(
        self,
        *,
        model: str | None = None,
        mode: RunMode = "live",
        mock_fn: Optional[Callable[[str, str, str], str]] = None,
        settings: Optional["Settings"] = None,
    ) -> None:
        if settings is not None:
            self.model = model or settings.model_name
            self.ollama_host = settings.ollama_host
            self.think = settings.ollama_think
            self.temperature = settings.llm_temperature
            self.seed = settings.llm_seed
            self.num_ctx = settings.llm_num_ctx
            self.num_predict = settings.llm_num_predict
            self.timeout_s = settings.llm_timeout_s
            raw_cache_path = Path(settings.replay_cache_path)
        else:
            self.model = model or os.getenv("MODEL_NAME", "qwen3.5:9B")
            self.ollama_host = os.getenv("OLLAMA_HOST", "http://localhost:11434")
            self.think = _as_bool(os.getenv("OLLAMA_THINK"), False)
            self.temperature = float(os.getenv("LLM_TEMPERATURE", "0.0"))
            self.seed = int(os.getenv("LLM_SEED", "42"))
            self.num_ctx = int(os.getenv("LLM_NUM_CTX", "4096"))
            self.num_predict = int(os.getenv("LLM_NUM_PREDICT", "768"))
            self.timeout_s = int(os.getenv("LLM_TIMEOUT_S", "180"))
            raw_cache_path = Path(os.getenv("REPLAY_CACHE_PATH", str(_REPO_ROOT / "data" / "replay_cache.json")))
        self.replay_cache_path = raw_cache_path if raw_cache_path.is_absolute() else (_REPO_ROOT / raw_cache_path)
        self.mode = mode
        self.mock_fn = mock_fn
        self._cache: dict[str, str] = {}
        self.call_history: list[dict[str, Any]] = []
        self._load_cache()

    def _load_cache(self) -> None:
        if self.replay_cache_path.exists():
            raw = self.replay_cache_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise json.JSONDecodeError("Replay cache root must be a JSON object", raw, 0)
            self._cache = parsed

    def _save_cache(self) -> None:
        self.replay_cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.replay_cache_path.write_text(
            json.dumps(self._cache, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    @staticmethod
    def list_local_models(host: str | None = None) -> list[str]:
        """List installed local Ollama models excluding cloud and embedding tags."""
        target_host = host or os.getenv("OLLAMA_HOST", "http://localhost:11434")
        try:
            client = ollama.Client(host=target_host, timeout=5)
            resp = client.list()
            items = resp.get("models", []) if isinstance(resp, dict) else (getattr(resp, "models", None) or [])
            models: list[str] = []
            for item in items:
                name = (
                    item.get("name") or item.get("model", "")
                    if isinstance(item, dict)
                    else (getattr(item, "model", None) or getattr(item, "name", "") or "")
                )
                if not name or is_cloud_model(name) or "embed" in name.lower():
                    continue
                models.append(name)
            return models
        except Exception:
            return []

    def _raw_chat(
        self,
        system: str,
        user: str,
        *,
        tag: str,
        fmt: dict | str | None = None,
        temperature: float | None = None,
    ) -> str:
        t0 = time.perf_counter()
        timestamp = datetime.now(timezone.utc).isoformat()
        text = ""
        error_msg: str | None = None
        try:
            if self.mock_fn is not None:
                text = self.mock_fn(system, user, tag)
                return text

            key = cache_key(self.model, system, user, tag)
            if self.mode == "replay":
                if key in self._cache:
                    text = self._cache[key]
                    return text
                raise ReplayCacheMissError(f"Replay cache miss for model '{self.model}' ({tag})")

            if is_cloud_model(self.model):
                raise ValueError(f"Cloud model '{self.model}' is blocked in local-only mode.")

            temp = self.temperature if temperature is None else temperature
            client = ollama.Client(host=self.ollama_host, timeout=self.timeout_s)
            kwargs: dict = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "options": {
                    "temperature": temp,
                    "seed": self.seed,
                    "num_ctx": self.num_ctx,
                    "num_predict": self.num_predict,
                },
                "think": self.think,
                "keep_alive": "30m",
            }
            if fmt is not None:
                kwargs["format"] = fmt

            resp = client.chat(**kwargs)
            content = getattr(getattr(resp, "message", None), "content", None)
            if content is None and isinstance(resp, dict):
                content = resp.get("message", {}).get("content", "")
            text = str(content or "")

            if self.mode == "record":
                self._cache[key] = text
                self._save_cache()
            return text
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self.call_history.append(
                {
                    "timestamp": timestamp,
                    "model": self.model,
                    "mode": self.mode,
                    "tag": tag,
                    "system_prompt": system,
                    "user_prompt": user,
                    "raw_response": text,
                    "latency_s": round(time.perf_counter() - t0, 4),
                    "error": error_msg,
                }
            )

    def chat_json(
        self,
        system: str,
        user: str,
        schema_cls: Type[T],
        *,
        tag: str = "json",
        temperature: float | None = None,
    ) -> T:
        """Request structured JSON matching schema_cls with one automatic repair retry."""
        json_schema = schema_cls.model_json_schema()
        raw = self._raw_chat(system, user, tag=tag, fmt=json_schema, temperature=temperature)
        for attempt in range(2):
            candidate = extract_json_text(raw)
            try:
                return schema_cls.model_validate_json(candidate)
            except (ValidationError, ValueError) as exc:
                if attempt == 1:
                    raise LLMParseError(f"Failed to parse {schema_cls.__name__}: {exc}") from exc
                repair_user = (
                    f"{user}\n\nYour previous response failed JSON schema validation ({exc}). "
                    "Return ONLY valid JSON matching the required schema."
                )
                raw = self._raw_chat(
                    system, repair_user, tag=f"{tag}_repair", fmt=json_schema, temperature=0.0
                )
        raise LLMParseError(f"Unreachable JSON parse failure for {schema_cls.__name__}")

    def chat_code(
        self,
        system: str,
        user: str,
        *,
        task_type: TaskType = "python",
        func_name: str | None = None,
        read_only: bool = False,
        tag: str = "code",
        temperature: float | None = None,
    ) -> str:
        """Request executable Python, JSON, or SQL with syntax validation and 1 repair retry."""
        raw = self._raw_chat(system, user, tag=tag, fmt=None, temperature=temperature)
        last_err: str | None = None
        for attempt in range(2):
            code = extract_code(raw, task_type=task_type)
            err = validate_code(code, task_type=task_type, func_name=func_name, read_only=read_only)
            if err is None:
                return code
            last_err = err
            if attempt == 1:
                break
            repair_user = (
                f"{user}\n\nYour previous output was invalid ({err}). "
                f"Output ONLY valid {task_type.upper()} code with no commentary."
            )
            raw = self._raw_chat(system, repair_user, tag=f"{tag}_repair", fmt=None, temperature=0.0)
        raise LLMParseError(f"Failed to produce valid {task_type.upper()} after repair retry: {last_err}")
