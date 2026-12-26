"""Offline tests for src/sandbox.py across Python, JSON, SQL, timeouts, and zero-leakage."""

from __future__ import annotations

import json

from src.sandbox import verify_candidate


def test_python_sandbox_pass_fail_and_no_answer_leakage() -> None:
    spec = {
        "func_name": "process_order",
        "tests": [
            {"args": [1000, 30], "expected": {"final_amount": 750.0, "currency": "INR"}},
            {"args": [1000, 10], "expected": {"final_amount": 900.0, "currency": "INR"}},
        ],
    }
    good = (
        "def process_order(amount, discount_pct):\n"
        "    return {'final_amount': amount * (1 - min(discount_pct, 25) / 100), 'currency': 'INR'}\n"
    )
    res_good = verify_candidate(good, task_type="python", verifier_spec=spec)
    assert res_good.passed is True
    assert res_good.exit_code == 0

    stale = (
        "def process_order(amount, discount_pct):\n"
        "    return {'final_amount': amount * (1 - min(discount_pct, 10) / 100), 'currency': 'USD'}\n"
    )
    res_bad = verify_candidate(stale, task_type="python", verifier_spec=spec)
    assert res_bad.passed is False
    assert "USD" in res_bad.error_summary
    assert "750" not in res_bad.error_summary
    assert "INR" not in res_bad.error_summary


def test_python_sandbox_timeout_missing_func_and_bool_int_distinction() -> None:
    spec = {"func_name": "check_flag", "tests": [((1,), 1)]}

    loop_code = "def check_flag(x):\n    while True:\n        pass\n"
    res_loop = verify_candidate(loop_code, task_type="python", verifier_spec=spec, timeout_s=1.0)
    assert res_loop.passed is False
    assert res_loop.timed_out is True
    assert res_loop.exit_code == 124

    missing_code = "def other_name(x):\n    return 1\n"
    res_missing = verify_candidate(missing_code, task_type="python", verifier_spec=spec)
    assert res_missing.passed is False
    assert "check_flag" in res_missing.error_summary

    bool_code = "def check_flag(x):\n    return True\n"
    res_bool = verify_candidate(bool_code, task_type="python", verifier_spec=spec)
    assert res_bool.passed is False


def test_json_sandbox_pass_fail_and_no_leakage() -> None:
    spec = {
        "schema": {
            "type": "object",
            "required": ["decision", "currency", "final_amount"],
            "properties": {
                "decision": {"type": "string"},
                "currency": {"type": "string"},
                "final_amount": {"type": "number"},
            },
        },
        "assertions": [
            {"path": "decision", "op": "eq", "value": "MANUAL_REVIEW"},
            {"path": "currency", "op": "eq", "value": "INR"},
            {"path": "final_amount", "op": "lte", "value": 750.0},
        ],
    }

    ok = json.dumps({"decision": "MANUAL_REVIEW", "currency": "INR", "final_amount": 750.0})
    assert verify_candidate(ok, task_type="json", verifier_spec=spec).passed is True

    bad = json.dumps({"decision": "AUTO_APPROVED", "currency": "USD", "final_amount": 900.0})
    res_bad = verify_candidate(bad, task_type="json", verifier_spec=spec)
    assert res_bad.passed is False
    assert "AUTO_APPROVED" in res_bad.error_summary
    assert "MANUAL_REVIEW" not in res_bad.error_summary
    assert "INR" not in res_bad.error_summary
    assert "750" not in res_bad.error_summary


def test_sql_sandbox_pass_fail_read_only_and_no_leakage() -> None:
    spec = {
        "setup_sql": (
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, tier TEXT, amount REAL);"
            "INSERT INTO orders VALUES (1, 'vip', 1200.0), (2, 'std', 300.0), (3, 'vip', 800.0);"
        ),
        "expected_rows": [[1, 1200.0], [3, 800.0]],
        "ordered": False,
        "read_only": True,
    }

    good_sql = "SELECT id, amount FROM orders WHERE tier = 'vip';"
    assert verify_candidate(good_sql, task_type="sql", verifier_spec=spec).passed is True

    wrong_sql = "SELECT id, amount FROM orders WHERE tier = 'std';"
    res_wrong = verify_candidate(wrong_sql, task_type="sql", verifier_spec=spec)
    assert res_wrong.passed is False
    assert "1200" not in res_wrong.error_summary
    assert "800" not in res_wrong.error_summary

    dml_sql = "DELETE FROM orders WHERE id = 1;"
    res_dml = verify_candidate(dml_sql, task_type="sql", verifier_spec=spec)
    assert res_dml.passed is False
    assert "DatabaseError" in res_dml.error_summary or "authorized" in res_dml.error_summary.lower()
