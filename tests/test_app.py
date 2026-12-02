"""Offline tests for the Streamlit UI helpers. Streamlit is imported, not run."""

from __future__ import annotations

from app import _failure_reason, _schema_rows
from sandbox_poc.execution import ExecutionResult
from sandbox_poc.ingestion import ingest_csv


def result(**overrides: object) -> ExecutionResult:
    values: dict[str, object] = {
        "sandbox_name": "exec-test",
        "stdout": "",
        "stderr": "",
        "exit_code": 0,
        "duration_seconds": 0.2,
        "timed_out": False,
    }
    values.update(overrides)
    return ExecutionResult(**values)  # type: ignore[arg-type]


def test_schema_rows_contain_only_safe_metadata() -> None:
    dataset = ingest_csv("sales.csv", b"region,revenue\nEMEA,10\n")

    rows = _schema_rows(dataset)

    assert rows == [
        {"column": "region", "type": "string", "nullable": False, "distinct": 1},
        {"column": "revenue", "type": "integer", "nullable": False, "distinct": 1},
    ]


def test_failure_reason_uses_the_exception_line() -> None:
    stderr = (
        "Traceback (most recent call last):\n"
        '  File "script.py", line 1, in <module>\n'
        "KeyError: 'missing'\n"
        "[engine] cleanup failed\n"
    )

    assert _failure_reason(result(stderr=stderr, exit_code=1)) == "KeyError: 'missing'"


def test_failure_reason_handles_timeouts() -> None:
    assert _failure_reason(result(timed_out=True, exit_code=124)) == "the script timed out."


def test_failure_reason_falls_back_to_the_exit_code() -> None:
    assert _failure_reason(result(exit_code=2)) == "the script exited with code 2."
