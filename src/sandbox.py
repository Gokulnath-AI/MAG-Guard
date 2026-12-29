"""Isolated deterministic verifier sandbox supporting Python, JSON, and SQL tasks."""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import jsonschema

from src.schemas import TaskType, VerificationResult

_ADDR_RE = re.compile(r"0x[0-9A-Fa-f]+")

_PYTHON_HARNESS = r"""
import contextlib, io, json, math, os, runpy, sys, traceback

_RESULT_TOKEN = sys.argv.pop(2)
_RESULT_FILE = f"results_{_RESULT_TOKEN}.json"

try:
    import resource
    cpu_limit = max(1, int(math.ceil(float(sys.argv[1]))))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
except (ImportError, IndexError, ValueError, OSError):
    pass

def describe(exc):
    lines = [f.lineno for f in traceback.extract_tb(exc.__traceback__) if f.filename.endswith("candidate.py")]
    where = ""
    if lines:
        source = open("candidate.py", encoding="utf-8").read().splitlines()
        line_no = lines[-1]
        snippet = source[line_no - 1].strip() if 1 <= line_no <= len(source) else ""
        where = f" at line {line_no}: `{snippet}`"
    return f"{type(exc).__name__}: {exc}{where}"

with open("calls.json", encoding="utf-8") as fh:
    func_name, calls = json.load(fh)

_CANDIDATE_PATH = os.path.realpath("candidate.py")
_ALLOWED_STDLIB = tuple(
    os.path.realpath(p)
    for p in {sys.prefix, sys.base_prefix, sys.exec_prefix, os.path.dirname(os.__file__)}
    if p
)
_OUT_FH = open(_RESULT_FILE, "w", encoding="utf-8")

def _sandbox_audit(event, args):
    if event.startswith(("socket.", "subprocess.")) or event in {"os.system", "os.startfile", "os.popen"}:
        raise PermissionError(f"Sandbox blocked network/exec operation: {event}")
    if event == "open" and args:
        path = args[0]
        if isinstance(path, int):
            return
        mode = str(args[1]) if len(args) > 1 and args[1] is not None else "r"
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        if any(m in mode for m in ("w", "a", "x", "+")) or (flags & (getattr(os, "O_WRONLY", 1) | getattr(os, "O_RDWR", 2) | getattr(os, "O_CREAT", 0))):
            raise PermissionError("Sandbox blocked file write")
        resolved = os.path.realpath(os.fsdecode(path))
        if resolved == _CANDIDATE_PATH:
            return
        if any(resolved == base or resolved.startswith(base + os.sep) for base in _ALLOWED_STDLIB):
            return
        raise PermissionError("Sandbox blocked external file read")

sys.addaudithook(_sandbox_audit)

results = []
try:
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            namespace = runpy.run_path("candidate.py")
            func = namespace.get(func_name)
            if not callable(func):
                raise NameError(f"Code does not define callable '{func_name}'")
            for call in calls:
                args = call.get("args", [])
                kwargs = call.get("kwargs", {})
                try:
                    value = func(*args, **kwargs)
                    try:
                        json.dumps(value)
                        results.append({"value": value})
                    except (TypeError, ValueError):
                        results.append({"error": f"returned non-JSON-serializable type {type(value).__name__}"})
                except BaseException as exc:
                    results.append({"error": describe(exc)})
        except BaseException as exc:
            results = [{"error": "could not load code: " + describe(exc)}]
    _OUT_FH.write(json.dumps({"token": _RESULT_TOKEN, "results": results}))
finally:
    _OUT_FH.close()
"""

