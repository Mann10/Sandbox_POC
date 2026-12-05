"""Run a Python script inside a Vercel Sandbox and collect the outcome.

Contract used by later stages:

* Inputs are uploaded as files next to ``script.py`` in ``/vercel/work``.
* The script runs with ``/vercel/work`` as its working directory.
* Anything written to ``/vercel/output`` is returned as ``artifacts``.
* One fresh, non-persistent sandbox per call; it is always destroyed.
* Network is denied unless the caller opts in via ``allow_network``.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path, PurePosixPath

from vercel import sandbox
from vercel.sandbox import (
    CompletedCommand,
    NetworkPolicy,
    Sandbox,
    SandboxError,
    SandboxResources,
    SnapshotSource,
)

from .settings import SETUP_HINT, Runtime, bootstrap

WORK_DIR = PurePosixPath("/vercel/work")
OUTPUT_DIR = PurePosixPath("/vercel/output")
SCRIPT_NAME = "script.py"
TIMEOUT_EXIT_CODE = 124


class ExecutionError(RuntimeError):
    """The engine failed (setup, transfer, API); the script never reported."""


@dataclass(frozen=True)
class ExecutionLimits:
    """Resource and size limits for one execution."""

    timeout_seconds: float = 60.0
    vcpus: int = 2
    max_input_bytes: int = 10 * 1024 * 1024
    max_artifact_bytes: int = 25 * 1024 * 1024
    allow_network: bool = False

    def __post_init__(self) -> None:
        if self.timeout_seconds < 1:
            raise ValueError("timeout_seconds must be at least 1")
        if self.vcpus < 1:
            raise ValueError("vcpus must be at least 1")
        if self.max_input_bytes <= 0 or self.max_artifact_bytes <= 0:
            raise ValueError("size limits must be positive")

    @property
    def memory_mb(self) -> int:
        # Vercel Sandbox allocates 2048 MB per vCPU.
        return self.vcpus * 2048


@dataclass(frozen=True)
class ExecutionResult:
    """Outcome of one script execution."""

    sandbox_name: str
    stdout: str
    stderr: str
    exit_code: int
    duration_seconds: float
    timed_out: bool
    artifacts: Mapping[str, bytes] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass(frozen=True)
class _CommandOutcome:
    """What the sandbox reported for one command, before artifact collection."""

    stdout: str
    stderr: str
    exit_code: int
    duration_seconds: float
    timed_out: bool


def _decode(data: bytes | None) -> str:
    return data.decode("utf-8", errors="replace") if data else ""


def _append_engine_notes(text: str, notes: list[str]) -> str:
    if not notes:
        return text
    if text and not text.endswith("\n"):
        text += "\n"
    return text + "".join(f"[engine] {note}\n" for note in notes)


def _stage(on_stage: Callable[[str], None] | None, message: str) -> None:
    if on_stage is not None:
        on_stage(message)


def _check_inputs(
    script: str, inputs: Mapping[str, bytes], limits: ExecutionLimits
) -> None:
    total = len(script.encode("utf-8"))
    for name, data in inputs.items():
        path = PurePosixPath(name)
        if len(path.parts) != 1 or path.name in ("", ".", ".."):
            raise ValueError(f"input name must be a single file name: {name!r}")
        if name == SCRIPT_NAME:
            raise ValueError(f"input name {SCRIPT_NAME!r} is reserved")
        total += len(data)
    if total > limits.max_input_bytes:
        raise ExecutionError(
            f"inputs total {total} bytes, over the {limits.max_input_bytes}-byte limit"
        )


async def _prepare(box: Sandbox, script: str, inputs: Mapping[str, bytes]) -> None:
    await box.fs.mkdir(WORK_DIR)
    await box.fs.mkdir(OUTPUT_DIR)
    await box.fs.write_text(WORK_DIR / SCRIPT_NAME, script)
    for name, data in inputs.items():
        await box.fs.write_bytes(WORK_DIR / name, data)


async def _execute(box: Sandbox, limits: ExecutionLimits) -> CompletedCommand | None:
    """Run the script; return None when the client-side backstop fires."""
    try:
        async with asyncio.timeout(limits.timeout_seconds + 5):
            return await box.run_command(
                "python3",
                [SCRIPT_NAME],
                cwd=str(WORK_DIR),
                capture_output=True,
                kill_after=limits.timeout_seconds,
            )
    except TimeoutError:
        return None


def _looks_like_timeout(
    returncode: int, duration_seconds: float, limit_seconds: float
) -> bool:
    return returncode in (-9, 137) and duration_seconds >= limit_seconds * 0.9


def _interpret_completed(
    completed: CompletedCommand,
    limits: ExecutionLimits,
    duration_seconds: float,
) -> _CommandOutcome:
    returncode = completed.returncode
    timed_out = _looks_like_timeout(
        returncode, duration_seconds, limits.timeout_seconds
    )
    return _CommandOutcome(
        stdout=_decode(completed.stdout),
        stderr=_decode(completed.stderr),
        exit_code=TIMEOUT_EXIT_CODE if timed_out else returncode,
        duration_seconds=duration_seconds,
        timed_out=timed_out,
    )


async def _run_script(box: Sandbox, limits: ExecutionLimits) -> _CommandOutcome:
    started = time.perf_counter()
    completed = await _execute(box, limits)
    duration = time.perf_counter() - started

    if completed is None:
        return _CommandOutcome(
            stdout="",
            stderr=(
                f"[engine] execution timed out after {limits.timeout_seconds:g}s\n"
            ),
            exit_code=TIMEOUT_EXIT_CODE,
            duration_seconds=duration,
            timed_out=True,
        )
    return _interpret_completed(completed, limits, duration)


async def _collect_artifacts(
    box: Sandbox, max_bytes: int, max_files: int = 100
) -> tuple[dict[str, bytes], list[str]]:
    """Walk /vercel/output and read regular files, up to the size budget."""
    artifacts: dict[str, bytes] = {}
    notes: list[str] = []
    total = 0
    pending = [OUTPUT_DIR]

    while pending and len(artifacts) < max_files:
        directory = pending.pop()
        for entry in await box.fs.listdir(directory):
            path = directory / entry.path
            if entry.kind == "directory":
                pending.append(path)
            elif entry.kind == "file":
                data = await box.fs.read_bytes(path)
                if total + len(data) > max_bytes:
                    notes.append(f"skipped artifact {path} (over size limit)")
                    continue
                artifacts[str(path.relative_to(OUTPUT_DIR))] = data
                total += len(data)

    if len(artifacts) >= max_files:
        notes.append(f"stopped after {max_files} artifacts")
    return artifacts, notes


def _artifact_path(name: str, root: Path) -> Path:
    relative = Path(name)
    if relative.is_absolute() or any(part == ".." for part in relative.parts):
        raise ValueError(f"artifact name escapes the output directory: {name!r}")
    return root / relative


def write_artifacts(
    artifacts: Mapping[str, bytes], directory: str | Path
) -> list[Path]:
    """Write artifact bytes under ``directory`` and return the written paths.

    Relative names are preserved. Any name that would escape ``directory`` is
    rejected so a buggy script cannot overwrite files outside the target.
    """
    root = Path(directory)
    written: list[Path] = []
    for name, data in artifacts.items():
        target = _artifact_path(name, root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        written.append(target)
    return written


def _timeout_notes(limits: ExecutionLimits) -> list[str]:
    return [
        f"execution timed out after {limits.timeout_seconds:g}s",
        "artifacts skipped because the execution timed out",
    ]


async def _destroy(box: Sandbox) -> list[str]:
    """Destroy the sandbox, returning a note instead of masking the result."""
    try:
        await box.destroy(delete_orphan_snapshots=True)
    except Exception as exc:  # noqa: BLE001 - cleanup must not hide the result
        return [
            (f"cleanup failed, delete {box.name} manually: {type(exc).__name__}: {exc}")
        ]
    return []


async def run_python(
    script: str,
    *,
    inputs: Mapping[str, bytes] | None = None,
    limits: ExecutionLimits | None = None,
    name: str | None = None,
    snapshot_id: str | None = None,
    on_stage: Callable[[str], None] | None = None,
    runtime: Runtime | None = None,
) -> ExecutionResult:
    """Execute ``script`` in a throwaway sandbox and return its outcome.

    When ``snapshot_id`` is omitted, the runtime snapshot is used if set.
    That snapshot is where pandas and matplotlib live. ``on_stage`` receives
    short progress messages for a UI.
    """
    limits = limits or ExecutionLimits()
    inputs = dict(inputs or {})
    _check_inputs(script, inputs, limits)

    runtime = runtime or bootstrap()
    _stage(on_stage, "Starting a fresh sandbox")
    box = await _create_sandbox(
        limits,
        name or f"exec-{secrets.token_hex(3)}",
        snapshot_id or runtime.snapshot_id,
    )
    _stage(on_stage, f"Sandbox {box.name} ready")

    outcome = _CommandOutcome("", "", TIMEOUT_EXIT_CODE, 0.0, False)
    artifacts: dict[str, bytes] = {}
    notes: list[str] = []

    try:
        _stage(on_stage, "Uploading the script and dataset")
        await _prepare(box, script, inputs)
        _stage(on_stage, "Running the analysis")
        outcome = await _run_script(box, limits)

        if outcome.timed_out:
            notes.extend(_timeout_notes(limits))
        else:
            _stage(on_stage, "Collecting artifacts")
            artifacts, skipped = await _collect_artifacts(
                box, limits.max_artifact_bytes
            )
            notes.extend(skipped)
    finally:
        _stage(on_stage, "Destroying the sandbox")
        notes.extend(await _destroy(box))

    return ExecutionResult(
        sandbox_name=box.name,
        stdout=outcome.stdout,
        stderr=_append_engine_notes(outcome.stderr, notes),
        exit_code=outcome.exit_code,
        duration_seconds=outcome.duration_seconds,
        timed_out=outcome.timed_out,
        artifacts=artifacts,
    )


async def _create_sandbox(
    limits: ExecutionLimits,
    name: str,
    snapshot_id: str | None = None,
) -> Sandbox:
    source = SnapshotSource(snapshot_id=snapshot_id) if snapshot_id else None
    try:
        return await sandbox.create_sandbox(
            name=name,
            persistent=False,
            source=source,
            execution_time_limit=timedelta(seconds=limits.timeout_seconds + 30),
            resources=SandboxResources(vcpus=limits.vcpus, memory=limits.memory_mb),
            network_policy=NetworkPolicy.allow_all()
            if limits.allow_network
            else NetworkPolicy.deny_all(),
            tags={"purpose": "python-execution"},
        )
    except SandboxError as exc:
        raise ExecutionError(
            f"could not create sandbox: {exc}\n\n{SETUP_HINT}"
        ) from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sandbox-poc-exec",
        description="Run a Python script in a Vercel Sandbox and download its artifacts.",
    )
    parser.add_argument("script", type=Path, help="local Python file to execute")
    parser.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="FILE",
        help="file to upload next to the script (repeatable)",
    )
    parser.add_argument(
        "--out", type=Path, default=Path("artifacts"), help="artifact directory"
    )
    parser.add_argument(
        "--timeout", type=float, default=60.0, help="seconds before the run is killed"
    )
    parser.add_argument(
        "--vcpus", type=int, default=2, help="virtual CPUs (2048 MB RAM each)"
    )
    parser.add_argument(
        "--allow-network", action="store_true", help="allow outbound network access"
    )
    parser.add_argument("--name", help="sandbox name (default: exec-<random>)")
    parser.add_argument(
        "--snapshot",
        help="snapshot ID with pandas/matplotlib (default: SANDBOX_SNAPSHOT_ID)",
    )
    return parser


def _read_inputs(paths: list[str]) -> dict[str, bytes]:
    inputs: dict[str, bytes] = {}
    for raw in paths:
        path = Path(raw)
        if not path.is_file():
            raise ExecutionError(f"input is not a file: {path}")
        if path.name in inputs:
            raise ExecutionError(f"duplicate input file name: {path.name}")
        inputs[path.name] = path.read_bytes()
    return inputs


def _print_result(result: ExecutionResult, output_dir: Path) -> None:
    if result.stdout:
        sys.stdout.write(result.stdout)
        if not result.stdout.endswith("\n"):
            print()
    if result.stderr:
        sys.stderr.write(result.stderr)
        if not result.stderr.endswith("\n"):
            print(file=sys.stderr)

    if result.artifacts:
        write_artifacts(result.artifacts, output_dir)

    print(f"sandbox : {result.sandbox_name}")
    print(f"exit    : {result.exit_code}{' (timed out)' if result.timed_out else ''}")
    print(f"duration: {result.duration_seconds:.2f}s")
    print(f"artifacts: {len(result.artifacts)} file(s) -> {output_dir}")


def _run(args: argparse.Namespace) -> int:
    try:
        script = args.script.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read script: {exc}", file=sys.stderr)
        return 2

    try:
        inputs = _read_inputs(args.input)
    except OSError as exc:
        print(f"cannot read input: {exc}", file=sys.stderr)
        return 2
    except ExecutionError as exc:
        print(f"execution failed: {exc}", file=sys.stderr)
        return 2

    try:
        limits = ExecutionLimits(
            timeout_seconds=args.timeout,
            vcpus=args.vcpus,
            allow_network=args.allow_network,
        )
        result = asyncio.run(
            run_python(
                script,
                inputs=inputs,
                limits=limits,
                name=args.name,
                snapshot_id=args.snapshot,
            )
        )
    except (ExecutionError, ValueError) as exc:
        print(f"execution failed: {exc}", file=sys.stderr)
        return 2

    _print_result(result, args.out)
    if result.ok:
        return 0
    return TIMEOUT_EXIT_CODE if result.timed_out else 1


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return _run(args)


if __name__ == "__main__":
    raise SystemExit(main())
