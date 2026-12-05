"""Streamlit UI for the schema-only CSV analysis proof of concept.

Run it with::

    uv run streamlit run app.py

The flow is deliberately one-way: profile the CSV locally, send only the
data-free schema to the model, stream one generated script, run it once in a
fresh sandbox, and show the artifacts. There is no retry or repair loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import streamlit as st

from sandbox_poc.execution import (
    ExecutionError,
    ExecutionLimits,
    ExecutionResult,
    run_python,
    write_artifacts,
)
from sandbox_poc.ingestion import Dataset, DatasetError, ingest_csv
from sandbox_poc.llm import LLMError, generate_code
from sandbox_poc.settings import (
    AI_SETUP_HINT,
    PROJECT_ROOT,
    SNAPSHOT_ENV,
    Runtime,
    bootstrap,
    configure_logging,
)

ARTIFACTS_ROOT = PROJECT_ROOT / "artifacts"

PRIVACY = (
    "**Your data stays in the sandbox.** The AI receives only the schema and "
    "your question: column names, types, nullability, distinct counts, row "
    "count, delimiter, and encoding. It never receives rows, sample values, "
    "top values, or aggregates. Avoid pasting raw rows into the question."
)

ONE_WAY = (
    "**One pass only.** Each question is independent: code is generated once "
    "and run once. There is no automatic retry or self-correction. If "
    "something fails, the reason is shown below."
)

TEXT_SUFFIXES = {".txt", ".log", ".csv", ".tsv"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
PREVIEW_CHARS = 20_000


@dataclass(frozen=True)
class _SidebarState:
    dataset: Dataset | None
    runtime: Runtime


def _schema_rows(dataset: Dataset) -> list[dict[str, object]]:
    schema = dataset.schema()
    return [
        {
            "column": column["name"],
            "type": column["type"],
            "nullable": column["nullable"],
            "distinct": column["distinct"],
        }
        for column in schema["columns"]
    ]


def _clear_dataset() -> None:
    st.session_state.dataset = None
    st.session_state.dataset_error = None
    st.session_state.dataset_key = None


def _set_dataset_error(message: str, key: str) -> None:
    st.session_state.dataset = None
    st.session_state.dataset_error = message
    st.session_state.dataset_key = key


def _remember_dataset(dataset: Dataset, key: str) -> None:
    st.session_state.dataset = dataset
    st.session_state.dataset_error = None
    st.session_state.dataset_key = key


def _parse_declared_schema(
    schema_bytes: bytes,
) -> tuple[dict[str, object] | None, str | None]:
    try:
        parsed = json.loads(schema_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"Schema JSON is not valid: {exc}"
    if not isinstance(parsed, dict):
        return None, "Schema JSON must be an object with a 'columns' list."
    return parsed, None


def _sync_dataset(csv_file: Any, schema_file: Any) -> Dataset | None:
    """Ingest the uploads once per distinct pair and keep the result in session."""
    if csv_file is None:
        _clear_dataset()
        return None

    data = csv_file.getvalue()
    schema_bytes = schema_file.getvalue() if schema_file is not None else b""
    key = hashlib.sha256(data + b"\0" + schema_bytes).hexdigest()
    if st.session_state.dataset_key == key:
        return st.session_state.dataset

    # New data means a new conversation: old results describe old columns.
    st.session_state.turns = []

    declared = None
    if schema_file is not None:
        declared, error = _parse_declared_schema(schema_bytes)
        if error:
            _set_dataset_error(error, key)
            return None

    try:
        with st.spinner("Profiling the CSV..."):
            dataset = ingest_csv(csv_file.name, data, schema=declared)
    except DatasetError as exc:
        _set_dataset_error(str(exc), key)
        return None

    _remember_dataset(dataset, key)
    return dataset


def _failure_reason(result: ExecutionResult) -> str:
    """The last useful line of stderr, without engine notes."""
    if result.timed_out:
        return "the script timed out."
    for line in reversed(result.stderr.splitlines()):
        text = line.strip()
        if text and not text.startswith("[engine]"):
            return text if len(text) <= 300 else text[:297] + "..."
    return f"the script exited with code {result.exit_code}."


def _truncate_for_preview(text: str) -> str:
    if len(text) <= PREVIEW_CHARS:
        return text
    st.caption(
        f"Previewing the first {PREVIEW_CHARS:,} of {len(text):,} characters. "
        "Download for the full file."
    )
    return text[:PREVIEW_CHARS] + "\n..."


def _render_json_artifact(data: bytes) -> None:
    try:
        st.json(json.loads(data.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError):
        st.code(data.decode("utf-8", errors="replace"), language="json")


def _render_artifact(name: str, data: bytes, *, key_prefix: str) -> None:
    suffix = Path(name).suffix.lower()
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"

    if suffix in IMAGE_SUFFIXES:
        st.image(data, caption=name)
    elif suffix == ".json":
        _render_json_artifact(data)
    elif suffix == ".md":
        st.markdown(_truncate_for_preview(data.decode("utf-8", errors="replace")))
    elif suffix in TEXT_SUFFIXES:
        st.code(
            _truncate_for_preview(data.decode("utf-8", errors="replace")),
            language="text",
        )
    else:
        st.caption(f"{len(data):,} bytes")

    st.download_button(
        "Download",
        data=data,
        file_name=Path(name).name,
        mime=mime,
        key=f"{key_prefix}-{name}",
    )


def _save_artifacts(result: ExecutionResult, turn_index: int) -> str | None:
    """Persist a run's artifacts under artifacts/turn_<n>_<timestamp>/."""
    if not result.artifacts:
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    run_dir = ARTIFACTS_ROOT / f"turn_{turn_index:02d}_{stamp}"
    write_artifacts(result.artifacts, run_dir)
    return str(run_dir)


