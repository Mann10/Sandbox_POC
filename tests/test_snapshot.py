"""Unit tests for the one-time snapshot builder. No network, no real sandbox."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from vercel.sandbox import NetworkPolicy

from sandbox_poc import settings
from sandbox_poc import snapshot as snapshot_module
from sandbox_poc.snapshot import SnapshotInfo, _format_expiry, build_snapshot


class FakeFs:
    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.dirs: set[str] = set()
        self.removed: list[str] = []

    async def mkdir(self, path: object, recursive: bool = True) -> None:
        self.dirs.add(str(path))

    async def write_text(self, path: object, text: str) -> None:
        self.files[str(path)] = text

    async def remove(self, path: object) -> None:
        self.removed.append(str(path))
        self.files.pop(str(path), None)


class FakeBox:
    name = "snapshot-build-test"

    def __init__(self) -> None:
        self.fs = FakeFs()
        self.commands: list[tuple[str, list[str], dict[str, object]]] = []
        self.snapshot_expiration: object = None
        self.destroyed: dict[str, object] | None = None
        self.captured: dict[str, object] = {}

    async def run_command(
        self, command: str, args: list[str], **kwargs: object
    ) -> SimpleNamespace:
        self.commands.append((command, list(args), kwargs))
        if "freeze" in args:
            stdout = b"matplotlib==3.11.2\npandas==3.1.2\n"
        elif args == ["warmup.py"]:
            stdout = b"python 3.14.4\npandas 3.1.2\nmatplotlib 3.11.2\nwarmup ok\n"
        else:
            stdout = b"installed\n"
        return SimpleNamespace(returncode=0, stdout=stdout, stderr=b"")

    async def snapshot(self, *, expiration: object) -> SimpleNamespace:
        self.snapshot_expiration = expiration
        return SimpleNamespace(
            id="snap_test",
            region="iad1",
            size_bytes=123_456,
            expires_at=None,
        )

    async def destroy(self, **kwargs: object) -> None:
        self.destroyed = kwargs


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_real_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "load_env", lambda: ())


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch) -> FakeBox:
    fake = FakeBox()

    async def create(**kwargs: object) -> FakeBox:
        fake.captured.update(kwargs)
        return fake

    monkeypatch.setattr(snapshot_module.sandbox, "create_sandbox", create)
    return fake


def test_requirements_are_pinned() -> None:
    text = snapshot_module.REQUIREMENTS.read_text(encoding="utf-8")
    assert "pandas==" in text
    assert "matplotlib==" in text


def test_expiry_epoch_is_rendered_as_a_date() -> None:
    assert _format_expiry(0) == "1970-01-01"
    assert _format_expiry(None) is None


def test_build_snapshot_installs_warms_and_preserves_the_snapshot(
    box: FakeBox, tmp_path: Path
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("pandas==3.1.2\nmatplotlib==3.11.2\n", encoding="utf-8")

    info = run(build_snapshot(requirements, expiration_days=30))

    assert isinstance(info, SnapshotInfo)
    assert info.id == "snap_test"
    assert info.region == "iad1"
    assert info.packages == ("matplotlib==3.11.2", "pandas==3.1.2")
    assert "warmup ok" in info.warmup

    assert box.captured["network_policy"] == NetworkPolicy.allow_all()
    assert box.captured["persistent"] is False
    assert box.snapshot_expiration == timedelta(days=30)
    assert box.destroyed == {}

    commands = [command for _, command, _ in box.commands]
    assert commands[0][:5] == ["-m", "pip", "install", "--user", "--no-cache-dir"]
    assert commands[1] == ["warmup.py"]
    assert commands[2] == ["-m", "pip", "freeze", "--user"]

    assert "/vercel/work/requirements.txt" not in box.fs.files
    assert "/vercel/work/warmup.py" not in box.fs.files
    assert "/vercel/output/warmup.png" in box.fs.removed


def test_expiration_zero_means_never(box: FakeBox, tmp_path: Path) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("pandas==3.1.2\n", encoding="utf-8")

    run(build_snapshot(requirements, expiration_days=0))
    assert box.snapshot_expiration == 0