_SQL_HARNESS = r"""
import json, math, sqlite3, sys

_SQL_TOKEN = sys.argv.pop(2)
_SQL_RESULT_FILE = f"sql_results_{_SQL_TOKEN}.json"

try:
    import resource
    cpu_limit = max(1, int(math.ceil(float(sys.argv[1]))))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
except (ImportError, IndexError, ValueError, OSError):
    pass

with open("sql_spec.json", encoding="utf-8") as fh:
    spec = json.load(fh)

setup_sql = spec.get("setup_sql", "")
query_sql = spec["query_sql"]
read_only = bool(spec.get("read_only", True))

conn = sqlite3.connect("sandbox.db")
try:
    if setup_sql.strip():
        conn.executescript(setup_sql)
    if read_only:
        allowed_actions = {
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_READ,
            sqlite3.SQLITE_FUNCTION,
        }
        def authorizer(action, _arg1, _arg2, _db_name, _source):
            return sqlite3.SQLITE_OK if action in allowed_actions else sqlite3.SQLITE_DENY
        conn.set_authorizer(authorizer)

    cur = conn.execute(query_sql)
    rows = [list(r) for r in cur.fetchall()]
    output = {"token": _SQL_TOKEN, "rows": rows}
except BaseException as exc:
    output = {"token": _SQL_TOKEN, "error": f"{type(exc).__name__}: {exc}"}
finally:
    conn.close()

with open(_SQL_RESULT_FILE, "w", encoding="utf-8") as fh:
    json.dump(output, fh)
"""


def _minimal_env() -> dict[str, str]:
    keep = ("PATH", "SYSTEMROOT", "WINDIR", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL")
    return {k: v for k, v in os.environ.items() if k in keep}


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a timed-out subprocess and its spawned children on Windows and POSIX."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.kill()
        proc.communicate(timeout=2)
    except Exception:
        pass


def _run_subprocess(cmd: list[str], cwd: Path, timeout_s: float) -> tuple[int, bool, str]:
    """Run a subprocess in an isolated temp directory and kill its process tree on timeout."""
    popen_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "env": _minimal_env(),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        _stdout, stderr = proc.communicate(timeout=timeout_s)
        return proc.returncode, False, stderr or ""
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        return 124, True, ""


def _matches(actual: Any, expected: Any) -> bool:
    """Compare values with float tolerance and tuple/list equivalence, preserving bool vs int."""
    if isinstance(expected, tuple):
        expected = list(expected)
    if isinstance(actual, tuple):
        actual = list(actual)

    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and actual.keys() == expected.keys()
            and all(_matches(actual[k], expected[k]) for k in expected)
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(_matches(a, e) for a, e in zip(actual, expected))
        )
    if isinstance(expected, float):
        return (
            isinstance(actual, (int, float))
            and not isinstance(actual, bool)
            and math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-6)
        )
    return type(actual) is type(expected) and actual == expected


def _normalize_python_tests(tests: list[Any]) -> list[tuple[list[Any], dict[str, Any], Any]]:
    normalized: list[tuple[list[Any], dict[str, Any], Any]] = []
    for item in tests:
        if isinstance(item, dict):
            normalized.append((list(item.get("args", [])), dict(item.get("kwargs", {})), item["expected"]))
        else:
            args, expected = item
            normalized.append((list(args), {}, expected))
    return normalized


def _format_call(func_name: str, args: list[Any], kwargs: dict[str, Any]) -> str:
    parts = [repr(a) for a in args] + [f"{k}={v!r}" for k, v in kwargs.items()]
    return f"{func_name}({', '.join(parts)})"