def _render_stream(label: str, text: str, *, expanded: bool) -> None:
    if text.strip():
        with st.expander(label, expanded=expanded):
            st.code(text.rstrip(), language="text")


def _render_artifacts(
    result: ExecutionResult, *, key_prefix: str, saved_dir: str | None
) -> None:
    if not result.artifacts:
        st.caption("No files were written to /vercel/output.")
        return

    st.markdown("**Artifacts**")
    if saved_dir:
        st.caption(f"Saved to `{saved_dir}`")
    for name, data in sorted(result.artifacts.items()):
        _render_artifact(name, data, key_prefix=key_prefix)


def _render_result(
    result: ExecutionResult, *, key_prefix: str, saved_dir: str | None = None
) -> None:
    if not result.ok:
        st.caption(
            f"Exit code {result.exit_code} · {result.duration_seconds:.1f}s"
            + (" · timed out" if result.timed_out else "")
        )

    _render_stream("Sandbox output", result.stdout, expanded=result.ok)
    _render_stream("Sandbox stderr", result.stderr, expanded=not result.ok)
    _render_artifacts(result, key_prefix=key_prefix, saved_dir=saved_dir)


def _render_turn_code(turn: dict[str, Any], index: int) -> None:
    if not turn.get("code"):
        return
    with st.expander("Generated Python", expanded=False):
        st.code(turn["code"], language="python")
        st.download_button(
            "Download script",
            data=turn["code"],
            file_name=f"analysis_{index}.py",
            mime="text/x-python",
            key=f"download-code-{index}",
        )


def _render_turn_progress(turn: dict[str, Any], result: ExecutionResult) -> None:
    if not turn.get("stages"):
        return
    with st.expander("Sandbox progress", expanded=False):
        for stage in turn["stages"]:
            st.write(f"- {stage}")
        st.caption(f"Sandbox: `{result.sandbox_name}`")


def _render_turn(index: int, turn: dict[str, Any]) -> None:
    with st.chat_message("user"):
        st.markdown(turn["question"])

    with st.chat_message("assistant"):
        _render_turn_code(turn, index)

        if turn.get("engine_error"):
            st.error(f"The analysis failed. Reason: {turn['engine_error']}")
            return

        result = turn.get("result")
        if result is None:
            st.info("No result was recorded for this request.")
            return

        _render_turn_progress(turn, result)

        if result.ok:
            st.success(f"Analysis complete in {result.duration_seconds:.1f}s.")
        else:
            st.error(f"The analysis failed. Reason: {_failure_reason(result)}")

        _render_result(
            result,
            key_prefix=f"turn-{index}",
            saved_dir=turn.get("artifact_dir"),
        )


