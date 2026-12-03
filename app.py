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
    configure_logging,
    detect_ai,
    detect_auth,
    load_env,
    sandbox_snapshot_id,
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


def _sync_dataset(csv_file: Any, schema_file: Any) -> Dataset | None:
    """Ingest the uploads once per distinct pair and keep the result in session."""
    if csv_file is None:
        st.session_state.dataset = None
        st.session_state.dataset_error = None
        st.session_state.dataset_key = None
        return None

    data = csv_file.getvalue()
    schema_bytes = schema_file.getvalue() if schema_file is not None else b""
    key = hashlib.sha256(data + b"\0" + schema_bytes).hexdigest()
    if st.session_state.dataset_key == key:
        return st.session_state.dataset

    # New data means a new conversation: old results describe old columns.
    st.session_state.turns = []

    declared: dict[str, object] | None = None
    if schema_file is not None:
        try:
            parsed = json.loads(schema_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            st.session_state.dataset = None
            st.session_state.dataset_error = f"Schema JSON is not valid: {exc}"
            st.session_state.dataset_key = key
            return None
        if not isinstance(parsed, dict):
            st.session_state.dataset = None
            st.session_state.dataset_error = (
                "Schema JSON must be an object with a 'columns' list."
            )
            st.session_state.dataset_key = key
            return None
        declared = parsed

    try:
        with st.spinner("Profiling the CSV..."):
            dataset = ingest_csv(csv_file.name, data, schema=declared)
    except DatasetError as exc:
        st.session_state.dataset = None
        st.session_state.dataset_error = str(exc)
        st.session_state.dataset_key = key
        return None

    st.session_state.dataset = dataset
    st.session_state.dataset_error = None
    st.session_state.dataset_key = key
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


def _render_artifact(name: str, data: bytes, *, key_prefix: str) -> None:
    suffix = Path(name).suffix.lower()
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"

    if suffix in IMAGE_SUFFIXES:
        st.image(data, caption=name)
    elif suffix == ".json":
        try:
            st.json(json.loads(data.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            st.code(data.decode("utf-8", errors="replace"), language="json")
    elif suffix == ".md":
        text = data.decode("utf-8", errors="replace")
        if len(text) > PREVIEW_CHARS:
            st.caption(
                f"Previewing the first {PREVIEW_CHARS:,} of {len(text):,} characters. "
                "Download for the full file."
            )
            text = text[:PREVIEW_CHARS] + "\n..."
        st.markdown(text)
    elif suffix in TEXT_SUFFIXES:
        text = data.decode("utf-8", errors="replace")
        if len(text) > PREVIEW_CHARS:
            st.caption(
                f"Previewing the first {PREVIEW_CHARS:,} of {len(text):,} characters. "
                "Download for the full file."
            )
            text = text[:PREVIEW_CHARS] + "\n..."
        st.code(text, language="text")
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


def _render_result(
    result: ExecutionResult, *, key_prefix: str, saved_dir: str | None = None
) -> None:
    if not result.ok:
        st.caption(
            f"Exit code {result.exit_code} · {result.duration_seconds:.1f}s"
            + (" · timed out" if result.timed_out else "")
        )

    if result.stdout.strip():
        with st.expander("Sandbox output", expanded=result.ok):
            st.code(result.stdout.rstrip(), language="text")

    if result.stderr.strip():
        with st.expander("Sandbox stderr", expanded=not result.ok):
            st.code(result.stderr.rstrip(), language="text")

    if result.artifacts:
        st.markdown("**Artifacts**")
        if saved_dir:
            st.caption(f"Saved to `{saved_dir}`")
        for name, data in sorted(result.artifacts.items()):
            _render_artifact(name, data, key_prefix=key_prefix)
    else:
        st.caption("No files were written to /vercel/output.")


def _render_turn(index: int, turn: dict[str, Any]) -> None:
    with st.chat_message("user"):
        st.markdown(turn["question"])

    with st.chat_message("assistant"):
        if turn.get("code"):
            with st.expander("Generated Python", expanded=False):
                st.code(turn["code"], language="python")
                st.download_button(
                    "Download script",
                    data=turn["code"],
                    file_name=f"analysis_{index}.py",
                    mime="text/x-python",
                    key=f"download-code-{index}",
                )

        if turn.get("engine_error"):
            st.error(f"The analysis failed. Reason: {turn['engine_error']}")
            return

        result = turn.get("result")
        if result is None:
            st.info("No result was recorded for this request.")
            return

        if turn.get("stages"):
            with st.expander("Sandbox progress", expanded=False):
                for stage in turn["stages"]:
                    st.write(f"- {stage}")
                st.caption(f"Sandbox: `{result.sandbox_name}`")

        if result.ok:
            st.success(f"Analysis complete in {result.duration_seconds:.1f}s.")
        else:
            st.error(f"The analysis failed. Reason: {_failure_reason(result)}")

        _render_result(
            result,
            key_prefix=f"turn-{index}",
            saved_dir=turn.get("artifact_dir"),
        )


def main() -> None:
    st.set_page_config(page_title="Sandbox Analyst", page_icon="🧪", layout="wide")
    load_env()
    configure_logging()

    for name, default in (
        ("turns", []),
        ("dataset", None),
        ("dataset_error", None),
        ("dataset_key", None),
    ):
        if name not in st.session_state:
            st.session_state[name] = default

    with st.sidebar:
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

        st.divider()
        st.subheader("Runtime")
        auth = detect_auth()
        if auth.ok:
            st.success(f"Vercel auth ready · {auth.mode}")
        else:
            st.error("Vercel credentials missing. Run `npx vercel@latest env pull`.")

        ai = detect_ai()
        if ai.ok:
            st.success(f"AI Gateway ready · `{ai.model}`")
        else:
            st.error("AI Gateway key missing. Add `AI_GATEWAY_API_KEY` to `.env`.")

        if sandbox_snapshot_id():
            st.success("Analysis snapshot configured")
        else:
            st.warning(
                f"No `{SNAPSHOT_ENV}` set. pandas and matplotlib may be missing. "
                "Run `uv run sandbox-poc-snapshot`."
            )

        st.divider()
        if st.button("Clear chat"):
            st.session_state.turns = []

    st.title("Sandbox Analyst")
    st.caption(
        "Ask a question about your CSV. The model writes the code; a fresh "
        "Vercel Sandbox runs it with network access denied."
    )
    st.info(PRIVACY, icon="🔒")
    st.caption(ONE_WAY)

    for index, turn in enumerate(st.session_state.turns):
        _render_turn(index, turn)

    prompt = st.chat_input("Ask for an analysis...")
    if not prompt:
        return

    if dataset is None:
        st.error("Upload a valid CSV and fix any schema errors first.")
        return

    if not ai.ok:
        st.error(f"AI Gateway is not configured.\n\n{AI_SETUP_HINT}")
        return

    turn: dict[str, Any] = {
        "question": prompt,
        "code": "",
        "stages": [],
        "result": None,
        "engine_error": None,
        "artifact_dir": None,
    }
    turn_index = len(st.session_state.turns)

    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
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
                code = generate_code(prompt, dataset.schema(), on_delta=on_delta)
        except LLMError as exc:
            code_area.empty()
            st.error(f"The analysis failed. Reason: {exc}")
            turn["engine_error"] = f"Code generation failed: {exc}"
            st.session_state.turns.append(turn)
            return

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
                )
            )
        except (ExecutionError, ValueError) as exc:
            turn["stages"] = stages
            turn["engine_error"] = f"Sandbox failed to start: {exc}"
            status.update(
                label="Sandbox failed to start", state="error", expanded=False
            )
            st.error(f"The analysis failed. Reason: {exc}")
            st.session_state.turns.append(turn)
            return
        except Exception as exc:  # noqa: BLE001 - the UI must report, not crash
            turn["stages"] = stages
            turn["engine_error"] = f"{type(exc).__name__}: {exc}"
            status.update(label="Sandbox run failed", state="error", expanded=False)
            st.error(f"The analysis failed. Reason: {type(exc).__name__}: {exc}")
            st.session_state.turns.append(turn)
            return

        turn["stages"] = stages
        turn["result"] = result
        if result.artifacts:
            try:
                turn["artifact_dir"] = _save_artifacts(result, turn_index)
            except OSError as exc:
                st.warning(f"Could not save artifacts locally: {exc}")

        if result.ok:
            status.update(
                label=f"Finished in {result.duration_seconds:.1f}s",
                state="complete",
                expanded=False,
            )
            st.success(f"Analysis complete in {result.duration_seconds:.1f}s.")
        else:
            status.update(label="The analysis failed", state="error", expanded=False)
            st.error(f"The analysis failed. Reason: {_failure_reason(result)}")

        _render_result(
            result,
            key_prefix=f"turn-{turn_index}",
            saved_dir=turn.get("artifact_dir"),
        )
        st.session_state.turns.append(turn)


if __name__ == "__main__":
    main()
