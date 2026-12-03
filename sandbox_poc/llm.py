"""Generate one compact Python analysis script through the Vercel AI Gateway."""

from __future__ import annotations

import ast
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
from collections.abc import Callable
from typing import Any

from openai import OpenAI

from .context import system_prompt
from .settings import AI_SETUP_HINT, detect_ai, load_env, tracing_enabled

try:  # LangSmith is optional at runtime; tracing stays off without a key.
    from langsmith import traceable
    from langsmith.wrappers import wrap_openai
except ImportError:  # pragma: no cover - the dependency is declared
    traceable = None  # type: ignore[assignment]
    wrap_openai = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _traced(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Return ``@traceable`` when LangSmith is installed, else a no-op.

    Tracing also stays inert unless ``LANGSMITH_TRACING`` is enabled, so a
    missing key never changes behaviour.
    """
    if traceable is None:

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            return func

        return decorator
    return traceable(name=name)


_OPEN_FENCE = re.compile(r"^[ \t]{0,3}(?P<fence>`{3,}|~{3,})(?P<info>[^\r\n]*)$")
_CLOSE_FENCE = re.compile(r"^[ \t]{0,3}(?P<fence>`{3,}|~{3,})[ \t]*$")
_STRAY_FENCE = re.compile(
    r"^[ \t]{0,3}(?:`{3,}|~{3,})[ \t]*(?:python3?|py)?[ \t]*$",
    re.IGNORECASE,
)
_SCRIPT_SIGNAL = re.compile(
    r"(?m)^\s*(?:import|from|def|class|if|for|while|with|try)\b|\bprint\s*\("
)

_CONCISENESS_RULES = (
    "Keep the script strictly concise (~25-40 lines total). "
    "Do NOT write verbose comments, custom styling/formatting loops, or multi-page reports. "
    "Use short helper functions or vectorized pandas operations, save charts/files directly, "
    "and emit only compact summary metrics to stdout."
)


class LLMError(RuntimeError):
    """The model call failed or returned something unusable."""


def _clean_block(block: str) -> str:
    """Drop doubled-up fence lines, then remove uniform indentation."""
    lines = block.splitlines()
    while lines and _STRAY_FENCE.match(lines[0]):
        lines.pop(0)
    while lines and _STRAY_FENCE.match(lines[-1]):
        lines.pop()
    return textwrap.dedent("\n".join(lines)).strip("\n")


def _fenced_blocks(text: str) -> list[tuple[str, bool]]:
    """Return each fenced block body and whether it was closed."""
    lines = text.splitlines()
    blocks: list[tuple[str, bool]] = []
    index = 0
    while index < len(lines):
        opening = _OPEN_FENCE.match(lines[index])
        if opening is None:
            index += 1
            continue

        fence = opening.group("fence")
        marker, width = fence[0], len(fence)
        body: list[str] = []
        closed = False
        index += 1
        while index < len(lines):
            closing = _CLOSE_FENCE.match(lines[index])
            if (
                closing is not None
                and closing.group("fence")[0] == marker
                and len(closing.group("fence")) >= width
            ):
                closed = True
                index += 1
                break
            body.append(lines[index])
            index += 1
        blocks.append((_clean_block("\n".join(body)), closed))
    return blocks


def _parses_as_python(code: str) -> bool:
    try:
        ast.parse(code)
    except (SyntaxError, ValueError):
        return False
    return True


def _rank(block: str) -> tuple[int, int, int]:
    """Prefer script-like, then parseable, then larger blocks."""
    return (
        int(bool(_SCRIPT_SIGNAL.search(block))),
        int(_parses_as_python(block)),
        len(block),
    )


def extract_code(text: str) -> str:
    """Return only Python code from a model response."""
    text = text.strip()
    if not text:
        return ""

    blocks = [(code, closed) for code, closed in _fenced_blocks(text) if code.strip()]

    if blocks:
        valid_blocks = [
            code
            for code, closed in blocks
            if closed and (_SCRIPT_SIGNAL.search(code) or _parses_as_python(code))
        ]
        if valid_blocks:
            return max(valid_blocks, key=_rank).rstrip() + "\n"

        # Fallback if the model hit a limit right before closing the fence,
        # provided the captured body already parses as valid Python.
        unclosed_valid = [
            code for code, closed in blocks if not closed and _parses_as_python(code)
        ]
        if unclosed_valid:
            return max(unclosed_valid, key=_rank).rstrip() + "\n"

        return ""

    if _SCRIPT_SIGNAL.search(text) and _parses_as_python(text):
        return text.rstrip() + "\n"

    return ""


def _build_prep_messages(schema: dict[str, Any], question: str) -> list[dict[str, str]]:
    """Stage A payload: compact DataFrame normalization & prep (~10-15 lines)."""
    return [
        {"role": "system", "content": f"{system_prompt()}\n\n{_CONCISENESS_RULES}"},
        {
            "role": "user",
            "content": (
                "Dataset schema (JSON):\n"
                f"{json.dumps(schema, indent=2)}\n\n"
                "Analysis request:\n"
                f"{question.strip()}\n\n"
                "Generate ONLY Part 1 (compact imports, key normalization, and DataFrame prep "
                "in ~10-15 lines). No charts, Excel formatting, or long prose."
            ),
        },
    ]


def _build_analysis_messages(
    schema: dict[str, Any],
    question: str,
    prep_code: str,
) -> list[dict[str, str]]:
    """Stage B payload: compact combined script (~25-40 lines total)."""
    return [
        {"role": "system", "content": f"{system_prompt()}\n\n{_CONCISENESS_RULES}"},
        {
            "role": "user",
            "content": (
                "Dataset schema (JSON):\n"
                f"{json.dumps(schema, indent=2)}\n\n"
                "Analysis request:\n"
                f"{question.strip()}\n\n"
                "Keep Part 1 compact and intact, and add ONLY the minimal analysis, chart/output "
                "calls, and compact summary print/JSON output so the ENTIRE script stays around "
                "25-40 lines.\n\n"
                "Part 1 code:\n"
                "```python\n"
                f"{prep_code.strip()}\n"
                "```"
            ),
        },
    ]


def _build_fix_messages(
    schema: dict[str, Any],
    question: str,
    current_code: str,
    diagnostics: str,
) -> list[dict[str, str]]:
    """Targeted repair payload keeping the script short."""
    return [
        {"role": "system", "content": f"{system_prompt()}\n\n{_CONCISENESS_RULES}"},
        {
            "role": "user",
            "content": (
                "Dataset schema (JSON):\n"
                f"{json.dumps(schema, indent=2)}\n\n"
                "Original request:\n"
                f"{question.strip()}\n\n"
                "Fix ONLY the errors in Diagnostics while keeping the script compact (~25-40 lines). "
                "Return the complete script.\n\n"
                "Diagnostics:\n"
                f"{diagnostics.strip()}\n\n"
                "Current Python script:\n"
                "```python\n"
                f"{current_code.strip()}\n"
                "```"
            ),
        },
    ]


def _client() -> OpenAI:
    settings = detect_ai()
    token = settings.api_key or os.environ.get("VERCEL_OIDC_TOKEN", "").strip()
    if not token:
        raise LLMError(f"No AI Gateway credentials.\n\n{AI_SETUP_HINT}")
    client = OpenAI(
        api_key=token,
        base_url=settings.base_url,
        timeout=120.0,
        max_retries=0,
    )
    if wrap_openai is None or not tracing_enabled():
        return client
    try:
        # Logs each completion (prompt, streamed output, usage) under the
        # current traceable run so every stage nests under generate_code.
        return wrap_openai(client)
    except Exception as exc:  # noqa: BLE001 - tracing must never break generation
        logger.warning("LangSmith could not wrap the client; tracing disabled: %s", exc)
        return client


def _run_cmd(args: list[str], cwd: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 1, f"Command timed out: {' '.join(args)}"
    combined = "\n".join(
        part.strip() for part in (proc.stdout, proc.stderr) if part and part.strip()
    )
    return proc.returncode, combined


def _run_deterministic_checks(code: str) -> tuple[str, str]:
    """Apply safe ruff fixes and return only runtime-relevant issues.

    pyright is deliberately not run: it inspects the host environment, where
    pandas/matplotlib are absent, so it reports import and pandas-typing false
    positives for scripts that work fine in the sandbox. Only ruff's E/F rules
    (syntax, undefined names, unused imports) can indicate a real failure.
    """
    issues: list[str] = []
    rule_set = "E4,E7,E9,F"

    with tempfile.TemporaryDirectory() as tmp_dir:
        target = os.path.join(tmp_dir, "script.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(code)

        ruff_bin = shutil.which("ruff")
        if ruff_bin:
            _run_cmd(
                [ruff_bin, "check", "--fix", "--select", rule_set, target], tmp_dir
            )
            _run_cmd([ruff_bin, "format", target], tmp_dir)
            rc_check, out_check = _run_cmd(
                [ruff_bin, "check", "--select", rule_set, target], tmp_dir
            )
            if rc_check != 0 and out_check:
                issues.append(f"[ruff]\n{out_check}")
        else:
            logger.warning("ruff not found on PATH; skipping checks.")

        with open(target, encoding="utf-8") as fh:
            updated_code = fh.read()

    return updated_code, "\n\n".join(issues).strip()


def _emit_stage(on_delta: Callable[[str], None] | None, stage: str) -> None:
    if on_delta is not None:
        on_delta(f"\n# === {stage} ===\n")


def _call_model_once(
    client: OpenAI,
    model: str,
    messages: list[dict[str, str]],
    *,
    stage: str,
    max_tokens: int,
    on_delta: Callable[[str], None] | None = None,
) -> str:
    """Execute a single streaming completion and extract valid Python code."""
    input_chars = sum(len(message["content"]) for message in messages)
    logger.info(
        "AI request | %s | model=%s | messages=%d | input_chars=%d | "
        "max_tokens=%d | reasoning=off",
        stage,
        model,
        len(messages),
        input_chars,
        max_tokens,
    )
    for message in messages:
        content = message["content"]
        logger.info(
            "--- %s (%d chars) ---\n%s",
            message["role"].upper(),
            len(content),
            content,
        )

    try:
        stream = client.chat.completions.create(
            model=model,
            messages=messages,
            stream=True,
            stream_options={"include_usage": True},
            temperature=0.2,
            max_tokens=max_tokens,
            reasoning_effort="none",
            extra_body={
                "chat_template_kwargs": {"enable_thinking": False},
            },
        )

        parts: list[str] = []
        finish_reason = None
        usage = None

        for chunk in stream:
            if chunk.usage:
                usage = chunk.usage

            if not chunk.choices:
                continue

            choice = chunk.choices[0]

            if choice.finish_reason:
                finish_reason = choice.finish_reason

            text = choice.delta.content or ""
            if isinstance(text, str) and text:
                parts.append(text)
                if on_delta is not None:
                    on_delta(text)

    except LLMError:
        raise
    except Exception as exc:
        raise LLMError(f"AI Gateway request failed: {exc}") from exc

    raw = "".join(parts)
    logger.info(
        "AI response | %s | finish_reason=%s | output_chars=%d",
        stage,
        finish_reason,
        len(raw),
    )
    logger.info(
        "--- RAW RESPONSE (%d chars) ---\n%s\n--- END RAW RESPONSE ---",
        len(raw),
        raw,
    )

    if usage:
        details = getattr(usage, "completion_tokens_details", None)
        reasoning = getattr(details, "reasoning_tokens", None) if details else None
        logger.info(
            "AI token usage | %s | input=%s | output=%s | total=%s | reasoning=%s",
            stage,
            usage.prompt_tokens,
            usage.completion_tokens,
            usage.total_tokens,
            reasoning,
        )
    else:
        logger.warning("AI Gateway did not return token usage for %s.", stage)

    if finish_reason == "length":
        logger.error(
            "Truncated at length | %s | model=%s | completion_tokens=%s | total_tokens=%s",
            stage,
            model,
            getattr(usage, "completion_tokens", None),
            getattr(usage, "total_tokens", None),
        )
        raise LLMError(
            f"Generation was truncated during {stage}: the model hit the output "
            f"token limit (max_tokens={max_tokens}). Raise AI_MAX_OUTPUT_TOKENS in .env."
        )

    if finish_reason != "stop":
        raise LLMError(
            f"Generation stopped early during {stage} "
            f"(finish_reason={finish_reason!r}). The response was not complete."
        )

    code = extract_code(raw)

    if not code.strip():
        preview = raw.strip()
        if len(preview) > 1200:
            preview = preview[:1200] + "\n..."
        raise LLMError(
            "The model did not return a usable Python script. "
            f"Response:\n\n{preview or '(empty response)'}"
        )

    logger.info("AI extracted code | %s | code_chars=%d", stage, len(code))
    return code


@_traced("generate_analysis_code")
def generate_code(
    question: str,
    schema: dict[str, Any],
    *,
    on_delta: Callable[[str], None] | None = None,
) -> str:
    """Generate a compact Python script in two stages, check it, and run at most one repair."""
    if not question.strip():
        raise LLMError("Ask a question first.")

    load_env()
    settings = detect_ai()
    client = _client()
    max_tokens = int(os.environ.get("AI_MAX_OUTPUT_TOKENS", "32000"))

    _emit_stage(on_delta, "Step 1A: Data Prep")
    prep_code = _call_model_once(
        client,
        settings.model,
        _build_prep_messages(schema, question),
        stage="Step 1A: Data Prep",
        max_tokens=max_tokens,
        on_delta=on_delta,
    )

    _emit_stage(on_delta, "Step 1B: Combined Script")
    code = _call_model_once(
        client,
        settings.model,
        _build_analysis_messages(schema, question, prep_code),
        stage="Step 1B: Combined Script",
        max_tokens=max_tokens,
        on_delta=on_delta,
    )

    code, diagnostics = _run_deterministic_checks(code)

    if diagnostics:
        logger.info("Deterministic checks reported:\n%s", diagnostics)
        logger.info("Running single repair pass for remaining diagnostics.")
        _emit_stage(on_delta, "Step 2: Repair Pass")
        repaired = _call_model_once(
            client,
            settings.model,
            _build_fix_messages(schema, question, code, diagnostics),
            stage="Step 2: Repair Pass",
            max_tokens=max_tokens,
            on_delta=on_delta,
        )
        code, remaining_diagnostics = _run_deterministic_checks(repaired)
        if remaining_diagnostics:
            logger.warning(
                "Diagnostics still remaining after single repair pass:\n%s",
                remaining_diagnostics,
            )

    return code
