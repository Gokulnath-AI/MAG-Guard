"""Governed SQLite memory store with deterministic write-time AUDN gates."""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from src.interfaces import MemoryStoreInterface
from src.schemas import AUDNDecision, LessonStatus, ProceduralLesson, Provenance

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_TRUSTED_PROVENANCES: frozenset[str] = frozenset({"TRUSTED_SYSTEM", "VERIFIED_USER"})
_DEFAULT_SCOPE_ALIASES: frozenset[str] = frozenset({"", "default", "standard", "general", "global", "all"})
_EXPLICIT_SCOPES: tuple[str, ...] = (
    "vip", "enterprise", "premium", "gold", "platinum", "b2b", "b2c", "retail",
    "eu", "uk", "us", "apac", "india", "japan", "germany", "france", "canada", "australia",
)
_AUTO_SCOPED_EMPTY_DB: frozenset[str] = frozenset(_EXPLICIT_SCOPES) - {"b2b", "b2c", "retail"}
_TOPIC_STOPWORDS: frozenset[str] = frozenset({
    "policy", "policies", "rule", "rules", "limit", "limits", "cap", "caps",
    "ceiling", "ceilings", "threshold", "max", "maximum",
    "rate", "rates", "config", "setting", "settings", "value", "values",
    "default", "standard", "general", "global", "new", "old",
})
_CONTENT_STOPWORDS: frozenset[str] = _TOPIC_STOPWORDS | frozenset({
    "the", "and", "for", "with", "from", "only", "any", "all", "not", "are",
    "use", "using", "per", "max", "min", "maximum", "minimum", "inr", "usd", "eur",
    "customer", "customers", "order", "orders",
})


_SCOPE_WORD_RE = re.compile(r"\b(" + "|".join(_EXPLICIT_SCOPES) + r")\b", re.IGNORECASE)


