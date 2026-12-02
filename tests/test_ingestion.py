"""Unit tests for CSV ingestion. No network, no sandbox."""

from __future__ import annotations

import asyncio
import hashlib
import json

import pytest

from sandbox_poc import ingestion
from sandbox_poc.execution import ExecutionResult
from sandbox_poc.ingestion import DatasetError, ingest_csv, safe_filename, verify_transfer

CSV = b"id,name,score\n1,alice,10\n2,bob,12.5\n3,,15\n4,dave,\n"


def test_profiles_columns_and_sample() -> None:
    dataset = ingest_csv("scores.csv", CSV)
    profile = dataset.profile

    assert dataset.name == "scores.csv"
    assert profile.rows == 4
    assert profile.columns == 3
    assert profile.sha256 == hashlib.sha256(CSV).hexdigest()
    assert profile.encoding == "utf-8"
    assert profile.delimiter == ","
    assert profile.sample[0] == {"id": "1", "name": "alice", "score": "10"}

    id_column, name_column, score_column = profile.columns_profile
    assert id_column.kind == "integer"
    assert id_column.mean == 2.5
    assert id_column.min == 1 and id_column.max == 4

    assert name_column.kind == "text"
    assert name_column.nulls == 1
    assert ("alice", 1) in name_column.top

    assert score_column.kind == "float"
    assert score_column.nulls == 1
    assert score_column.mean == pytest.approx(12.5)


def test_semicolon_delimiter_and_cp1252() -> None:
    data = "name;city\njosé;montréal\n".encode("cp1252")
    profile = ingest_csv("cities.csv", data).profile

    assert profile.delimiter == ";"
    assert profile.encoding == "windows-1252"
    assert profile.sample[0]["city"] == "montréal"
    assert any("windows-1252" in note for note in profile.warnings)


def test_safe_filename_strips_directories_and_odd_characters() -> None:
    assert safe_filename("../../etc/../weird name.csv") == "weird_name.csv"
    assert safe_filename(r"C:\uploads\Sales 2026.CSV") == "Sales_2026.CSV"
    with pytest.raises(DatasetError):
        safe_filename("notes.txt")


def test_as_inputs_keeps_original_bytes() -> None:
    dataset = ingest_csv("scores.csv", CSV)
    assert dataset.as_inputs() == {"scores.csv": CSV}


def test_profile_serialises_to_json() -> None:
    profile = ingest_csv("scores.csv", CSV).profile
    restored = json.loads(json.dumps(profile.to_dict()))
    assert restored["rows"] == 4
    assert restored["columns_profile"][0]["kind"] == "integer"


def test_profiling_truncates_but_counts_all_rows() -> None:
    profile = ingest_csv("t.csv", b"x\n1\n2\n3\n4\n", max_profile_rows=2).profile
    assert profile.rows == 4
    assert profile.truncated
    assert profile.columns_profile[0].mean == 1.5
    assert any("first 2" in note for note in profile.warnings)


@pytest.mark.parametrize(
    ("filename", "data"),
    [
        ("notes.txt", b"a\n1\n"),
        ("empty.csv", b""),
        ("nul.csv", b"a\n\x00\n"),
        ("ragged.csv", b"a,b\n1\n"),
        ("dupe.csv", b"a,a\n1,2\n"),
        ("blank-header.csv", b"a,\n1,2\n"),
    ],
)
def test_rejects_invalid_uploads(filename: str, data: bytes) -> None:
    with pytest.raises(DatasetError):
        ingest_csv(filename, data)


def test_rejects_oversized_upload() -> None:
    with pytest.raises(DatasetError):
        ingest_csv("big.csv", b"a\n" + b"1" * 100 + b"\n", max_bytes=20)


def test_verify_transfer_compares_size_and_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    dataset = ingest_csv("scores.csv", CSV)

    async def fake_run(script: str, *, inputs: dict[str, bytes], limits: object) -> ExecutionResult:
        data = inputs["scores.csv"]
        stdout = f"{len(data)}\n{hashlib.sha256(data).hexdigest()}\n"
        return ExecutionResult(
            sandbox_name="fake",
            stdout=stdout,
            stderr="",
            exit_code=0,
            duration_seconds=0.1,
            timed_out=False,
        )

    monkeypatch.setattr(ingestion, "run_python", fake_run)
    asyncio.run(verify_transfer(dataset))


def test_verify_transfer_rejects_a_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    dataset = ingest_csv("scores.csv", CSV)

    async def fake_run(script: str, *, inputs: dict[str, bytes], limits: object) -> ExecutionResult:
        return ExecutionResult(
            sandbox_name="fake",
            stdout="999\n0000\n",
            stderr="",
            exit_code=0,
            duration_seconds=0.1,
            timed_out=False,
        )

    monkeypatch.setattr(ingestion, "run_python", fake_run)
    with pytest.raises(DatasetError):
        asyncio.run(verify_transfer(dataset))


def test_schema_contains_no_data_values() -> None:
    payload = ingest_csv("scores.csv", CSV).schema()
    text = json.dumps(payload)

    assert payload["columns"][0] == {
        "name": "id",
        "type": "integer",
        "nullable": False,
        "distinct": 4,
    }
    for value in ("alice", "bob", "dave", "12.5"):
        assert value not in text
    for field in ("sample", "top", "mean", "median", "min", "max"):
        assert field not in text


def test_schema_stats_are_opt_in() -> None:
    dataset = ingest_csv("scores.csv", CSV)
    assert "mean" not in json.dumps(dataset.schema())

    payload = dataset.schema(include_stats=True)
    assert payload["columns"][0]["mean"] == 2.5
    assert "alice" not in json.dumps(payload)


def test_declared_schema_is_authoritative() -> None:
    schema = {
        "columns": [
            {"name": "id", "type": "string"},
            {"name": "name", "type": "string"},
            {"name": "score", "type": "number", "nullable": True},
        ]
    }
    dataset = ingest_csv("scores.csv", CSV, schema=schema)
    payload = dataset.schema()

    assert payload["columns"][0]["type"] == "string"
    assert payload["columns"][0]["nullable"] is True
    assert any(
        "declared string but data looks like integer" in note
        for note in dataset.profile.warnings
    )


def test_declared_schema_normalises_type_aliases() -> None:
    schema = {
        "columns": [
            {"name": "id", "type": "int"},
            {"name": "name", "type": "text"},
            {"name": "score", "type": "float"},
        ]
    }
    payload = ingest_csv("scores.csv", CSV, schema=schema).schema()
    assert [column["type"] for column in payload["columns"]] == [
        "integer",
        "string",
        "number",
    ]


def test_declared_schema_must_cover_every_column() -> None:
    with pytest.raises(DatasetError):
        ingest_csv("scores.csv", CSV, schema={"columns": [{"name": "id", "type": "integer"}]})


def test_declared_schema_rejects_unknown_columns() -> None:
    schema = {
        "columns": [
            {"name": "id", "type": "integer"},
            {"name": "name", "type": "string"},
            {"name": "nope", "type": "string"},
        ]
    }
    with pytest.raises(DatasetError):
        ingest_csv("scores.csv", CSV, schema=schema)


def test_declared_schema_rejects_unsupported_types() -> None:
    schema = {
        "columns": [
            {"name": "id", "type": "integer"},
            {"name": "name", "type": "varchar"},
            {"name": "score", "type": "number"},
        ]
    }
    with pytest.raises(DatasetError):
        ingest_csv("scores.csv", CSV, schema=schema)
