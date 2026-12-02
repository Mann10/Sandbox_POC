"""Validate, profile, and safely hand off CSV datasets.

Design: everything here is local and dependency-free (stdlib only). The
``Dataset`` keeps the original bytes, so transferring it is just
``run_python(script, inputs=dataset.as_inputs())`` — the execution engine
already enforces the name and size rules.
"""

from __future__ import annotations

import argparse
import asyncio
import codecs
import csv
import hashlib
import io
import json
import math
import re
import statistics
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal

from .execution import ExecutionError, ExecutionLimits, run_python

MAX_BYTES = 10 * 1024 * 1024
MAX_PROFILE_ROWS = 50_000
UNIQUE_CAP = 5_000
SAMPLE_ROWS = 5

ColumnKind = Literal["integer", "float", "boolean", "date", "text", "empty"]

_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class DatasetError(ValueError):
    """The upload is not a usable CSV dataset."""


@dataclass(frozen=True)
class ColumnProfile:
    name: str
    kind: ColumnKind
    nulls: int
    unique: int
    min: float | str | None = None
    max: float | str | None = None
    mean: float | None = None
    median: float | None = None
    stdev: float | None = None
    top: tuple[tuple[str, int], ...] = ()
    unique_capped: bool = False


@dataclass(frozen=True)
class DatasetProfile:
    name: str
    size_bytes: int
    sha256: str
    encoding: str
    delimiter: str
    rows: int
    columns: int
    truncated: bool
    columns_profile: tuple[ColumnProfile, ...]
    sample: tuple[dict[str, str], ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class Dataset:
    """A validated CSV, the exact bytes to upload, and its safe schema."""

    name: str
    data: bytes
    profile: DatasetProfile
    declared_schema: tuple[dict[str, object], ...] | None = None

    def as_inputs(self) -> dict[str, bytes]:
        return {self.name: self.data}

    def schema(self, *, include_stats: bool = False) -> dict[str, object]:
        """The only dataset description that should ever reach an LLM.

        Never contains sample rows or categorical values. Numeric stats are
        opt-in because aggregates can still be sensitive.
        """
        return build_schema(
            self.profile,
            declared=list(self.declared_schema or []),
            include_stats=include_stats,
        )


def safe_filename(filename: str) -> str:
    """Reduce any user-supplied path to a flat, safe ``.csv`` name."""
    name = Path(filename.replace("\\", "/")).name.strip()
    name = _UNSAFE_NAME.sub("_", name).lstrip(".")
    if not name.lower().endswith(".csv"):
        raise DatasetError("dataset must be a .csv file")
    if len(name) > 100:
        name = name[:-4][:95] + ".csv"
    return name


def _decode(data: bytes) -> tuple[str, str, list[str]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("cp1252")
        except UnicodeDecodeError as exc:
            raise DatasetError("dataset is not valid UTF-8 or Windows-1252 text") from exc
        return text, "windows-1252", ["decoded as windows-1252 (not UTF-8)"]

    warnings = ["stripped UTF-8 byte-order mark"] if data.startswith(codecs.BOM_UTF8) else []
    return text, "utf-8", warnings


def _sniff_delimiter(text: str) -> str:
    try:
        return csv.Sniffer().sniff(text[:8192], delimiters=",;\t|").delimiter
    except csv.Error:
        return ","


def _as_float(value: str) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _is_date(value: str) -> bool:
    from datetime import date

    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _infer_kind(values: list[str]) -> ColumnKind:
    if not values:
        return "empty"
    if all(_is_int(value) for value in values):
        return "integer"
    if all(_as_float(value) is not None for value in values):
        return "float"
    if {value.lower() for value in values} <= {"true", "false"}:
        return "boolean"
    if all(_is_date(value) for value in values):
        return "date"
    return "text"


def _is_int(value: str) -> bool:
    try:
        int(value)
    except ValueError:
        return False
    return True


def _profile_column(name: str, cells: list[str]) -> ColumnProfile:
    present = [cell.strip() for cell in cells if cell.strip()]
    profile = ColumnProfile(
        name=name,
        kind=_infer_kind(present),
        nulls=len(cells) - len(present),
        unique=0,
    )

    seen: set[str] = set()
    for value in present:
        seen.add(value)
        if len(seen) > UNIQUE_CAP:
            break
    profile = replace(
        profile,
        unique=min(len(seen), UNIQUE_CAP),
        unique_capped=len(seen) > UNIQUE_CAP,
    )

    if profile.kind in ("integer", "float"):
        numbers = [number for number in map(_as_float, present) if number is not None]
        return replace(
            profile,
            min=min(numbers),
            max=max(numbers),
            mean=statistics.fmean(numbers),
            median=statistics.median(numbers),
            stdev=statistics.stdev(numbers) if len(numbers) > 1 else None,
        )
    if profile.kind == "date":
        return replace(profile, min=min(present), max=max(present))
    if profile.kind == "text":
        return replace(profile, top=tuple(Counter(present).most_common(5)))
    return profile


_KIND_TO_TYPE = {
    "integer": "integer",
    "float": "number",
    "boolean": "boolean",
    "date": "date",
    "text": "string",
    "empty": "string",
}

_TYPE_ALIASES = {
    "string": "string",
    "str": "string",
    "text": "string",
    "integer": "integer",
    "int": "integer",
    "number": "number",
    "float": "number",
    "double": "number",
    "boolean": "boolean",
    "bool": "boolean",
    "date": "date",
    "datetime": "date",
}


def _normalize_type(value: object, column: str) -> str:
    if not isinstance(value, str):
        raise DatasetError(f"schema column {column!r} needs a string 'type'")
    resolved = _TYPE_ALIASES.get(value.strip().lower())
    if resolved is None:
        raise DatasetError(f"schema column {column!r} has unsupported type {value!r}")
    return resolved


def _normalize_schema(
    schema: Mapping[str, object], profile: DatasetProfile
) -> list[dict[str, object]]:
    """Validate a user-supplied schema against the real header."""
    entries = schema.get("columns")
    if not isinstance(entries, list) or not entries:
        raise DatasetError("schema must contain a non-empty 'columns' list")

    known = {column.name for column in profile.columns_profile}
    normalized: list[dict[str, object]] = []
    seen: set[str] = set()

    for entry in entries:
        if not isinstance(entry, Mapping):
            raise DatasetError("each schema column must be an object")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise DatasetError("each schema column needs a non-empty 'name'")
        name = name.strip()
        if name in seen:
            raise DatasetError(f"duplicate schema column: {name!r}")
        if name not in known:
            raise DatasetError(f"schema column {name!r} is not in the dataset")
        seen.add(name)

        nullable = entry.get("nullable", True)
        if not isinstance(nullable, bool):
            raise DatasetError(f"schema column {name!r}: 'nullable' must be true or false")

        normalized.append(
            {
                "name": name,
                "type": _normalize_type(entry.get("type"), name),
                "nullable": nullable,
            }
        )

    missing = sorted(known - seen)
    if missing:
        raise DatasetError(f"schema is missing columns: {', '.join(missing)}")
    return normalized


def _schema_warnings(
    profile: DatasetProfile, declared: list[dict[str, object]]
) -> list[str]:
    inferred = {column.name: _KIND_TO_TYPE[column.kind] for column in profile.columns_profile}
    warnings: list[str] = []
    for entry in declared:
        name = str(entry["name"])
        declared_type = str(entry["type"])
        if declared_type != inferred[name] and {declared_type, inferred[name]} != {"integer", "number"}:
            warnings.append(f"{name}: declared {declared_type} but data looks like {inferred[name]}")
    return warnings


def build_schema(
    profile: DatasetProfile,
    *,
    declared: list[dict[str, object]] | None = None,
    include_stats: bool = False,
) -> dict[str, object]:
    """Project a profile down to a data-free schema for code generation."""
    overrides = {str(entry["name"]): entry for entry in declared or []}
    columns: list[dict[str, object]] = []

    for column in profile.columns_profile:
        override = overrides.get(column.name)
        item: dict[str, object] = {
            "name": column.name,
            "type": override["type"] if override else _KIND_TO_TYPE[column.kind],
            "nullable": override["nullable"] if override else column.nulls > 0,
            "distinct": column.unique,
        }
        if include_stats and column.kind in ("integer", "float"):
            item.update(
                min=column.min,
                max=column.max,
                mean=column.mean,
                median=column.median,
                stdev=column.stdev,
            )
        columns.append(item)

    return {
        "name": profile.name,
        "rows": profile.rows,
        "columns": columns,
        "delimiter": profile.delimiter,
        "encoding": profile.encoding,
    }


def ingest_csv(
    filename: str,
    data: bytes,
    *,
    max_bytes: int = MAX_BYTES,
    sample_rows: int = SAMPLE_ROWS,
    max_profile_rows: int = MAX_PROFILE_ROWS,
    schema: Mapping[str, object] | None = None,
) -> Dataset:
    """Validate ``data`` as CSV and return it with a profile."""
    name = safe_filename(filename)
    if not data:
        raise DatasetError("dataset is empty")
    if len(data) > max_bytes:
        raise DatasetError(f"dataset is {len(data):,} bytes; the limit is {max_bytes:,}")
    if b"\x00" in data:
        raise DatasetError("dataset contains NUL bytes and is not a text CSV")

    text, encoding, warnings = _decode(data)
    delimiter = _sniff_delimiter(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)

    try:
        header = [cell.strip() for cell in next(reader)]
    except StopIteration:
        raise DatasetError("dataset has no header row") from None

    if any(not cell for cell in header):
        raise DatasetError("header row contains an empty column name")
    duplicates = sorted({cell for cell in header if header.count(cell) > 1})
    if duplicates:
        raise DatasetError(f"duplicate column names: {', '.join(duplicates)}")

    rows = 0
    profiled = 0
    truncated = False
    samples: list[dict[str, str]] = []
    cells: list[list[str]] = [[] for _ in header]

    try:
        for row in reader:
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                raise DatasetError(
                    f"line {reader.line_num} has {len(row)} fields, expected {len(header)}"
                )
            rows += 1
            if len(samples) < sample_rows:
                samples.append(dict(zip(header, row)))
            if profiled < max_profile_rows:
                for column, cell in zip(cells, row):
                    column.append(cell)
                profiled += 1
            else:
                truncated = True
    except csv.Error as exc:
        raise DatasetError(f"invalid CSV at line {reader.line_num}: {exc}") from exc

    columns = tuple(_profile_column(column, values) for column, values in zip(header, cells))

    if rows == 0:
        warnings.append("dataset has no data rows")
    if truncated:
        warnings.append(f"profiled the first {profiled:,} of {rows:,} rows")
    for column in columns:
        if column.nulls:
            warnings.append(f"{column.name}: {column.nulls} missing value(s)")
        if column.unique_capped:
            warnings.append(f"{column.name}: unique count capped at {UNIQUE_CAP:,}")

    profile = DatasetProfile(
        name=name,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        encoding=encoding,
        delimiter=delimiter,
        rows=rows,
        columns=len(header),
        truncated=truncated,
        columns_profile=columns,
        sample=tuple(samples),
        warnings=tuple(warnings),
    )

    declared = _normalize_schema(schema, profile) if schema is not None else None
    if declared:
        warnings.extend(_schema_warnings(profile, declared))
        profile = replace(profile, warnings=tuple(warnings))

    return Dataset(
        name=name,
        data=data,
        profile=profile,
        declared_schema=tuple(declared) if declared else None,
    )


_TRANSFER_SCRIPT = """\
import hashlib
import pathlib

data = pathlib.Path({name!r}).read_bytes()
print(len(data))
print(hashlib.sha256(data).hexdigest())
"""


async def verify_transfer(dataset: Dataset, *, timeout_seconds: float = 30.0) -> None:
    """Upload the dataset to a throwaway sandbox and confirm the bytes arrive intact."""
    result = await run_python(
        _TRANSFER_SCRIPT.format(name=dataset.name),
        inputs=dataset.as_inputs(),
        limits=ExecutionLimits(timeout_seconds=timeout_seconds),
    )
    if not result.ok:
        raise DatasetError(
            f"sandbox could not read the upload: {result.stderr.strip() or result.stdout.strip()}"
        )

    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        raise DatasetError(f"unexpected transfer check output: {result.stdout!r}")
    size, digest = lines[-2], lines[-1]
    if size != str(len(dataset.data)) or digest != dataset.profile.sha256:
        raise DatasetError("dataset bytes changed during transfer")


def _format_column(column: ColumnProfile) -> str:
    parts = [
        f"{column.name:<18}",
        f"{column.kind:<8}",
        f"nulls={column.nulls:<4}",
        f"unique={column.unique}{'+' if column.unique_capped else ''}",
    ]
    if column.kind in ("integer", "float"):
        parts.append(
            f"min={column.min:g} max={column.max:g} "
            f"mean={column.mean:.3f} median={column.median:.3f}"
        )
    elif column.kind == "date":
        parts.append(f"min={column.min} max={column.max}")
    elif column.kind == "text" and column.top:
        parts.append("top=" + ", ".join(f"{value}({count})" for value, count in column.top[:3]))
    return "  ".join(parts)


def _format_profile(profile: DatasetProfile) -> str:
    lines = [
        f"dataset : {profile.name}",
        f"size    : {profile.size_bytes:,} bytes",
        f"sha256  : {profile.sha256}",
        f"format  : {profile.encoding}, delimiter {profile.delimiter!r}, "
        f"{profile.rows:,} rows x {profile.columns} columns",
        "columns :",
    ]
    lines.extend(f"  {_format_column(column)}" for column in profile.columns_profile)
    if profile.sample:
        lines.append("sample  :")
        for row in profile.sample:
            lines.append("  " + ", ".join(f"{key}={value}" for key, value in row.items())[:120])
    if profile.warnings:
        lines.append("notes   :")
        lines.extend(f"  - {warning}" for warning in profile.warnings)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sandbox-poc-ingest",
        description="Validate and profile a CSV, optionally verifying sandbox transfer.",
    )
    parser.add_argument("file", type=Path, help="local .csv file")
    parser.add_argument("--json", type=Path, help="write the profile as JSON")
    parser.add_argument("--max-mb", type=float, default=MAX_BYTES / 1024 / 1024, help="size limit")
    parser.add_argument("--sample", type=int, default=SAMPLE_ROWS, help="sample rows to keep")
    parser.add_argument(
        "--schema",
        type=Path,
        help="user-supplied schema JSON; authoritative for code generation",
    )
    parser.add_argument(
        "--schema-out",
        type=Path,
        help="write the data-free schema (safe to send to an LLM)",
    )
    parser.add_argument(
        "--include-stats",
        action="store_true",
        help="include numeric aggregates in --schema-out (opt-in)",
    )
    parser.add_argument(
        "--verify-transfer",
        action="store_true",
        help="upload to a throwaway sandbox and compare sha256",
    )
    args = parser.parse_args(argv)

    declared = None
    if args.schema:
        try:
            declared = json.loads(args.schema.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"cannot read schema: {exc}", file=sys.stderr)
            return 2

    try:
        data = args.file.read_bytes()
    except OSError as exc:
        print(f"cannot read dataset: {exc}", file=sys.stderr)
        return 2

    try:
        dataset = ingest_csv(
            args.file.name,
            data,
            max_bytes=int(args.max_mb * 1024 * 1024),
            sample_rows=args.sample,
            schema=declared,
        )
    except DatasetError as exc:
        print(f"invalid dataset: {exc}", file=sys.stderr)
        return 1

    print(_format_profile(dataset.profile))

    if args.json:
        args.json.write_text(
            json.dumps(dataset.profile.to_dict(), indent=2) + "\n", encoding="utf-8"
        )
        print(f"\nprofile written to {args.json}")

    if args.schema_out:
        schema = dataset.schema(include_stats=args.include_stats)
        args.schema_out.write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
        print(f"\nsafe schema written to {args.schema_out}")

    if args.verify_transfer:
        try:
            asyncio.run(verify_transfer(dataset))
        except (DatasetError, ExecutionError) as exc:
            print(f"transfer check failed: {exc}", file=sys.stderr)
            return 1
        print("transfer check: size and sha256 match inside the sandbox")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
