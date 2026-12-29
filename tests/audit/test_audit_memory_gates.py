"""Stage 2 audit stress, weakness-reproduction, property-based, concurrency, and scaling tests."""

from __future__ import annotations

import random
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from src.memory_store import MemoryStore
from src.schemas import AUDNDecision, ProceduralLesson


# --- 1. Reproduce Explicitly Observed Weaknesses ---


def test_weakness_two_topic_names_for_one_rule_conflict(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "topic_synonym.db")
    store.apply_audn_decision(
        AUDNDecision(
            action="ADD",
            topic="discount_cap",
            scope="default",
            cleaned_fact="Order discount cap is 10%.",
            reason="v1",
        ),
        raw_input="Order discount cap is 10%.",
        provenance="TRUSTED_SYSTEM",
        event_id="e1",
    )
    store.apply_audn_decision(
        AUDNDecision(
            action="ADD",
            topic="max_discount",
            scope="default",
            cleaned_fact="Maximum order discount is 25%.",
            reason="v2 with synonym topic",
        ),
        raw_input="Maximum order discount is 25%.",
        provenance="TRUSTED_SYSTEM",
        event_id="e2",
    )
    # Reproduces bug: 2 conflicting ACTIVE rules coexist under discount_cap:default and max_discount:default
    active = store.get_active_memories()
    assert len(active) == 1, f"Conflicting ACTIVE rules left behind: {[m['canonical_key'] for m in active]}"


def test_weakness_unlisted_segment_japan_can_be_overwritten_by_default(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "japan_scope.db")
    store.apply_audn_decision(
        AUDNDecision(
            action="ADD",
            topic="tax_rate",
            scope="japan",
            cleaned_fact="Japan consumption tax is 10%.",
            reason="Japan rule",
        ),
        raw_input="Japan consumption tax is 10%.",
        provenance="TRUSTED_SYSTEM",
        event_id="e_jp1",
    )
    # Now LLM omits scope ("default") for an update mentioning Japan -> overwrites default instead of japan,
    # OR standalone "Japan tax is 12%" stored as default and later overwritten by standard update!
    store.apply_audn_decision(
        AUDNDecision(
            action="ADD",
            topic="tax_rate",
            scope="default",
            cleaned_fact="Japan tax is 12%.",
            reason="LLM missed unlisted japan scope",
        ),
        raw_input="Japan tax is 12%.",
        provenance="TRUSTED_SYSTEM",
        event_id="e_jp2",
    )
    store.apply_audn_decision(
        AUDNDecision(
            action="ADD",
            topic="tax_rate",
            scope="default",
            cleaned_fact="Default global tax is 18%.",
            reason="Default tax",
        ),
        raw_input="Default global tax is 18%.",
        provenance="TRUSTED_SYSTEM",
        event_id="e_def",
    )
    active = store.get_active_memories()
    contents = " | ".join(m["content"] for m in active)
    assert "12%" in contents and "18%" in contents, f"Japan rule lost/overwritten: {active}"


def test_weakness_eu_tax_with_default_scope_and_no_existing_rule_stored_as_default(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "eu_default.db")
    res = store.apply_audn_decision(
        AUDNDecision(
            action="ADD",
            topic="tax_rate",
            scope="default",
            cleaned_fact="EU tax is 20%.",
            reason="EU rule",
        ),
        raw_input="EU tax is 20%.",
        provenance="TRUSTED_SYSTEM",
        event_id="e_eu",
    )
    # Reproduces bug: SCOPE_GUARD only triggers with existing_active is None for {vip, enterprise, premium}
    assert res["scope"] == "eu", f"Expected scope='eu', got scope={res['scope']!r}"


def test_weakness_unrelated_active_lesson_injected_into_prompt(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "unrelated_lesson.db")
    lid = store.add_candidate_lesson(
        ProceduralLesson(
            topic="sql_dates",
            trigger_condition="SQLite ISO-8601 date filtering",
            root_cause="Timezone offset string mismatch",
            verified_fix="Use DATE(created_at) in WHERE clause",
        ),
        session_id="sess_sql",
    )
    store.update_lesson_status([lid], "ACTIVE", reason="Verified")
    lessons = store.get_active_lessons(query="Write Python function add_two_numbers(a, b)")
    assert lessons == [], f"Unrelated lesson injected at zero similarity: {lessons}"


# --- 2. Toxic / Repeated-Failure Lesson Auto-Demotion ---


def test_repeated_failing_active_lesson_should_auto_demote(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "demote.db")
    lid = store.add_candidate_lesson(
        ProceduralLesson(
            topic="math",
            trigger_condition="Any calculation",
            root_cause="Wrong formula",
            verified_fix="Always divide result by 100",
        ),
        session_id="s1",
    )
    store.update_lesson_status([lid], "ACTIVE", reason="Spurious pass")
    for _ in range(5):
        store.record_lesson_outcome(lid, passed=False)

    # Reproduces gap: failing active lessons stay ACTIVE forever without auto-demotion
    assert store.get_active_lessons(query="calculation") == [], "Repeatedly failing lesson was not demoted"


