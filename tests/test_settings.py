"""Tests for credential detection. These never touch the network."""

from __future__ import annotations

import pytest

from sandbox_poc.settings import ACCESS_TOKEN_VARS, Credentials, detect_auth


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("VERCEL_OIDC_TOKEN", *ACCESS_TOKEN_VARS):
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
