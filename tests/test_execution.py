"""Unit tests for the execution engine. No network, no real sandbox."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from vercel.sandbox import DirectoryEntry, NetworkPolicy, SnapshotSource

from sandbox_poc import execution, settings
from sandbox_poc.execution import (
    ExecutionError,
    ExecutionLimits,
    ExecutionResult,
    _check_inputs,
    _collect_artifacts,
    run_python,
    write_artifacts,
)


class FakeFs:
    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.dirs: set[str] = set()

    async def mkdir(self, path: object, recursive: bool = True) -> None:
        self.dirs.add(str(path))

    async def write_text(self, path: object, text: str) -> None:
        self.files[str(path)] = text.encode()

    async def write_bytes(self, path: object, data: bytes) -> None:
        self.files[str(path)] = data

    async def read_bytes(self, path: object) -> bytes:
        return self.files[str(path)]

    async def listdir(self, path: object) -> list[DirectoryEntry]:
        prefix = str(path).rstrip("/") + "/"
        entries: dict[str, str] = {}
        for file_path in self.files:
            if file_path.startswith(prefix):
                head, sep, _ = file_path[len(prefix) :].partition("/")
                entries[head] = "directory" if sep else "file"
        return [
            DirectoryEntry(path=name, kind=kind)
            for name, kind in sorted(entries.items())
        ]


class FakeSandbox:
    def __init__(
        self, files: dict[str, bytes] | None = None, completed: object | None = None
    ) -> None:
        self.name = "exec-test"
        self.fs = FakeFs(files)
        self.completed = completed or SimpleNamespace(
            stdout=b"", stderr=b"", returncode=0
        )
        self.destroyed: dict[str, object] = {}
        self.command: tuple[str, list[str], dict[str, object]] | None = None

    async def run_command(
        self, command: str, args: list[str], **kwargs: object
    ) -> object:
        self.command = (command, args, kwargs)
        return self.completed

    async def destroy(self, **kwargs: object) -> None:
        self.destroyed = kwargs


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_real_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "load_env", lambda: ())
    monkeypatch.delenv("SANDBOX_SNAPSHOT_ID", raising=False)


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch) -> FakeSandbox:
    fake = FakeSandbox(files={"/vercel/output/result.json": b'{"ok": true}'})

    async def create(
        limits: ExecutionLimits, name: str, snapshot_id: str | None
    ) -> FakeSandbox:
        return fake

    monkeypatch.setattr(execution, "_create_sandbox", create)
    return fake


def test_input_names_must_be_flat() -> None:
    with pytest.raises(ValueError):
        _check_inputs("print(1)", {"../evil.csv": b"x"}, ExecutionLimits())


def test_script_name_is_reserved() -> None:
    with pytest.raises(ValueError):
        _check_inputs("print(1)", {"script.py": b"x"}, ExecutionLimits())


def test_input_budget_is_enforced() -> None:
    limits = ExecutionLimits(max_input_bytes=5)
    with pytest.raises(ExecutionError):
        _check_inputs("print(1)", {}, limits)


def test_write_artifacts_preserves_relative_paths(tmp_path: Path) -> None:
    written = write_artifacts(
        {"chart.png": b"png", "nested/summary.json": b"{}"}, tmp_path / "run"
    )

    assert [path.relative_to(tmp_path / "run").as_posix() for path in written] == [
        "chart.png",
        "nested/summary.json",
    ]
    assert (tmp_path / "run" / "chart.png").read_bytes() == b"png"
    assert (tmp_path / "run" / "nested" / "summary.json").read_bytes() == b"{}"


def test_write_artifacts_rejects_path_escape(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        write_artifacts({"../evil.txt": b"x"}, tmp_path)


def test_collect_artifacts_recurses_and_respects_budget() -> None:
    fake = FakeSandbox(
        files={
            "/vercel/output/a.txt": b"1234",
            "/vercel/output/nested/b.txt": b"5678",
        }
    )
    artifacts, notes = run(_collect_artifacts(fake, max_bytes=6))
    assert artifacts == {"a.txt": b"1234"}
    assert any("b.txt" in note for note in notes)


def test_run_python_uploads_runs_and_cleans_up(box: FakeSandbox) -> None:
    result = run(
        run_python(
            "print('hi')",
            inputs={"data.csv": b"a,b\n1,2\n"},
            name="exec-test",
        )
    )

    assert isinstance(result, ExecutionResult)
    assert result.ok
    assert result.artifacts == {"result.json": b'{"ok": true}'}
    assert box.fs.files["/vercel/work/script.py"] == b"print('hi')"
    assert box.fs.files["/vercel/work/data.csv"] == b"a,b\n1,2\n"
    assert box.command is not None
    assert box.command[0] == "python3"
    assert box.destroyed == {"delete_orphan_snapshots": True}


def test_run_python_reports_progress_stages(box: FakeSandbox) -> None:
    stages: list[str] = []
    result = run(run_python("print('hi')", name="exec-test", on_stage=stages.append))

    assert result.ok
    assert stages == [
        "Starting a fresh sandbox",
        "Sandbox exec-test ready",
        "Uploading the script and dataset",
        "Running the analysis",
        "Collecting artifacts",
        "Destroying the sandbox",
    ]


def test_run_python_reports_timeout(
    box: FakeSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never_finishes(_box: object, _limits: object) -> None:
        return None

    monkeypatch.setattr(execution, "_execute", never_finishes)
    result = run(run_python("print('slow')", name="exec-test"))

    assert result.timed_out
    assert result.exit_code == 124
    assert result.artifacts == {}
    assert "timed out" in result.stderr
    assert box.destroyed == {"delete_orphan_snapshots": True}


def test_limits_deny_network_and_scale_memory() -> None:
    limits = ExecutionLimits(vcpus=4)
    assert limits.memory_mb == 8192
    assert not limits.allow_network


def test_create_sandbox_uses_deny_all_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def create(**kwargs: object) -> FakeSandbox:
        captured.update(kwargs)
        return FakeSandbox()

    monkeypatch.setattr(execution.sandbox, "create_sandbox", create)
    run(execution._create_sandbox(ExecutionLimits(vcpus=1), "exec-test"))

    assert captured["network_policy"] == NetworkPolicy.deny_all()
    assert captured["persistent"] is False
    assert captured["resources"] == execution.SandboxResources(vcpus=1, memory=2048)
    assert captured["source"] is None


def test_create_sandbox_can_start_from_a_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def create(**kwargs: object) -> FakeSandbox:
        captured.update(kwargs)
        return FakeSandbox()

    monkeypatch.setattr(execution.sandbox, "create_sandbox", create)
    run(execution._create_sandbox(ExecutionLimits(vcpus=1), "exec-test", "snap_123"))

    source = captured["source"]
    assert isinstance(source, SnapshotSource)
    assert source.snapshot_id == "snap_123"
    assert captured["network_policy"] == NetworkPolicy.deny_all()


def test_run_python_reads_the_snapshot_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, str | None] = {}

    async def create(
        limits: ExecutionLimits, name: str, snapshot_id: str | None
    ) -> FakeSandbox:
        captured["snapshot_id"] = snapshot_id
        return FakeSandbox()

    monkeypatch.setattr(execution, "_create_sandbox", create)
    monkeypatch.setenv("SANDBOX_SNAPSHOT_ID", "snap_env")
    run(run_python("print('hi')", name="exec-test"))

    assert captured["snapshot_id"] == "snap_env"