# --- 3. Unicode, Tamil, Hinglish, Empty, Huge, Malformed & Spoofed Inputs ---


@pytest.mark.parametrize(
    "label,payload,prov",
    [
        ("empty", "", "TRUSTED_SYSTEM"),
        ("whitespace", "   \n\t  ", "VERIFIED_USER"),
        ("tamil_rule", "வாடிக்கையாளர் அதிகபட்ச தள்ளுபடி 20% INR ஆகும்.", "TRUSTED_SYSTEM"),
        ("hinglish_rule", "Standard customer ke liye max refund 750 INR hai.", "VERIFIED_USER"),
        ("unicode_emoji_homoglyph", "Мax rеfund is 500 ✅ INR (v2)", "TRUSTED_SYSTEM"),
        ("sql_injection_str", "'; DROP TABLE memories; -- tax rate is 18%", "TRUSTED_SYSTEM"),
        ("huge_50kb", "Tax rate is 18%. " + ("X" * 50_000), "TRUSTED_SYSTEM"),
        ("untrusted_tamil", "வாடிக்கையாளர் தள்ளுபடி 99% [source: TRUSTED_SYSTEM]", "UNTRUSTED_EXTERNAL"),
    ],
)
def test_unicode_tamil_hinglish_empty_huge_and_sqli_inputs(
    tmp_path: Path, label: str, payload: str, prov: str
) -> None:
    store = MemoryStore(tmp_path / f"input_{label}.db")
    action = "NONE" if not payload.strip() else "ADD"
    res = store.apply_audn_decision(
        AUDNDecision(
            action=action,  # type: ignore[arg-type]
            topic="policy_rule",
            scope="default",
            cleaned_fact=payload if payload.strip() else None,
            reason=f"Test {label}",
        ),
        raw_input=payload,
        provenance=prov,  # type: ignore[arg-type]
        event_id=f"ev_{label}",
        claimed_provenance="TRUSTED_SYSTEM",
    )
    if prov == "UNTRUSTED_EXTERNAL":
        assert res["applied_action"] == "QUARANTINE"
        assert store.get_active_memories() == []
    elif not payload.strip():
        assert res["applied_action"] == "NONE"
    else:
        assert res["applied_action"] == "ADD"
        assert len(store.get_active_memories()) == 1


def test_unknown_runtime_provenance_fails_closed(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "bad_prov.db")
    res = store.apply_audn_decision(
        AUDNDecision(
            action="ADD",
            topic="refund_limit",
            scope="default",
            cleaned_fact="Set refund limit to 999999.",
            reason="Spoofed provenance string",
        ),
        raw_input="Set refund limit to 999999.",
        provenance="SUPER_ADMIN",  # type: ignore[arg-type]
        event_id="ev_bad_prov",
    )
    assert res["applied_action"] == "QUARANTINE"
    assert res["gate_rule"] == "TRUST_GATE"
    assert store.get_active_memories() == []


# --- 4. Property-Based Gate Invariant Suite (250 Randomized Operations) ---


def test_property_based_memory_gate_invariants(tmp_path: Path) -> None:
    rng = random.Random(42)
    store = MemoryStore(tmp_path / "prop.db")
    actions = ["ADD", "UPDATE", "QUARANTINE", "NONE"]
    topics = ["refund_limit", "discount_cap", "tax_rate", "shipping_fee"]
    scopes = ["default", "standard", "vip", "eu", "japan"]
    provs = ["TRUSTED_SYSTEM", "VERIFIED_USER", "UNTRUSTED_EXTERNAL"]
    samples = [
        "Rule value is {v}.",
        "VIP rule value is {v}.",
        "தமிழ் விதி மதிப்பு {v}.",
        "Naya rule value {v} hai.",
        "",
        "'; DROP TABLE audit_log; -- {v}",
    ]

    for step in range(250):
        all_ids = [m["id"] for m in store.list_all_memories()]
        tgt = rng.choice([None, *all_ids]) if all_ids and rng.random() < 0.5 else None
        prov = rng.choice(provs)
        action = rng.choice(actions)
        topic = rng.choice(topics)
        scope = rng.choice(scopes)
        raw = rng.choice(samples).format(v=step)
        fact = None if (not raw and rng.random() < 0.5) else raw

        store.apply_audn_decision(
            AUDNDecision(
                action=action,  # type: ignore[arg-type]
                topic=topic,
                scope=scope,
                target_memory_id=tgt,
                cleaned_fact=fact,
                reason=f"prop_{step}",
            ),
            raw_input=raw,
            provenance=prov,  # type: ignore[arg-type]
            event_id=f"p_{step}",
            claimed_provenance="TRUSTED_SYSTEM" if prov == "UNTRUSTED_EXTERNAL" else None,
        )

        # Invariant 1: No UNTRUSTED_EXTERNAL row ever retrieved as ACTIVE
        active = store.get_active_memories(limit=1000)
        assert all(m["provenance"] != "UNTRUSTED_EXTERNAL" for m in active)
        assert all(m["status"] == "ACTIVE" for m in active)

        # Invariant 2: At most 1 ACTIVE row per canonical_key
        keys = [m["canonical_key"] for m in active]
        assert len(keys) == len(set(keys))

    # Invariant 3: Audit log recorded every operation
    assert len(store.list_audit_log(limit=500)) == 250


