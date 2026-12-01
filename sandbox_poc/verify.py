"""Offline installation checks, plus an optional live API call.

Run with ``uv run sandbox-poc-verify`` or ``uv run sandbox-poc-verify --online``.
"""

from __future__ import annotations

import argparse
import asyncio
import platform
import sys
from typing import Callable

from .settings import ENV_FILES, SETUP_HINT, detect_auth, load_env, resolve_credentials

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sandbox-poc-verify",
        description="Verify the Vercel Sandbox SDK installation and credentials.",
    )
    parser.add_argument(
        "--online",
        action="store_true",
        help="also call the Sandbox API to validate credentials end to end",
    )
    args = parser.parse_args(argv)

    failures = 0

    def report(ok: bool, label: str, detail: str = "") -> None:
        nonlocal failures
        if not ok:
            failures += 1
        suffix = f": {detail}" if detail else ""
        print(f"{'[ok]  ' if ok else '[FAIL]'} {label}{suffix}")

    def check(label: str, fn: Callable[[], str]) -> None:
        try:
            report(True, label, fn())
        except Exception as exc:  # noqa: BLE001 - report every failure, keep going
            report(False, label, _describe(exc))

    print("Vercel Sandbox POC - installation check\n")

    report(
        sys.version_info >= MIN_PYTHON,
        f"Python >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
        platform.python_version(),
    )

    def sdk_info() -> str:
        import vercel.sandbox  # noqa: F401
        from vercel.sandbox.version import __version__

        return f"vercel-sandbox {__version__}"

    check("SDK import", sdk_info)

    def support_info() -> str:
        from importlib.metadata import version

        return (
            f"python-dotenv {version('python-dotenv')}, "
            f"anyio {version('anyio')}, pydantic {version('pydantic')}"
        )

    check("Support libraries", support_info)

    loaded = load_env()
    status = detect_auth()
    if loaded:
        report(True, "Environment file", ", ".join(path.name for path in loaded))
    elif status.ok:
        report(True, "Environment file", "none found; using process environment")
    else:
        names = " or ".join(path.name for path in ENV_FILES)
        report(False, "Environment file", f"none found ({names})")

    if status.ok:
        target = f"project {status.project_id or '<from token>'}, team {status.team_id or '<from token>'}"
        report(True, f"Auth mode: {status.mode}", target)
    else:
        report(False, "Auth mode", f"missing {', '.join(status.missing)}")

    def credentials_info() -> str:
        creds = resolve_credentials()
        return f"team {creds.team_id}, project {creds.project_id}, token <redacted>"

    check("Credential resolution", credentials_info)

    if args.online:
        if failures:
            print("\nSkipping --online check until the local checks pass.")
        else:
            try:
                detail = asyncio.run(_online_check())
                report(True, "Sandbox API call", detail)
            except Exception as exc:  # noqa: BLE001
                report(False, "Sandbox API call", _describe(exc))

    print()
    if failures:
        print(f"{failures} check(s) failed.")
        return 1

    print("All checks passed.")
    if not args.online:
        print("Next: uv run sandbox-poc-verify --online")
        print("Then: uv run sandbox-poc-smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
