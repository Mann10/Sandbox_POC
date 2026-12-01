"""Environment loading and credential inspection for the Vercel Sandbox POC."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_FILES: tuple[Path, ...] = (PROJECT_ROOT / ".env.local", PROJECT_ROOT / ".env")

# Access-token auth needs all three; OIDC auth needs only VERCEL_OIDC_TOKEN.
ACCESS_TOKEN_VARS: tuple[str, ...] = (
    "VERCEL_TOKEN",
    "VERCEL_TEAM_ID",
    "VERCEL_PROJECT_ID",
)

AuthMode = Literal["oidc", "access-token", "missing"]

SETUP_HINT = (
    "Authenticate from the project root:\n"
    "  npx vercel@latest login\n"
    "  npx vercel@latest link\n"
    "  npx vercel@latest env pull\n"
    "`vercel env pull` writes .env.local with a VERCEL_OIDC_TOKEN that expires "
    "after about 12 hours; re-run it when auth starts failing."
)


def load_env() -> tuple[Path, ...]:
    """Load .env.local, then .env, without overriding existing env vars."""
    loaded: list[Path] = []
    for path in ENV_FILES:
        if path.is_file():
            load_dotenv(dotenv_path=path, override=False)
            loaded.append(path)
    return tuple(loaded)


def _env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


@dataclass(frozen=True)
class AuthStatus:
    """Best-effort view of the credentials the SDK will pick up."""

    mode: AuthMode
    project_id: str | None = None
    team_id: str | None = None
    missing: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.mode != "missing"


def detect_auth() -> AuthStatus:
    """Classify auth from environment variables only (no network, no SDK)."""
    if _env("VERCEL_OIDC_TOKEN"):
        # Project and team are decoded from the token payload by the SDK
        # when the explicit variables are absent.
        return AuthStatus(
            mode="oidc",
            project_id=_env("VERCEL_PROJECT_ID"),
            team_id=_env("VERCEL_TEAM_ID"),
        )

    missing = tuple(name for name in ACCESS_TOKEN_VARS if not _env(name))
    if not missing:
        return AuthStatus(
            mode="access-token",
            project_id=_env("VERCEL_PROJECT_ID"),
            team_id=_env("VERCEL_TEAM_ID"),
        )
    return AuthStatus(mode="missing", missing=missing)


@dataclass(frozen=True)
class Credentials:
    token: str
    team_id: str
    project_id: str

    def __repr__(self) -> str:
        # Keep tokens out of logs and tracebacks.
        return (
            f"Credentials(team_id={self.team_id!r}, "
            f"project_id={self.project_id!r}, token='<redacted>')"
        )


def resolve_credentials() -> Credentials:
    """Resolve credentials the same way the SDK does, without network I/O."""
    from vercel.oidc.credentials import get_credentials

    try:
        resolved = get_credentials()
    except Exception as exc:
        raise RuntimeError(
            f"Could not resolve Vercel credentials: {exc}\n\n{SETUP_HINT}"
        ) from exc

    return Credentials(
        token=resolved.token,
        team_id=resolved.team_id,
        project_id=resolved.project_id,
    )