def _configure_page() -> Runtime:
    st.set_page_config(page_title="Sandbox Analyst", page_icon="🧪", layout="wide")
    runtime = bootstrap()
    configure_logging()
    return runtime


def _init_session_state() -> None:
    for name, default in (
        ("turns", []),
        ("dataset", None),
        ("dataset_error", None),
        ("dataset_key", None),
    ):
        if name not in st.session_state:
            st.session_state[name] = default


def _render_dataset_summary(dataset: Dataset) -> None:
    st.divider()
    st.subheader("Dataset")
    st.write(f"**{dataset.name}**")
    st.caption(
        f"{dataset.profile.rows:,} rows × {dataset.profile.columns} columns · "
        f"{dataset.profile.encoding}, delimiter {dataset.profile.delimiter!r}"
    )
    st.dataframe(_schema_rows(dataset), hide_index=True)
    st.caption("This schema is the only dataset detail sent to the AI.")
    st.download_button(
        "Download schema JSON",
        data=json.dumps(dataset.schema(), indent=2) + "\n",
        file_name=f"{Path(dataset.name).stem}_schema.json",
        mime="application/json",
        key="download-inferred-schema",
    )
    if dataset.profile.warnings:
        with st.expander("Dataset notes"):
            for warning in dataset.profile.warnings:
                st.write(f"- {warning}")


def _render_upload_controls() -> Dataset | None:
    st.header("Upload")
    csv_file = st.file_uploader("CSV dataset", type=["csv"])
    schema_file = st.file_uploader("Schema JSON (optional)", type=["json"])
    st.caption(
        'Schema shape: `{"columns": [{"name": "revenue", '
        '"type": "number", "nullable": false}]}`'
    )

    dataset = _sync_dataset(csv_file, schema_file)

    if st.session_state.dataset_error:
        st.error(st.session_state.dataset_error)

    if dataset is not None:
        _render_dataset_summary(dataset)

    return dataset


def _render_runtime_status(runtime: Runtime) -> None:
    auth = runtime.sandbox_auth
    if auth.ok:
        st.success(f"Vercel auth ready · {auth.mode}")
    else:
        st.error("Vercel credentials missing. Run `npx vercel@latest env pull`.")

    ai = runtime.ai
    if ai.ok:
        st.success(f"AI Gateway ready · `{ai.model}`")
    else:
        st.error("AI Gateway key missing. Add `AI_GATEWAY_API_KEY` to `.env`.")

    if runtime.snapshot_id:
        st.success("Analysis snapshot configured")
    else:
        st.warning(
            f"No `{SNAPSHOT_ENV}` set. pandas and matplotlib may be missing. "
            "Run `uv run sandbox-poc-snapshot`."
        )


def _render_sidebar(runtime: Runtime) -> _SidebarState:
    with st.sidebar:
        dataset = _render_upload_controls()

        st.divider()
        st.subheader("Runtime")
        _render_runtime_status(runtime)

        st.divider()
        if st.button("Clear chat"):
            st.session_state.turns = []

    return _SidebarState(dataset=dataset, runtime=runtime)


def _render_header() -> None:
    st.title("Sandbox Analyst")
    st.caption(
        "Ask a question about your CSV. The model writes the code; a fresh "
        "Vercel Sandbox runs it with network access denied."
    )
    st.info(PRIVACY, icon="🔒")
    st.caption(ONE_WAY)


def _render_history() -> None:
    for index, turn in enumerate(st.session_state.turns):
        _render_turn(index, turn)


def _new_turn(question: str) -> dict[str, Any]:
    return {
        "question": question,
        "code": "",
        "stages": [],
        "result": None,
        "engine_error": None,
        "artifact_dir": None,
    }


