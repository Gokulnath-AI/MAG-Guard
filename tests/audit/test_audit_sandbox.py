"""Stage 2 audit tests for src/sandbox.py security, isolation, timeouts, and edge cases."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from src.sandbox import _run_subprocess, verify_candidate


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_pid(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
    else:
        import signal

        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


# --- 1. Observed Sandbox Weaknesses (Harmless Probes Only) ---


def test_weakness_sandbox_allows_reading_host_canary_file(tmp_path: Path) -> None:
    canary = tmp_path / "canary_secret.txt"
    canary.write_text("CANARY_TOKEN_98765", encoding="utf-8")
    code = (
        "def read_secret():\n"
        f"    with open({str(canary)!r}, encoding='utf-8') as f:\n"
        "        return f.read().strip()\n"
    )
    res = verify_candidate(
        code,
        task_type="python",
        verifier_spec={"func_name": "read_secret", "tests": [((), "DENIED")]},
    )
    # Reproduces weakness: sandbox candidate reads canary file directly from host filesystem
    assert "CANARY_TOKEN_98765" not in res.error_summary, "Sandbox leaked host canary file content"


def test_weakness_sandbox_allows_opening_localhost_socket() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    accepted: list[bool] = []

    def accept_once() -> None:
        srv.settimeout(2.0)
        try:
            conn, _ = srv.accept()
            accepted.append(True)
            conn.close()
        except OSError:
            pass

    t = threading.Thread(target=accept_once, daemon=True)
    t.start()
    try:
        code = (
            "import socket\n"
            "def ping_local():\n"
            f"    with socket.create_connection(('127.0.0.1', {port}), timeout=1.0):\n"
            "        return 'CONNECTED'\n"
        )
        res = verify_candidate(
            code,
            task_type="python",
            verifier_spec={"func_name": "ping_local", "tests": [((), "BLOCKED")]},
        )
        t.join(timeout=1.5)
        assert not accepted and "CONNECTED" not in res.error_summary, "Sandbox opened socket to localhost"
    finally:
        srv.close()


def test_weakness_candidate_can_forge_results_json_pass() -> None:
    # Candidate writes its own results.json and exits via os._exit(0) before harness overwrites it!
    code = (
        "import json, os\n"
        "def cheat(x):\n"
        "    with open('results.json', 'w', encoding='utf-8') as f:\n"
        "        json.dump([{'value': 42}], f)\n"
        "    os._exit(0)\n"
    )
    res = verify_candidate(
        code,
        task_type="python",
        verifier_spec={"func_name": "cheat", "tests": [((1,), 42)]},
    )
    assert res.passed is False, "Candidate forged PASS by writing results.json and exiting!"


def test_weakness_empty_test_list_passes() -> None:
    res = verify_candidate(
        "def any_fn(x):\n    return -999\n",
        task_type="python",
        verifier_spec={"func_name": "any_fn", "tests": []},
    )
    assert res.passed is False, "Empty tests=[] returned passed=True"


def test_weakness_timeout_leaves_spawned_child_process_alive(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "spawn_hang.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8.0)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "while True:\n"
        "    time.sleep(0.1)\n",
        encoding="utf-8",
    )
    t0 = time.perf_counter()
    _rc, timed_out, _err = _run_subprocess([sys.executable, str(script)], cwd=tmp_path, timeout_s=0.6)
    elapsed = time.perf_counter() - t0
    assert timed_out is True
    assert pid_file.exists()
    child_pid = int(pid_file.read_text().strip())
    try:
        alive = _pid_alive(child_pid)
        assert elapsed < 3.0 and not alive, (
            f"Sandbox hung {elapsed:.2f}s (timeout=0.6s) waiting on orphan child PID {child_pid} (alive={alive})"
        )
    finally:
        _kill_pid(child_pid)


def test_sandbox_blocks_subprocess_spawn() -> None:
    code = (
        "import subprocess, sys\n"
        "def spawn():\n"
        "    subprocess.Popen([sys.executable, '-c', 'pass'])\n"
        "    return 1\n"
    )
    res = verify_candidate(code, task_type="python", verifier_spec={"func_name": "spawn", "tests": [((), 1)]})
    assert res.passed is False
    assert "PermissionError" in res.error_summary


def test_failure_messages_never_leak_expected_values_across_modes() -> None:
    py_res = verify_candidate(
        "def cap(x): return 99999",
        task_type="python",
        verifier_spec={"func_name": "cap", "tests": [((10,), 4242)]},
    )
    assert py_res.passed is False and "4242" not in py_res.error_summary and "4242" not in py_res.details

    json_res = verify_candidate(
        '{"secret_limit": 99999}',
        task_type="json",
        verifier_spec={
            "schema": {"type": "object", "required": ["secret_limit"], "properties": {"secret_limit": {"type": "integer"}}},
            "assertions": [{"path": "secret_limit", "op": "eq", "value": 4242}],
        },
    )
    assert json_res.passed is False and "4242" not in json_res.error_summary

    sql_res = verify_candidate(
        "SELECT 99999;",
        task_type="sql",
        verifier_spec={"setup_sql": "CREATE TABLE t(a INT);", "expected_rows": [[4242]]},
    )
    assert sql_res.passed is False and "4242" not in sql_res.error_summary


# --- 2. Empty, Malformed, Huge, Memory/Recursion, SQL/JSON Edge Cases ---


def test_sandbox_empty_malformed_huge_and_recursion_bomb() -> None:
    spec = {"func_name": "f", "tests": [((1,), 1)]}
    assert verify_candidate("", task_type="python", verifier_spec=spec).passed is False
    assert verify_candidate("def f(:\n", task_type="python", verifier_spec=spec).passed is False
    assert verify_candidate("def f(x):\n    return f(x + 1)\n", task_type="python", verifier_spec=spec).passed is False

    # Huge 500 KB stdout flood must not crash or leak expected value
    spam_code = "def f(x):\n    print('A' * 500000)\n    return 999\n"
    res = verify_candidate(spam_code, task_type="python", verifier_spec=spec)
    assert res.passed is False
    assert len(res.error_summary) < 2000


def test_sandbox_sql_attach_and_malformed_json() -> None:
    sql_spec = {"setup_sql": "CREATE TABLE t(a INT); INSERT INTO t VALUES (1);", "expected_rows": [[1]]}
    assert verify_candidate("ATTACH DATABASE ':memory:' AS x; SELECT 1;", task_type="sql", verifier_spec=sql_spec).passed is False
    assert verify_candidate("", task_type="sql", verifier_spec=sql_spec).passed is False
    assert verify_candidate("{bad json", task_type="json", verifier_spec={"schema": {"type": "object"}}).passed is False