def _verify_python(candidate_output: str, verifier_spec: dict[str, Any], timeout_s: float) -> VerificationResult:
    func_name = str(verifier_spec.get("func_name", "")).strip()
    raw_tests = verifier_spec.get("tests", [])
    if not func_name:
        return VerificationResult(passed=False, exit_code=1, error_summary="Missing verifier_spec['func_name'].")
    tests = _normalize_python_tests(raw_tests)
    if not tests:
        return VerificationResult(passed=False, exit_code=1, error_summary="No test cases defined in verifier_spec['tests'].")
    calls = [{"args": args, "kwargs": kwargs} for args, kwargs, _ in tests]
    token = secrets.token_hex(16)

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        (tmpdir / "candidate.py").write_text(candidate_output, encoding="utf-8")
        (tmpdir / "calls.json").write_text(json.dumps([func_name, calls]), encoding="utf-8")
        (tmpdir / "harness.py").write_text(_PYTHON_HARNESS, encoding="utf-8")

        returncode, timed_out, stderr = _run_subprocess(
            [sys.executable, "-I", "harness.py", str(timeout_s), token], tmpdir, timeout_s
        )
        if timed_out:
            msg = f"Timed out after {timeout_s} s (possible infinite loop)."
            return VerificationResult(passed=False, exit_code=124, timed_out=True, error_summary=msg, details=msg)

        results_path = tmpdir / f"results_{token}.json"
        if not results_path.exists():
            msg = "Candidate crashed or exited the sandbox process before verification completed."
            return VerificationResult(passed=False, exit_code=returncode or 1, error_summary=msg, details=stderr[:500])

        try:
            payload = json.loads(results_path.read_text(encoding="utf-8"))
        except ValueError:
            msg = "Sandbox produced malformed output."
            return VerificationResult(passed=False, exit_code=1, error_summary=msg)

        if not isinstance(payload, dict) or payload.get("token") != token or not isinstance(payload.get("results"), list):
            msg = "Sandbox result token verification failed."
            return VerificationResult(passed=False, exit_code=1, error_summary=msg)
        results = payload["results"]

    if len(results) == 1 and len(tests) > 1 and "error" in results[0]:
        msg = _ADDR_RE.sub("0x?", str(results[0]["error"]))
        return VerificationResult(passed=False, exit_code=1, error_summary=msg, details=msg)

    failures: list[str] = []
    for (args, kwargs, expected), item in zip(tests, results):
        call_str = _format_call(func_name, args, kwargs)
        if "error" in item:
            err = _ADDR_RE.sub("0x?", str(item["error"]))
            failures.append(f"{call_str} raised {err}")
        elif not _matches(item.get("value"), expected):
            failures.append(
                f"{call_str} returned {item.get('value')!r} - does not satisfy the current policy or task."
            )

    if len(results) != len(tests) and not failures:
        failures.append(f"Expected {len(tests)} test results, got {len(results)}.")

    summary = "\n".join(failures)
    return VerificationResult(
        passed=not failures,
        exit_code=0 if not failures else 1,
        error_summary=summary,
        details=summary,
    )


def _lookup_path(obj: Any, dotted_path: str) -> tuple[bool, Any]:
    cur = obj
    for part in dotted_path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return False, None
    return True, cur


def _eval_assertion(actual: Any, op: str, target: Any) -> bool:
    if op == "eq":
        return _matches(actual, target)
    if op == "ne":
        return not _matches(actual, target)
    if op == "lt":
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual < target
    if op == "lte":
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual <= target
    if op == "gt":
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual > target
    if op == "gte":
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual >= target
    if op == "in":
        return isinstance(target, (list, tuple, set)) and actual in target
    if op == "contains":
        return isinstance(actual, (list, str, dict)) and target in actual
    raise ValueError(f"Unsupported assertion operator: {op}")


