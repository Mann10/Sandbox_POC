"""Environment loading and credential inspection for the Vercel Sandbox POC."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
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

AI_GATEWAY_BASE_URL = "https://ai-gateway.vercel.sh/v1"
DEFAULT_AI_MODEL = "nvidia/nemotron-3.5-lightning-free"
SNAPSHOT_ENV = "SANDBOX_SNAPSHOT_ID"
AI_SETUP_HINT = (
    "Create an AI Gateway API key at "
    "https://vercel.com/dashboard/ai-gateway/api-keys and set "
    "AI_GATEWAY_API_KEY in .env."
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


LOG_LEVEL_ENV = "SANDBOX_POC_LOG_LEVEL"

TRACING_ENV_VARS: tuple[str, ...] = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2")

_TRUTHY_VALUES = {"1", "true", "yes", "on"}


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in _TRUTHY_VALUES


def tracing_enabled() -> bool:
    """Whether LangSmith tracing is switched on through the environment.

    The SDK accepts either ``LANGSMITH_TRACING`` or the older
    ``LANGCHAIN_TRACING_V2``; both are treated the same here.
    """
    return any(_is_truthy(os.environ.get(name)) for name in TRACING_ENV_VARS)


def _log_level(name: str) -> int:
    if name in {"OFF", "NONE", "0", "FALSE"}:
        return logging.CRITICAL + 1
    return getattr(logging, name, logging.INFO)


def configure_logging() -> None:
    """Send project logs to the terminal where Streamlit is running.

    The level comes from ``SANDBOX_POC_LOG_LEVEL`` (default ``INFO``). Set it
    to ``WARNING`` to hide prompts and responses, or ``OFF`` to silence the
    project logger entirely.
    """
    name = (_env(LOG_LEVEL_ENV) or "INFO").upper()
    level = _log_level(name)

    package_logger = logging.getLogger("sandbox_poc")
    if not package_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
                datefmt="%H:%M:%S",
            )
        )
        package_logger.addHandler(handler)
    package_logger.setLevel(level)
    package_logger.propagate = False


def sandbox_snapshot_id() -> str | None:
    """The prepared runtime snapshot, if one has been built."""
    return _env(SNAPSHOT_ENV)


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


AIAuthMode = Literal["api-key", "oidc", "missing"]


@dataclass(frozen=True)
class AISettings:
    """The AI Gateway configuration the next stage will use."""

    model: str
    base_url: str
    auth: AIAuthMode

    @property
    def ok(self) -> bool:
        return self.auth != "missing"

    def __repr__(self) -> str:
        return (
            f"AISettings(model={self.model!r}, base_url={self.base_url!r}, "
            f"auth={self.auth!r})"
        )


def _ai_token_from_env() -> str | None:
    """The AI Gateway token: an explicit key first, then a Vercel OIDC token."""
    return _env("AI_GATEWAY_API_KEY") or _env("VERCEL_OIDC_TOKEN")


def detect_ai() -> AISettings:
    """Read AI Gateway settings from the environment (no network)."""
    if not _ai_token_from_env():
        auth: AIAuthMode = "missing"
    elif _env("AI_GATEWAY_API_KEY"):
        auth = "api-key"
    else:
        auth = "oidc"

    return AISettings(
        model=_env("AI_MODEL") or DEFAULT_AI_MODEL,
        base_url=(_env("AI_GATEWAY_BASE_URL") or AI_GATEWAY_BASE_URL).rstrip("/"),
        auth=auth,
    )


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


@dataclass(frozen=True)
class Runtime:
    """One resolved snapshot of the environment the app runs with.

    :func:`bootstrap` creates it once per entry point and passes it down, so
    every stage sees the same auth, AI configuration, snapshot, and tracing
    state instead of re-reading the environment.
    """

    sandbox_auth: AuthStatus
    ai: AISettings
    snapshot_id: str | None
    tracing: bool
    loaded_env_files: tuple[Path, ...]
    _ai_token: str | None = field(default=None, repr=False, compare=False)
    _credentials: Credentials | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def ai_token(self) -> str | None:
        """The token the AI Gateway client should send, if any."""
        return self._ai_token

    def credentials(self) -> Credentials:
        """Resolve Vercel credentials once and reuse them for this runtime."""
        cached = self._credentials
        if cached is None:
            cached = resolve_credentials()
            object.__setattr__(self, "_credentials", cached)
        return cached


def bootstrap() -> Runtime:
    """Load the environment and resolve the values one run depends on.

    Called once per entry point. The env files are read on every call, so
    changes are visible on the next run; values already present in the
    process environment are not overridden.
    """
    loaded = load_env()
    return Runtime(
        sandbox_auth=detect_auth(),
        ai=detect_ai(),
        snapshot_id=sandbox_snapshot_id(),
        tracing=tracing_enabled(),
        loaded_env_files=loaded,
        _ai_token=_ai_token_from_env(),
    )