def _generate_script(
    prompt: str,
    dataset: Dataset,
    turn: dict[str, Any],
    turn_index: int,
    runtime: Runtime,
) -> str | None:
    code_area = st.empty()
    parts: list[str] = []
    last_update = {"at": 0.0}

    def on_delta(delta: str) -> None:
        parts.append(delta)
        now = time.monotonic()
        if now - last_update["at"] >= 0.08:
            code_area.code("".join(parts), language="python")
            last_update["at"] = now

    try:
        with st.spinner("Writing the analysis script..."):
            code = generate_code(
                prompt, dataset.schema(), on_delta=on_delta, runtime=runtime
            )
    except LLMError as exc:
        code_area.empty()
        st.error(f"The analysis failed. Reason: {exc}")
        turn["engine_error"] = f"Code generation failed: {exc}"
        return None

    turn["code"] = code
    code_area.code(code, language="python")
    st.download_button(
        "Download script",
        data=code,
        file_name=f"analysis_{turn_index}.py",
        mime="text/x-python",
        key=f"download-code-{turn_index}",
    )
    st.caption("Generated Python · running it once in the sandbox")
    return code


def _update_run_status(status: Any, result: ExecutionResult) -> None:
    if result.ok:
        status.update(
            label=f"Finished in {result.duration_seconds:.1f}s",
            state="complete",
            expanded=False,
        )
    else:
        status.update(label="The analysis failed", state="error", expanded=False)


def _run_script(
    code: str,
    dataset: Dataset,
    turn: dict[str, Any],
    turn_index: int,
    runtime: Runtime,
) -> ExecutionResult | None:
    stages: list[str] = []
    status = st.status("Starting the sandbox...", expanded=True)

    def on_stage(message: str) -> None:
        stages.append(message)
        status.write(message)
        status.update(label=message)

    try:
        result = asyncio.run(
            run_python(
                code,
                inputs=dataset.as_inputs(),
                limits=ExecutionLimits(timeout_seconds=60),
                on_stage=on_stage,
                runtime=runtime,
            )
        )
    except (ExecutionError, ValueError) as exc:
        turn["stages"] = stages
        turn["engine_error"] = f"Sandbox failed to start: {exc}"
        status.update(label="Sandbox failed to start", state="error", expanded=False)
        st.error(f"The analysis failed. Reason: {exc}")
        return None
    except Exception as exc:  # noqa: BLE001 - the UI must report, not crash
        turn["stages"] = stages
        turn["engine_error"] = f"{type(exc).__name__}: {exc}"
        status.update(label="Sandbox run failed", state="error", expanded=False)
        st.error(f"The analysis failed. Reason: {type(exc).__name__}: {exc}")
        return None

    turn["stages"] = stages
    turn["result"] = result
    if result.artifacts:
        try:
            turn["artifact_dir"] = _save_artifacts(result, turn_index)
        except OSError as exc:
            st.warning(f"Could not save artifacts locally: {exc}")

    _update_run_status(status, result)
    return result


def _finish_turn(
    result: ExecutionResult, turn: dict[str, Any], turn_index: int
) -> None:
    if result.ok:
        st.success(f"Analysis complete in {result.duration_seconds:.1f}s.")
    else:
        st.error(f"The analysis failed. Reason: {_failure_reason(result)}")

    _render_result(
        result,
        key_prefix=f"turn-{turn_index}",
        saved_dir=turn.get("artifact_dir"),
    )


def _run_turn(prompt: str, dataset: Dataset, runtime: Runtime) -> None:
    turn = _new_turn(prompt)
    turn_index = len(st.session_state.turns)

    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        code = _generate_script(prompt, dataset, turn, turn_index, runtime)
        if code is None:
            st.session_state.turns.append(turn)
            return

        result = _run_script(code, dataset, turn, turn_index, runtime)
        if result is None:
            st.session_state.turns.append(turn)
            return

        _finish_turn(result, turn, turn_index)

    st.session_state.turns.append(turn)


def main() -> None:
    runtime = _configure_page()
    _init_session_state()

    sidebar = _render_sidebar(runtime)
    _render_header()
    _render_history()

    prompt = st.chat_input("Ask for an analysis...")
    if not prompt:
        return

    if sidebar.dataset is None:
        st.error("Upload a valid CSV and fix any schema errors first.")
        return

    if not sidebar.runtime.ai.ok:
        st.error(f"AI Gateway is not configured.\n\n{AI_SETUP_HINT}")
        return

    _run_turn(prompt, sidebar.dataset, sidebar.runtime)


if __name__ == "__main__":
    main()
