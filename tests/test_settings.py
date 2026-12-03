"""Tests for credential detection. These never touch the network."""

from __future__ import annotations

import pytest

from sandbox_poc.settings import (
    ACCESS_TOKEN_VARS,
    AI_GATEWAY_BASE_URL,
    DEFAULT_AI_MODEL,
    SNAPSHOT_ENV,
    TRACING_ENV_VARS,
    Credentials,
    detect_ai,
    detect_auth,
    sandbox_snapshot_id,
    tracing_enabled,
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "VERCEL_OIDC_TOKEN",
        *ACCESS_TOKEN_VARS,
        "AI_GATEWAY_API_KEY",
        "AI_MODEL",
        "AI_GATEWAY_BASE_URL",
        SNAPSHOT_ENV,
        *TRACING_ENV_VARS,
    ):
        monkeypatch.delenv(name, raising=False)


def test_missing_when_nothing_is_set() -> None:
    status = detect_auth()
    assert status.mode == "missing"
    assert not status.ok
    assert set(status.missing) == set(ACCESS_TOKEN_VARS)


def test_access_token_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_TOKEN", "tok")
    monkeypatch.setenv("VERCEL_TEAM_ID", "team_123")
    monkeypatch.setenv("VERCEL_PROJECT_ID", "prj_123")

    status = detect_auth()
    assert status.mode == "access-token"
    assert status.ok
    assert status.team_id == "team_123"
    assert status.project_id == "prj_123"


def test_oidc_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "header.payload.signature")

    status = detect_auth()
    assert status.mode == "oidc"
    assert status.ok


def test_partial_access_token_lists_the_gaps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_TOKEN", "tok")

    status = detect_auth()
    assert status.mode == "missing"
    assert set(status.missing) == {"VERCEL_TEAM_ID", "VERCEL_PROJECT_ID"}


def test_credentials_repr_hides_the_token() -> None:
    text = repr(Credentials(token="super-secret", team_id="team_1", project_id="prj_1"))
    assert "super-secret" not in text
    assert "redacted" in text


def test_ai_defaults_to_the_free_model() -> None:
    settings = detect_ai()
    assert settings.model == DEFAULT_AI_MODEL
    assert settings.base_url == AI_GATEWAY_BASE_URL
    assert settings.auth == "missing"
    assert not settings.ok


def test_ai_reads_an_api_key_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "gw-secret")
    monkeypatch.setenv("AI_MODEL", "openai/gpt-5-mini")
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://example.test/v1/")

    settings = detect_ai()
    assert settings.auth == "api-key"
    assert settings.ok
    assert settings.model == "openai/gpt-5-mini"
    assert settings.base_url == "https://example.test/v1"
    assert "gw-secret" not in repr(settings)


def test_ai_can_fall_back_to_oidc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "header.payload.signature")
    settings = detect_ai()
    assert settings.auth == "oidc"
    assert settings.ok


def test_snapshot_id_is_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    assert sandbox_snapshot_id() is None

    monkeypatch.setenv(SNAPSHOT_ENV, " snap_123 ")
    assert sandbox_snapshot_id() == "snap_123"


def test_tracing_is_off_by_default() -> None:
    assert not tracing_enabled()


@pytest.mark.parametrize("name", TRACING_ENV_VARS)
def test_tracing_reads_either_env_var(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "true")
    assert tracing_enabled()


def test_tracing_ignores_falsey_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "0")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    assert not tracing_enabled()
