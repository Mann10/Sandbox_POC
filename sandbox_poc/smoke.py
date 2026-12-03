"""Create a sandbox, run commands inside it, then terminate it.

Run with ``uv run sandbox-poc-smoke`` (add ``--keep`` to inspect the sandbox
before deleting it, and ``--name`` to choose a stable name).
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import sys
import time
from datetime import timedelta

from vercel import sandbox
from vercel.sandbox import Sandbox, SandboxError

from .settings import SETUP_HINT, load_env, resolve_credentials

NOTE_FILE = "hello-from-poc.txt"


def _section(title: str) -> None:
    print(f"\n--- {title} ---")


async def _exercise(box: Sandbox) -> None:
    checks: list[tuple[str, str, list[str]]] = [
        ("kernel", "uname", ["-a"]),
        ("os", "sh", ["-lc", "head -n 2 /etc/os-release"]),
        (
            "python",
            "python3",
            [
                "-c",
                (
                    "import platform, sys; "
                    "print(sys.version.split()[0], platform.machine())"
                ),
            ],
        ),
        ("user", "id", ["-un"]),
        ("cwd", "pwd", []),
    ]
    for label, command, args in checks:
        result = await box.run_command(
            command, args, capture_output=True, check=True, kill_after=30
        )
        print(f"{label:>7}: {result.stdout.decode().strip()}")

    await box.fs.write_text(
        NOTE_FILE, "written from the host via the Sandbox file API\n"
    )
    print(f"{'file':>7}: wrote {NOTE_FILE} with box.fs.write_text()")

    result = await box.run_command("cat", [NOTE_FILE], capture_output=True, check=True)
    print(f"{'file':>7}: sandbox reads back {result.stdout.decode().strip()!r}")


def _print_sandbox(box: Sandbox) -> None:
    _section("sandbox")
    print(f"   name: {box.name}")
    print(f" status: {box.status}")
    print(f"  image: {box.image}")
    print(f" region: {box.region}")
    print(f"   size: {box.vcpus} vCPU / {box.memory} MB / cwd {box.cwd}")


async def _run_exercise(box: Sandbox) -> int:
    try:
        _section("commands")
        await _exercise(box)
    except Exception as exc:  # noqa: BLE001 - still clean up below
        print(f"\nSmoke test failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


async def _cleanup(box: Sandbox, *, keep: bool) -> bool:
    if keep:
        print(f"--keep set, leaving sandbox {box.name} running.")
        print(f"  inspect: npx sandbox@latest connect {box.name}")
        print(f"  delete : npx sandbox@latest remove {box.name}")
        return True

    try:
        await box.destroy(delete_orphan_snapshots=True)
        print(f"destroyed sandbox {box.name}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(
            f"cleanup failed for {box.name}: {type(exc).__name__}: {exc}\n"
            f"delete it manually: npx sandbox@latest remove {box.name}",
            file=sys.stderr,
        )
        return False


async def run(name: str, *, keep: bool) -> int:
    load_env()
    creds = resolve_credentials()
    print(f"Project {creds.project_id} | team {creds.team_id} | token <redacted>")

    started = time.perf_counter()
    box = await sandbox.create_sandbox(
        name=name,
        persistent=False,
        execution_time_limit=timedelta(minutes=5),
        tags={"purpose": "poc-smoke-test"},
    )
    _print_sandbox(box)

    exit_code = await _run_exercise(box)

    _section("cleanup")
    if not await _cleanup(box, keep=keep):
        exit_code = 1
    print(f"elapsed: {time.perf_counter() - started:.1f}s")

    return exit_code


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sandbox-poc-smoke",
        description="Create a Vercel Sandbox, run commands in it, then destroy it.",
    )
    parser.add_argument("--name", help="sandbox name (default: poc-<random>)")
    parser.add_argument(
        "--keep",
        action="store_true",
        help="do not destroy the sandbox when the script exits",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    name = args.name or f"poc-{secrets.token_hex(3)}"
    try:
        return asyncio.run(run(name, keep=args.keep))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except SandboxError as exc:
        print(
            f"Sandbox error: {type(exc).__name__}: {exc}\n\n{SETUP_HINT}",
            file=sys.stderr,
        )
        return 1
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