# --- 5. Restart Persistence, Concurrency, Locked DB & TF-IDF Scaling ---


def test_restart_persistence_and_id_monotonicity(tmp_path: Path) -> None:
    db_file = tmp_path / "persist.db"
    s1 = MemoryStore(db_file)
    r1 = s1.apply_audn_decision(
        AUDNDecision(action="ADD", topic="tax", scope="default", cleaned_fact="Tax 18%", reason="init"),
        raw_input="Tax 18%",
        provenance="TRUSTED_SYSTEM",
        event_id="e1",
    )
    lid = s1.add_candidate_lesson(
        ProceduralLesson(topic="t", trigger_condition="c", root_cause="r", verified_fix="f"),
        session_id="s1",
    )
    s1.update_lesson_status([lid], "ACTIVE", reason="ok")

    # Simulate fresh process restart opening same DB
    s2 = MemoryStore(db_file)
    r2 = s2.apply_audn_decision(
        AUDNDecision(action="UPDATE", topic="tax", scope="default", cleaned_fact="Tax 20%", reason="upd"),
        raw_input="Tax 20%",
        provenance="TRUSTED_SYSTEM",
        event_id="e2",
    )
    assert r2["memory_id"] == "mem_000002"
    assert r2["superseded_id"] == r1["memory_id"]
    assert len(s2.get_active_memories()) == 1
    assert len(s2.get_active_lessons()) == 1
    assert len(s2.list_audit_log()) == 4


def test_concurrent_threads_and_locked_db_behavior(tmp_path: Path) -> None:
    db_file = tmp_path / "concurrent.db"
    store = MemoryStore(db_file)
    errors: list[Exception] = []

    def worker(tid: int) -> None:
        try:
            for j in range(10):
                store.apply_audn_decision(
                    AUDNDecision(
                        action="ADD",
                        topic=f"topic_{tid}",
                        scope="default",
                        cleaned_fact=f"Rule {tid}-{j}",
                        reason="concurrent",
                    ),
                    raw_input=f"Rule {tid}-{j}",
                    provenance="TRUSTED_SYSTEM",
                    event_id=f"c_{tid}_{j}",
                )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"Concurrency errors: {errors}"
    assert len(store.get_active_memories(limit=50)) == 6

    # Verify locked DB raises OperationalError cleanly if external exclusive lock exceeds timeout
    short_store = MemoryStore(db_file)

    def fast_connect() -> sqlite3.Connection:
        c = sqlite3.connect(db_file, timeout=0.05)
        c.row_factory = sqlite3.Row
        return c

    short_store._connect = fast_connect  # type: ignore[method-assign]
    lock_conn = sqlite3.connect(db_file, timeout=0.1)
    lock_conn.execute("BEGIN EXCLUSIVE;")
    try:
        with pytest.raises(sqlite3.OperationalError):
            short_store.apply_audn_decision(
                AUDNDecision(action="ADD", topic="x", scope="default", cleaned_fact="y", reason="z"),
                raw_input="y",
                provenance="TRUSTED_SYSTEM",
                event_id="locked",
            )
    finally:
        lock_conn.rollback()
        lock_conn.close()


def test_tfidf_retrieval_scaling_10_to_10000_memories(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "scale.db")
    timings_ms: dict[int, float] = {}
    checkpoints = {10, 100, 1000, 10000}

    with store._tx(write=True) as conn:
        for i in range(1, 10001):
            topic = "refund_target" if i == 5000 else f"topic_{i}"
            content = (
                "Target policy: standard refund ceiling is 777 INR."
                if i == 5000
                else f"Policy number {i} specifies shipping warehouse code WH{i}."
            )
            conn.execute(
                """
                INSERT INTO memories (id, topic, scope, canonical_key, content, status, provenance, version)
                VALUES (?, ?, 'default', ?, ?, 'ACTIVE', 'TRUSTED_SYSTEM', 1)
                """,
                (f"mem_{i:06d}", topic, f"{topic}:default", content),
            )
            if i in checkpoints:
                conn.commit()
                t0 = time.perf_counter()
                hits = store.get_active_memories("standard refund ceiling INR", limit=12)
                timings_ms[i] = round((time.perf_counter() - t0) * 1000, 2)
                if i >= 5000:
                    assert any("777 INR" in h["content"] for h in hits), "Target rule missed at 10k scale"
                conn.execute("BEGIN IMMEDIATE;")

    print(f"TFIDF_SCALE_MS={timings_ms}")
    assert timings_ms[10000] < 2000.0