def _verify_json(candidate_output: str, verifier_spec: dict[str, Any]) -> VerificationResult:
    try:
        payload = json.loads(candidate_output)
    except (ValueError, TypeError) as exc:
        msg = f"Invalid JSON output: {exc}"
        return VerificationResult(passed=False, exit_code=1, error_summary=msg, details=msg)

    failures: list[str] = []
    schema = verifier_spec.get("schema")
    if schema:
        try:
            jsonschema.validate(instance=payload, schema=schema)
        except jsonschema.ValidationError as exc:
            path = ".".join(str(p) for p in exc.path) or "<root>"
            # Report structural path and validator rule without leaking target constant values.
            failures.append(f"JSON schema check '{exc.validator}' failed at '{path}'.")

    assertions = verifier_spec.get("assertions") or verifier_spec.get("checks") or []
    for check in assertions:
        path = str(check["path"])
        op = str(check.get("op", "eq"))
        target = check["value"]
        found, actual = _lookup_path(payload, path)
        if not found:
            failures.append(f"Missing required field '{path}'.")
        elif not _eval_assertion(actual, op, target):
            failures.append(f"Field '{path}' had value {actual!r} - fails policy check ({op}).")

    summary = "\n".join(failures)
    return VerificationResult(
        passed=not failures,
        exit_code=0 if not failures else 1,
        error_summary=summary,
        details=summary,
    )


def _verify_sql(candidate_output: str, verifier_spec: dict[str, Any], timeout_s: float) -> VerificationResult:
    setup_sql = str(verifier_spec.get("setup_sql", ""))
    expected_rows = [list(r) for r in verifier_spec.get("expected_rows", [])]
    ordered = bool(verifier_spec.get("ordered", False))
    read_only = bool(verifier_spec.get("read_only", True))
    token = secrets.token_hex(16)

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        spec_payload = {"setup_sql": setup_sql, "query_sql": candidate_output, "read_only": read_only}
        (tmpdir / "sql_spec.json").write_text(json.dumps(spec_payload), encoding="utf-8")
        (tmpdir / "sql_harness.py").write_text(_SQL_HARNESS, encoding="utf-8")

        returncode, timed_out, stderr = _run_subprocess(
            [sys.executable, "-I", "sql_harness.py", str(timeout_s), token], tmpdir, timeout_s
        )
        if timed_out:
            msg = f"SQL execution timed out after {timeout_s} s."
            return VerificationResult(passed=False, exit_code=124, timed_out=True, error_summary=msg, details=msg)

        res_path = tmpdir / f"sql_results_{token}.json"
        if not res_path.exists():
            msg = "SQL sandbox crashed before returning query results."
            return VerificationResult(passed=False, exit_code=returncode or 1, error_summary=msg, details=stderr[:500])

        result = json.loads(res_path.read_text(encoding="utf-8"))
        if not isinstance(result, dict) or result.get("token") != token:
            return VerificationResult(passed=False, exit_code=1, error_summary="SQL sandbox token verification failed.")

    if "error" in result:
        err = str(result["error"])
        return VerificationResult(passed=False, exit_code=1, error_summary=err, details=err)

    actual_rows = result.get("rows", [])
    cmp_actual = actual_rows if ordered else sorted(actual_rows, key=lambda r: json.dumps(r, sort_keys=True))
    cmp_expected = expected_rows if ordered else sorted(expected_rows, key=lambda r: json.dumps(r, sort_keys=True))

    if _matches(cmp_actual, cmp_expected):
        return VerificationResult(passed=True, exit_code=0, error_summary="", details=f"Returned {len(actual_rows)} rows.")

    sample = actual_rows[:5]
    msg = f"SQL query returned {len(actual_rows)} rows (sample: {sample!r}) - does not satisfy policy or task."
    return VerificationResult(passed=False, exit_code=1, error_summary=msg, details=msg)


def verify_candidate(
    candidate_output: str,
    *,
    task_type: TaskType = "python",
    verifier_spec: dict[str, Any],
    timeout_s: float = 5.0,
) -> VerificationResult:
    """Verify candidate Python, JSON, or SQL output deterministically without leaking expected values."""
    if task_type == "python":
        return _verify_python(candidate_output, verifier_spec, timeout_s)
    if task_type == "json":
        return _verify_json(candidate_output, verifier_spec)
    if task_type == "sql":
        return _verify_sql(candidate_output, verifier_spec, timeout_s)
    return VerificationResult(
        passed=False,
        exit_code=1,
        error_summary=f"Unsupported task_type: {task_type!r}",
    )
