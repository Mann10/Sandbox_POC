"""Build the one-time analysis snapshot with pandas and matplotlib.

This is deliberately separate from the runtime path. Run it when the package
set changes, then put the printed snapshot ID in ``.env``. Every analysis run
starts from that snapshot with network denied.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from vercel import sandbox
from vercel.sandbox import NetworkPolicy, Sandbox, SandboxError, SandboxResources

from .settings import PROJECT_ROOT, SETUP_HINT, SNAPSHOT_ENV, Runtime, bootstrap

REQUIREMENTS = PROJECT_ROOT / "sandbox" / "requirements.txt"
WORK_DIR = "/vercel/work"
OUTPUT_DIR = "/vercel/output"
BUILD_TIMEOUT = timedelta(minutes=20)

WARMUP_SCRIPT = """\
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import tabulate

print(f"python {sys.version.split()[0]}")
print(f"pandas {pd.__version__}")
print(f"matplotlib {matplotlib.__version__}")
print(f"tabulate {tabulate.__version__}")

figure, axes = plt.subplots(figsize=(2, 1))
axes.plot([0, 1], [0, 1])
figure.savefig("/vercel/output/warmup.png", dpi=50)
plt.close(figure)
print("warmup ok")
"""


class SnapshotError(RuntimeError):
    """The snapshot build failed before it produced a usable image."""


@dataclass(frozen=True)
class SnapshotInfo:
    """What the builder prints and the next stage stores."""

    id: str
    region: str | None
    size_bytes: int | None
    expires_at: str | None
    packages: tuple[str, ...]
    warmup: tuple[str, ...]


def _decode(data: bytes | None) -> str:
    return data.decode("utf-8", errors="replace") if data else ""


def _nonempty_lines(text: str) -> tuple[str, ...]:
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def _format_size(size: int | None) -> str:
    if size is None:
        return "unknown"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _format_expiry(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # The API reports milliseconds since the epoch.
        moment = datetime.fromtimestamp(value / 1000, tz=UTC)
        return moment.date().isoformat()
    return str(value)


async def _run_command(
    box: Sandbox,
    args: Sequence[str],
    *,
    cwd: str,
    timeout: float,
    label: str,
) -> str:
    result = await box.run_command(
        "python3",
        list(args),
        cwd=cwd,
        capture_output=True,
        kill_after=timeout,
    )
    if result.returncode != 0:
        detail = _decode(result.stderr).strip() or _decode(result.stdout).strip()
        raise SnapshotError(
            f"{label} failed (exit {result.returncode}): {detail or 'no output'}"
        )
    return _decode(result.stdout)


async def _create_build_sandbox(name: str) -> Sandbox:
    try:
        return await sandbox.create_sandbox(
            name=name,
            persistent=False,
            execution_time_limit=BUILD_TIMEOUT,
            resources=SandboxResources(vcpus=2, memory=4096),
            network_policy=NetworkPolicy.allow_all(),
            tags={"purpose": "snapshot-build"},
        )
    except SandboxError as exc:
        raise SnapshotError(
            f"could not create build sandbox: {exc}\n\n{SETUP_HINT}"
        ) from exc


def _read_requirements(requirements: Path) -> str:
    try:
        text = requirements.read_text(encoding="utf-8")
    except OSError as exc:
        raise SnapshotError(f"cannot read requirements: {exc}") from exc
    if not text.strip():
        raise SnapshotError(f"requirements file is empty: {requirements}")
    return text


async def _write_build_files(box: Sandbox, requirements_text: str) -> None:
    await box.fs.mkdir(WORK_DIR)
    await box.fs.mkdir(OUTPUT_DIR)
    await box.fs.write_text(f"{WORK_DIR}/requirements.txt", requirements_text)
    await box.fs.write_text(f"{WORK_DIR}/warmup.py", WARMUP_SCRIPT)


async def _install_packages(box: Sandbox) -> None:
    await _run_command(
        box,
        [
            "-m",
            "pip",
            "install",
            "--user",
            "--no-cache-dir",
            "-r",
            "requirements.txt",
        ],
        cwd=WORK_DIR,
        timeout=900,
        label="pip install",
    )


async def _warm_up(box: Sandbox) -> tuple[str, ...]:
    return _nonempty_lines(
        await _run_command(
            box, ["warmup.py"], cwd=WORK_DIR, timeout=180, label="import check"
        )
    )


async def _freeze_packages(box: Sandbox) -> tuple[str, ...]:
    return _nonempty_lines(
        await _run_command(
            box,
            ["-m", "pip", "freeze", "--user"],
            cwd=WORK_DIR,
            timeout=60,
            label="pip freeze",
        )
    )


async def _remove_build_files(box: Sandbox) -> None:
    # Keep the snapshot small: only the installed packages should remain.
    for path in ("requirements.txt", "warmup.py"):
        await box.fs.remove(f"{WORK_DIR}/{path}")
    await box.fs.remove(f"{OUTPUT_DIR}/warmup.png")


async def _create_snapshot(box: Sandbox, expiration_days: int) -> object:
    expiration = 0 if expiration_days == 0 else timedelta(days=expiration_days)
    return await box.snapshot(expiration=expiration)


async def _build_in_sandbox(
    box: Sandbox, requirements_text: str, expiration_days: int
) -> tuple[object, tuple[str, ...], tuple[str, ...]]:
    await _write_build_files(box, requirements_text)
    await _install_packages(box)
    warmup = await _warm_up(box)
    packages = await _freeze_packages(box)
    await _remove_build_files(box)
    snapshot = await _create_snapshot(box, expiration_days)
    return snapshot, packages, warmup


async def _destroy_quietly(box: Sandbox) -> None:
    try:
        # Do not pass delete_orphan_snapshots: the snapshot must survive.
        await box.destroy()
    except Exception as exc:  # noqa: BLE001 - cleanup must not hide the result
        print(
            f"warning: could not destroy build sandbox {box.name}: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )


async def build_snapshot(
    requirements: Path = REQUIREMENTS,
    *,
    expiration_days: int = 30,
    name: str | None = None,
    runtime: Runtime | None = None,
) -> SnapshotInfo:
    """Install the requirements once and save a reusable snapshot."""
    if expiration_days < 0:
        raise ValueError("expiration_days must be zero or positive")

    requirements_text = _read_requirements(requirements)
    if runtime is None:
        # The SDK reads credentials from the environment; load the env files first.
        bootstrap()
    box = await _create_build_sandbox(name or f"snapshot-build-{secrets.token_hex(3)}")

    try:
        snapshot, packages, warmup = await _build_in_sandbox(
            box, requirements_text, expiration_days
        )
    finally:
        await _destroy_quietly(box)

    if snapshot is None:
        raise SnapshotError("snapshot was not created")

    return SnapshotInfo(
        id=snapshot.id,
        region=getattr(snapshot, "region", None),
        size_bytes=getattr(snapshot, "size_bytes", None),
        expires_at=_format_expiry(getattr(snapshot, "expires_at", None)),
        packages=packages,
        warmup=warmup,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sandbox-poc-snapshot",
        description="Build the reusable pandas + matplotlib sandbox snapshot.",
    )
    parser.add_argument(
        "--requirements",
        type=Path,
        default=REQUIREMENTS,
        help="requirements file to install",
    )
    parser.add_argument(
        "--expiration-days",
        type=int,
        default=30,
        help="snapshot lifetime after last use; 0 means never expire",
    )
    parser.add_argument("--name", help="build sandbox name")
    parser.add_argument(
        "--json", action="store_true", help="print machine-readable output"
    )
    return parser


def _print_info(info: SnapshotInfo, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(asdict(info), indent=2))
        return

    print("installed:")
    for line in info.warmup:
        print(f"  {line}")
    print(f"\nsnapshot : {info.id}")
    print(f"region   : {info.region or 'unknown'}")
    print(f"size     : {_format_size(info.size_bytes)}")
    print(f"expires  : {info.expires_at or 'never'}")


def _run(args: argparse.Namespace) -> int:
    try:
        info = asyncio.run(
            build_snapshot(
                args.requirements,
                expiration_days=args.expiration_days,
                name=args.name,
            )
        )
    except (SnapshotError, ValueError) as exc:
        print(f"snapshot build failed: {exc}", file=sys.stderr)
        return 1

    _print_info(info, as_json=args.json)
    print(f"\nAdd this to .env:\n{SNAPSHOT_ENV}={info.id}")
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    args = _build_parser().parse_args(argv)
    return _run(args)


if __name__ == "__main__":
    raise SystemExit(main())