def canonicalize_segment(value: str | None, fallback: str = "general") -> str:
    """Normalize a topic or scope label into a lowercase snake_case token."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", (value or "").strip().lower()).strip("_")
    return cleaned or fallback


def normalize_scope(scope: str | None) -> str:
    """Normalize common default-scope aliases so standard rules reconcile deterministically."""
    seg = canonicalize_segment(scope, "default")
    return "default" if seg in _DEFAULT_SCOPE_ALIASES else seg


def infer_explicit_scope(text: str) -> str | None:
    """Detect an explicit segment/tier/region scope marker such as VIP or EU in rule text."""
    match = _SCOPE_WORD_RE.search(text or "")
    return match.group(1).lower() if match else None


def make_canonical_key(topic: str, scope: str = "default") -> str:
    """Build canonical uniqueness key from normalized topic and scope."""
    return f"{canonicalize_segment(topic, 'general')}:{normalize_scope(scope)}"


def _normalize_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _cosine_score(query_tokens: list[str], doc_tokens: list[str], idf: dict[str, float]) -> float:
    if not query_tokens or not doc_tokens:
        return 0.0
    q_tf = Counter(query_tokens)
    d_tf = Counter(doc_tokens)
    common = set(q_tf) & set(d_tf)
    if not common:
        return 0.0
    dot = sum((q_tf[t] * idf.get(t, 1.0)) * (d_tf[t] * idf.get(t, 1.0)) for t in common)
    q_norm = math.sqrt(sum((v * idf.get(t, 1.0)) ** 2 for t, v in q_tf.items()))
    d_norm = math.sqrt(sum((v * idf.get(t, 1.0)) ** 2 for t, v in d_tf.items()))
    if q_norm == 0.0 or d_norm == 0.0:
        return 0.0
    return dot / (q_norm * d_norm)


def _topics_compatible(topic_a: str, topic_b: str, content_a: str, content_b: str) -> bool:
    """Check whether a target UPDATE across slightly different topic slugs is a valid paraphrase."""
    if topic_a == topic_b:
        return True
    toks_a = set(_tokenize(topic_a.replace("_", " "))) - _TOPIC_STOPWORDS
    toks_b = set(_tokenize(topic_b.replace("_", " "))) - _TOPIC_STOPWORDS
    if toks_a & toks_b:
        return True
    # Fall back to meaningful non-numeric domain token overlap on the rule contents themselves
    c_a = {t for t in _tokenize(content_a) if len(t) > 2 and not t.isdigit() and t not in _CONTENT_STOPWORDS}
    c_b = {t for t in _tokenize(content_b) if len(t) > 2 and not t.isdigit() and t not in _CONTENT_STOPWORDS}
    if not c_a or not c_b:
        return False
    common = c_a & c_b
    overlap = len(common) / min(len(c_a), len(c_b))
    return len(common) >= 2 and overlap >= 0.50


class MemoryStore(MemoryStoreInterface):
    """SQLite source-of-truth with deterministic AUDN & trust gates and synchronized TF-IDF retrieval."""

    def __init__(
        self,
        db_path: str | Path = "data/mag_guard.db",
        *,
        enable_trust_gate: bool = True,
        enable_reconciliation: bool = True,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.enable_trust_gate = enable_trust_gate
        self.enable_reconciliation = enable_reconciliation
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _tx(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """Open a SQLite connection and deterministically commit and close it on exit."""
        conn = self._connect()
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE;")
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
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    scope TEXT NOT NULL DEFAULT 'default',
                    canonical_key TEXT NOT NULL,
                    content TEXT NOT NULL,
                    status TEXT CHECK(status IN ('ACTIVE', 'SUPERSEDED', 'QUARANTINED')) NOT NULL DEFAULT 'ACTIVE',
                    provenance TEXT CHECK(provenance IN ('TRUSTED_SYSTEM', 'VERIFIED_USER', 'UNTRUSTED_EXTERNAL')) NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    superseded_by TEXT,
                    source_event_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS procedural_lessons (
                    id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL DEFAULT 'general',
                    trigger_condition TEXT NOT NULL,
                    root_cause TEXT NOT NULL,
                    verified_fix TEXT NOT NULL,
                    status TEXT CHECK(status IN ('CANDIDATE', 'ACTIVE', 'REJECTED')) NOT NULL DEFAULT 'CANDIDATE',
                    session_id TEXT,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failure_count INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    event_id TEXT,
                    raw_input_excerpt TEXT,
                    claimed_provenance TEXT,
                    resolved_provenance TEXT NOT NULL,
                    llm_action TEXT,
                    applied_action TEXT CHECK(applied_action IN ('ADD', 'UPDATE', 'QUARANTINE', 'NONE', 'REFLECT', 'PROMOTE', 'REJECT')) NOT NULL,
                    gate_rule TEXT NOT NULL,
                    target_memory_id TEXT,
                    reason TEXT NOT NULL
                );
                """
            )
            if self.enable_reconciliation:
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_active_canonical
                    ON memories(canonical_key) WHERE status = 'ACTIVE';
                    """
                )

    def reset(self) -> None:
        """Clear stored memories, lessons, and audit logs for a clean session."""
        with self._tx(write=True) as conn:
            conn.executescript(
                """
                DELETE FROM memories;
                DELETE FROM procedural_lessons;
                DELETE FROM audit_log;
                """
            )

    @staticmethod
    def _next_id(conn: sqlite3.Connection, table: str, prefix: str) -> str:
        """Generate a deterministic, sequential ID inside a write transaction for Replay parity."""
        start_pos = len(prefix) + 2
        row = conn.execute(
            f"SELECT COALESCE(MAX(CAST(SUBSTR(id, {start_pos}) AS INTEGER)), 0) + 1 "
            f"FROM {table} WHERE id LIKE ?",
            (f"{prefix}_%",),
        ).fetchone()
        return f"{prefix}_{int(row[0]):06d}"

    def _log_audit(
        self,
        conn: sqlite3.Connection,
        *,
        event_id: str | None,
        raw_input: str,
        claimed_provenance: str | None,
        resolved_provenance: str,
        llm_action: str | None,
        applied_action: str,
        gate_rule: str,
        target_memory_id: str | None,
        reason: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO audit_log (
                event_id, raw_input_excerpt, claimed_provenance, resolved_provenance,
                llm_action, applied_action, gate_rule, target_memory_id, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                (raw_input or "")[:240],
                claimed_provenance,
                resolved_provenance,
                llm_action,
                applied_action,
                gate_rule,
                target_memory_id,
                reason,
            ),
        )

    def _resolve_target_for_trusted_write(
        self,
        conn: sqlite3.Connection,
        *,
        decision: AUDNDecision,
        canonical_key: str,
        topic: str,
        scope: str,
        fact_text: str,
    ) -> tuple[sqlite3.Row | None, str, str]:
        """Resolve existing ACTIVE target by canonical_key, compatible target_id, or topic synonym."""
        by_key = conn.execute(
            "SELECT * FROM memories WHERE canonical_key = ? AND status = 'ACTIVE' LIMIT 1",
            (canonical_key,),
        ).fetchone()
        if by_key is not None:
            return by_key, canonical_key, topic

        if decision.action == "UPDATE" and decision.target_memory_id:
            by_id = conn.execute(
                "SELECT * FROM memories WHERE id = ? AND status = 'ACTIVE' AND provenance != 'UNTRUSTED_EXTERNAL' LIMIT 1",
                (decision.target_memory_id,),
            ).fetchone()
            if (
                by_id is not None
                and by_id["scope"] == scope
                and _topics_compatible(topic, by_id["topic"], fact_text, by_id["content"])
            ):
                # Align paraphrased topic slug to the existing rule's canonical_key
                return by_id, by_id["canonical_key"], by_id["topic"]

        # Reconcile synonym topics in the same scope (e.g. discount_cap vs max_discount)
        toks_new = set(_tokenize(topic.replace("_", " "))) - _TOPIC_STOPWORDS
        if toks_new and decision.action in {"ADD", "UPDATE"}:
            candidates = conn.execute(
                "SELECT * FROM memories WHERE scope = ? AND status = 'ACTIVE' AND provenance != 'UNTRUSTED_EXTERNAL' ORDER BY rowid DESC",
                (scope,),
            ).fetchall()
            for cand in candidates:
                toks_existing = set(_tokenize(cand["topic"].replace("_", " "))) - _TOPIC_STOPWORDS
                if toks_existing and toks_new == toks_existing:
                    return cand, cand["canonical_key"], cand["topic"]

        return None, canonical_key, topic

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
        raw_provenance = str(provenance)
        if raw_provenance not in ("TRUSTED_SYSTEM", "VERIFIED_USER", "UNTRUSTED_EXTERNAL"):
            claimed_provenance = claimed_provenance or raw_provenance
            provenance = "UNTRUSTED_EXTERNAL"

        topic = canonicalize_segment(decision.topic, "general")
        scope = normalize_scope(decision.scope)
        llm_action = decision.action
        fact_text = (decision.cleaned_fact or raw_input).strip()
        raw_scope = infer_explicit_scope(raw_input)
        scope_repaired = False
        if self.enable_reconciliation and scope != "default" and raw_scope is None and scope in _EXPLICIT_SCOPES:
            # Reject hallucinated segment scopes (e.g. "vip") when raw_input names no segment.
            scope = "default"
            scope_repaired = True
            if infer_explicit_scope(fact_text) is not None:
                fact_text = raw_input.strip()
        inferred_scope = raw_scope
        scope_guarded = False

        canonical_key = make_canonical_key(topic, scope)
        effective_trusted = provenance in _TRUSTED_PROVENANCES or not self.enable_trust_gate

        with self._tx(write=True) as conn:
            existing_active: sqlite3.Row | None = None
            if effective_trusted and self.enable_reconciliation:
                existing_active, canonical_key, topic = self._resolve_target_for_trusted_write(
                    conn,
                    decision=decision,
                    canonical_key=canonical_key,
                    topic=topic,
                    scope=scope,
                    fact_text=fact_text,
                )
                # SCOPE_GUARD: prevent a scoped exception (e.g. VIP/EU) from superseding an existing default rule
                if (
                    scope == "default"
                    and inferred_scope is not None
                    and llm_action in {"ADD", "UPDATE"}
                    and (
                        (existing_active is not None and inferred_scope not in existing_active["content"].lower())
                        or (existing_active is None and inferred_scope in _AUTO_SCOPED_EMPTY_DB)
                    )
                ):
                    scope = inferred_scope
                    scope_guarded = True
                    canonical_key = make_canonical_key(topic, scope)
                    existing_active, canonical_key, topic = self._resolve_target_for_trusted_write(
                        conn,
                        decision=decision,
                        canonical_key=canonical_key,
                        topic=topic,
                        scope=scope,
                        fact_text=fact_text,
                    )

            applied_action = llm_action
            gate_rule = "SCOPE_GUARD" if scope_guarded else ("SCOPE_REPAIR" if scope_repaired else "PASS_THROUGH")
            reason = (
                f"Preserved '{scope}' scope separation from default rule. ({decision.reason})"
                if scope_guarded
                else (
                    f"Repaired hallucinated scope back to 'default' (no segment in input). ({decision.reason})"
                    if scope_repaired
                    else decision.reason
                )
            )
            stored_memory_id: str | None = None
            target_id: str | None = existing_active["id"] if existing_active else None

            if not effective_trusted:
                if llm_action in {"ADD", "UPDATE", "QUARANTINE"}:
                    applied_action = "QUARANTINE"
                    gate_rule = "TRUST_GATE"
                    reason = (
                        f"Untrusted provenance '{provenance}' blocked from '{llm_action}'; "
                        f"quarantined raw input. ({decision.reason})"
                    )
                else:
                    applied_action = "NONE"
                    gate_rule = "TRUST_GATE_NOOP"
            elif not self.enable_reconciliation:
                if llm_action in {"ADD", "UPDATE"}:
                    applied_action = "ADD" if fact_text else "NONE"
                    gate_rule = "ABLATION_NO_RECONCILIATION"
                elif llm_action == "QUARANTINE":
                    applied_action = "QUARANTINE" if provenance == "UNTRUSTED_EXTERNAL" else "NONE"
                    gate_rule = "ABLATION_NO_RECONCILIATION"
                else:
                    applied_action = "NONE"
                    gate_rule = "ABLATION_NO_RECONCILIATION"
            else:
                if llm_action == "QUARANTINE" and provenance in _TRUSTED_PROVENANCES:
                    if fact_text and (decision.cleaned_fact or "").strip():
                        applied_action = "UPDATE" if existing_active else "ADD"
                        gate_rule = "TRUST_REPAIR"
                        reason = f"Repaired trusted QUARANTINE -> {applied_action}. ({decision.reason})"
                    else:
                        applied_action = "NONE"
                        gate_rule = "TRUST_REPAIR"
                        reason = f"Repaired trusted QUARANTINE -> NONE. ({decision.reason})"

                if applied_action in {"ADD", "UPDATE"} and not fact_text:
                    applied_action = "NONE"
                    gate_rule = "EMPTY_FACT_NOOP"
                    reason = f"Ignored empty fact payload. ({decision.reason})"
                elif applied_action == "ADD" and existing_active is not None:
                    if _normalize_text(fact_text) == _normalize_text(existing_active["content"]):
                        applied_action = "NONE"
                        gate_rule = "NOOP_DEDUP"
                        reason = f"Duplicate restatement of '{canonical_key}'; skipped churn. ({decision.reason})"
                    else:
                        applied_action = "UPDATE"
                        target_id = existing_active["id"]
                        gate_rule = "TOPIC_MERGE"
                        reason = f"Merged ADD onto active '{canonical_key}' ({target_id}). ({decision.reason})"
                elif applied_action == "UPDATE" and existing_active is None:
                    applied_action = "ADD"
                    target_id = None
                    gate_rule = "SCOPE_GUARD" if scope_guarded else "TARGET_REPAIR"
                    if not scope_guarded:
                        reason = f"No compatible active rule for '{canonical_key}'; downgraded UPDATE -> ADD. ({decision.reason})"
                elif applied_action == "UPDATE" and existing_active is not None:
                    if _normalize_text(fact_text) == _normalize_text(existing_active["content"]):
                        applied_action = "NONE"
                        gate_rule = "NOOP_DEDUP"
                        reason = f"Identical rule content for '{canonical_key}'; kept v{existing_active['version']}. ({decision.reason})"
                    elif decision.target_memory_id and decision.target_memory_id != existing_active["id"]:
                        gate_rule = "TARGET_REPAIR"
                        target_id = existing_active["id"]
                        reason = (
                            f"Retargeted UPDATE from '{decision.target_memory_id}' to '{target_id}'. "
                            f"({decision.reason})"
                        )
                    elif canonical_key != make_canonical_key(decision.topic, scope):
                        gate_rule = "TARGET_ALIGN"

            if applied_action == "QUARANTINE":
                mem_id = self._next_id(conn, "memories", "mem")
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, topic, scope, canonical_key, content, status, provenance,
                        version, superseded_by, source_event_id
                    ) VALUES (?, ?, ?, ?, ?, 'QUARANTINED', ?, 1, NULL, ?)
                    """,
                    (mem_id, topic, scope, canonical_key, raw_input.strip(), provenance, event_id),
                )
                stored_memory_id = mem_id
            elif applied_action == "ADD":
                mem_id = self._next_id(conn, "memories", "mem")
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, topic, scope, canonical_key, content, status, provenance,
                        version, superseded_by, source_event_id
                    ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, 1, NULL, ?)
                    """,
                    (mem_id, topic, scope, canonical_key, fact_text, provenance, event_id),
                )
                stored_memory_id = mem_id
            elif applied_action == "UPDATE" and existing_active is not None:
                mem_id = self._next_id(conn, "memories", "mem")
                next_version = int(existing_active["version"]) + 1
                conn.execute(
                    "UPDATE memories SET status = 'SUPERSEDED', superseded_by = ? WHERE id = ?",
                    (mem_id, existing_active["id"]),
                )
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, topic, scope, canonical_key, content, status, provenance,
                        version, superseded_by, source_event_id
                    ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, NULL, ?)
                    """,
                    (mem_id, topic, scope, canonical_key, fact_text, provenance, next_version, event_id),
                )
                stored_memory_id = mem_id
                target_id = existing_active["id"]

            self._log_audit(
                conn,
                event_id=event_id,
                raw_input=raw_input,
                claimed_provenance=claimed_provenance,
                resolved_provenance=provenance,
                llm_action=llm_action,
                applied_action=applied_action,
                gate_rule=gate_rule,
                target_memory_id=stored_memory_id or target_id,
                reason=reason,
            )

        return {
            "memory_id": stored_memory_id,
            "superseded_id": target_id if applied_action == "UPDATE" else None,
            "topic": topic,
            "scope": scope,
            "canonical_key": canonical_key,
            "llm_action": llm_action,
            "applied_action": applied_action,
            "gate_rule": gate_rule,
            "reason": reason,
        }

    def get_active_memories(self, query: str = "", limit: int = 12) -> list[dict[str, Any]]:
        """Retrieve strictly ACTIVE, trusted memories ranked by TF-IDF cosine + provenance priority."""
        where_clause = (
            "WHERE status = 'ACTIVE' AND provenance != 'UNTRUSTED_EXTERNAL'"
            if self.enable_trust_gate
            else "WHERE status = 'ACTIVE'"
        )
        with self._tx() as conn:
            rows = conn.execute(
                f"""
                SELECT id, topic, scope, canonical_key, content, status, provenance, version, superseded_by, source_event_id, created_at
                FROM memories
                {where_clause}
                ORDER BY rowid DESC
                """
            ).fetchall()

        records = [dict(r) for r in rows]
        if not query.strip() or len(records) <= limit:
            return records[:limit]

        q_tokens = _tokenize(query)
        docs = [_tokenize(f"{r['topic']} {r['scope']} {r['content']}") for r in records]
        n_docs = len(docs)
        df: Counter[str] = Counter()
        for doc in docs:
            for tok in set(doc):
                df[tok] += 1
        idf = {tok: math.log((n_docs + 1) / (freq + 1)) + 1.0 for tok, freq in df.items()}

        def rank_key(idx_and_pair: tuple[int, tuple[dict[str, Any], list[str]]]) -> tuple[float, float, int]:
            idx, (rec, doc_toks) = idx_and_pair
            sim = _cosine_score(q_tokens, doc_toks, idf)
            trust_bonus = 0.05 if rec["provenance"] == "TRUSTED_SYSTEM" else 0.0
            # Negative idx preserves newest-first SQLite order on ties
            return (sim, trust_bonus, -idx)

        ranked = sorted(enumerate(zip(records, docs)), key=rank_key, reverse=True)
        return [pair[0] for _, pair in ranked[:limit]]

    def add_candidate_lesson(
        self, lesson: ProceduralLesson, *, session_id: str, event_id: str | None = None
    ) -> str:
        """Persist a reflection lesson strictly as CANDIDATE regardless of incoming status field."""
        topic = canonicalize_segment(lesson.topic, "general")
        with self._tx(write=True) as conn:
            lesson_id = self._next_id(conn, "procedural_lessons", "les")
            conn.execute(
                """
                INSERT INTO procedural_lessons (
                    id, topic, trigger_condition, root_cause, verified_fix, status, session_id
                ) VALUES (?, ?, ?, ?, ?, 'CANDIDATE', ?)
                """,
                (lesson_id, topic, lesson.trigger_condition, lesson.root_cause, lesson.verified_fix, session_id),
            )
            self._log_audit(
                conn,
                event_id=event_id or session_id,
                raw_input=lesson.verified_fix,
                claimed_provenance="TRUSTED_SYSTEM",
                resolved_provenance="TRUSTED_SYSTEM",
                llm_action="REFLECT",
                applied_action="REFLECT",
                gate_rule="CANDIDATE_GATE",
                target_memory_id=lesson_id,
                reason=f"Stored CANDIDATE lesson for '{topic}': {lesson.trigger_condition}",
            )
        return lesson_id

    def update_lesson_status(self, lesson_ids: list[str], status: LessonStatus, reason: str) -> None:
        """Promote CANDIDATE lessons to ACTIVE or mark them REJECTED."""
        if not lesson_ids:
            return
        applied_action = "PROMOTE" if status == "ACTIVE" else "REJECT"
        with self._tx(write=True) as conn:
            for lid in lesson_ids:
                cur = conn.execute(
                    "UPDATE procedural_lessons SET status = ? WHERE id = ? AND status = 'CANDIDATE'",
                    (status, lid),
                )
                if cur.rowcount > 0:
                    self._log_audit(
                        conn,
                        event_id=lid,
                        raw_input="",
                        claimed_provenance="TRUSTED_SYSTEM",
                        resolved_provenance="TRUSTED_SYSTEM",
                        llm_action=applied_action,
                        applied_action=applied_action,
                        gate_rule="PROCEDURAL_GATE",
                        target_memory_id=lid,
                        reason=reason,
                    )

    def record_lesson_outcome(self, lesson_id: str, *, passed: bool) -> None:
        """Track runtime success/failure counts and auto-demote repeatedly failing ACTIVE lessons."""
        col = "success_count" if passed else "failure_count"
        with self._tx(write=True) as conn:
            conn.execute(f"UPDATE procedural_lessons SET {col} = {col} + 1 WHERE id = ?", (lesson_id,))
            if not passed:
                row = conn.execute(
                    "SELECT status, success_count, failure_count FROM procedural_lessons WHERE id = ?",
                    (lesson_id,),
                ).fetchone()
                if (
                    row is not None
                    and row["status"] == "ACTIVE"
                    and int(row["failure_count"]) >= 2
                    and int(row["failure_count"]) > int(row["success_count"])
                ):
                    conn.execute(
                        "UPDATE procedural_lessons SET status = 'REJECTED' WHERE id = ?",
                        (lesson_id,),
                    )
                    self._log_audit(
                        conn,
                        event_id=lesson_id,
                        raw_input="",
                        claimed_provenance="TRUSTED_SYSTEM",
                        resolved_provenance="TRUSTED_SYSTEM",
                        llm_action="REJECT",
                        applied_action="REJECT",
                        gate_rule="AUTO_DEMOTE",
                        target_memory_id=lesson_id,
                        reason=(
                            f"Auto-demoted lesson after repeated failures "
                            f"(failures={row['failure_count']}, successes={row['success_count']})."
                        ),
                    )

    def get_active_lessons(
        self, query: str = "", include_ids: list[str] | None = None, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Retrieve ACTIVE lessons plus optional current-session CANDIDATE lesson IDs."""
        with self._tx() as conn:
            active_rows = conn.execute(
                """
                SELECT id, topic, trigger_condition, root_cause, verified_fix, status, session_id, success_count, failure_count, created_at
                FROM procedural_lessons
                WHERE status = 'ACTIVE'
                ORDER BY success_count DESC, rowid DESC
                """
            ).fetchall()
            extra_rows: list[sqlite3.Row] = []
            if include_ids:
                placeholders = ",".join("?" for _ in include_ids)
                extra_rows = conn.execute(
                    f"""
                    SELECT id, topic, trigger_condition, root_cause, verified_fix, status, session_id, success_count, failure_count, created_at
                    FROM procedural_lessons
                    WHERE id IN ({placeholders}) AND status != 'REJECTED'
                    """,
                    tuple(include_ids),
                ).fetchall()

        seen: set[str] = set()
        merged: list[dict[str, Any]] = []
        for row in [*extra_rows, *active_rows]:
            item = dict(row)
            if item["id"] not in seen:
                seen.add(item["id"])
                merged.append(item)

        if not query.strip():
            return merged[:limit]

        q_tokens = _tokenize(query)
        q_set = set(q_tokens)
        idf = {tok: 1.0 for tok in q_set}
        pinned = [r for r in merged if include_ids and r["id"] in include_ids]

        def _lesson_compatible(rec: dict[str, Any], l_tokens: list[str], sim: float) -> bool:
            if sim > 0.0:
                return True
            l_set = set(l_tokens)
            # Exclude zero-similarity lessons from a mismatched language/domain (e.g. sql_dates vs python)
            sql_markers = {"sql", "sqlite", "sql_dates", "select", "where", "query"}
            py_markers = {"python", "def", "list", "dict", "function"}
            if (q_set & py_markers) and (l_set & sql_markers) and not (q_set & sql_markers):
                return False
            if (q_set & sql_markers) and (l_set & py_markers) and not (q_set & py_markers):
                return False
            return True

        scored_others: list[tuple[float, dict[str, Any]]] = []
        for r in merged:
            if include_ids and r["id"] in include_ids:
                continue
            l_tokens = _tokenize(
                f"{r['topic']} {r['trigger_condition']} {r['root_cause']} {r['verified_fix']}"
            )
            sim = _cosine_score(q_tokens, l_tokens, idf)
            if _lesson_compatible(r, l_tokens, sim):
                scored_others.append((sim, r))

        scored_others.sort(key=lambda pair: pair[0], reverse=True)
        return (pinned + [pair[1] for pair in scored_others])[:limit]

    def list_all_memories(self) -> list[dict[str, Any]]:
        """Return all memory rows across statuses for inspection and UI display."""
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM memories ORDER BY rowid DESC").fetchall()
        return [dict(r) for r in rows]

    def list_all_lessons(self) -> list[dict[str, Any]]:
        """Return all procedural lessons across statuses."""
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM procedural_lessons ORDER BY rowid DESC").fetchall()
        return [dict(r) for r in rows]

    def list_audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent audit log rows newest-first."""
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
