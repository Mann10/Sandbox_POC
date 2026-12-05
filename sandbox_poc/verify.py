"""Offline installation checks, plus an optional live API call.

Run with ``uv run sandbox-poc-verify`` or ``uv run sandbox-poc-verify --online``.
"""

from __future__ import annotations

import argparse
import asyncio
import platform
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .settings import (
    ENV_FILES,
    SETUP_HINT,
    AuthStatus,
    Runtime,
    bootstrap,
)

MIN_PYTHON = (3, 11)


def _describe(exc: BaseException) -> str:
    if isinstance(exc, RuntimeError):
        text = str(exc)
    else:
        text = f"{type(exc).__name__}: {exc}"
    lowered = text.lower()
    auth_problem = any(
        word in lowered
        for word in ("401", "403", "unauthorized", "forbidden", "credential", "token")
    )
    if auth_problem and "npx vercel@latest" not in text:
        text += f"\n\n{SETUP_HINT}"
    return text


async def _online_check() -> str:
    from vercel import sandbox

    seen = 0
    async for _box in sandbox.query_sandboxes(page_size=1):
        seen += 1
        break
    return "listed sandboxes" if seen else "listed sandboxes (none exist yet)"


@dataclass
class _Reporter:
    """Print pass/fail lines and count failures."""

    failures: int = 0

    def report(self, ok: bool, label: str, detail: str = "") -> None:
        if not ok:
            self.failures += 1
        suffix = f": {detail}" if detail else ""
        print(f"{'[ok]  ' if ok else '[FAIL]'} {label}{suffix}")

    def check(self, label: str, fn: Callable[[], str]) -> None:
        try:
            self.report(True, label, fn())
        except Exception as exc:  # noqa: BLE001 - report every failure, keep going
            self.report(False, label, _describe(exc))


def _check_python(reporter: _Reporter) -> None:
    reporter.report(
        sys.version_info >= MIN_PYTHON,
        f"Python >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
        platform.python_version(),
    )


def _check_sdk(reporter: _Reporter) -> None:
    def sdk_info() -> str:
        import vercel.sandbox  # noqa: F401
        from vercel.sandbox.version import __version__

        return f"vercel-sandbox {__version__}"

    reporter.check("SDK import", sdk_info)


def _check_support_libraries(reporter: _Reporter) -> None:
    def support_info() -> str:
        from importlib.metadata import version

        return (
            f"python-dotenv {version('python-dotenv')}, "
            f"anyio {version('anyio')}, pydantic {version('pydantic')}"
        )

    reporter.check("Support libraries", support_info)


def _check_environment(
    reporter: _Reporter, loaded: tuple[Path, ...], status: AuthStatus
) -> None:
    if loaded:
        names = ", ".join(path.name for path in loaded)
        reporter.report(True, "Environment file", names)
    elif status.ok:
        reporter.report(
            True, "Environment file", "none found; using process environment"
        )
    else:
        names = " or ".join(path.name for path in ENV_FILES)
        reporter.report(False, "Environment file", f"none found ({names})")


def _check_auth(reporter: _Reporter, status: AuthStatus) -> None:
    if not status.ok:
        reporter.report(False, "Auth mode", f"missing {', '.join(status.missing)}")
        return
    target = (
        f"project {status.project_id or '<from token>'}, "
        f"team {status.team_id or '<from token>'}"
    )
    reporter.report(True, f"Auth mode: {status.mode}", target)


def _check_credentials(reporter: _Reporter, runtime: Runtime) -> None:
    def credentials_info() -> str:
        creds = runtime.credentials()
        return f"team {creds.team_id}, project {creds.project_id}, token <redacted>"

    reporter.check("Credential resolution", credentials_info)


def _check_online(reporter: _Reporter) -> None:
    if reporter.failures:
        print("\nSkipping --online check until the local checks pass.")
        return
    try:
        detail = asyncio.run(_online_check())
        reporter.report(True, "Sandbox API call", detail)
    except Exception as exc:  # noqa: BLE001
        reporter.report(False, "Sandbox API call", _describe(exc))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sandbox-poc-verify",
        description="Verify the Vercel Sandbox SDK installation and credentials.",
    )
    parser.add_argument(
        "--online",
        action="store_true",
        help="also call the Sandbox API to validate credentials end to end",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    reporter = _Reporter()

    print("Vercel Sandbox POC - installation check\n")

    _check_python(reporter)
    _check_sdk(reporter)
    _check_support_libraries(reporter)

    runtime = bootstrap()
    status = runtime.sandbox_auth
    _check_environment(reporter, runtime.loaded_env_files, status)
    _check_auth(reporter, status)
    _check_credentials(reporter, runtime)

    if args.online:
        _check_online(reporter)

    print()
    if reporter.failures:
        print(f"{reporter.failures} check(s) failed.")
        return 1

    print("All checks passed.")
    if not args.online:
        print("Next: uv run sandbox-poc-verify --online")
        print("Then: uv run sandbox-poc-smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
