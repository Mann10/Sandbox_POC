"""Generate one Python analysis script through the Vercel AI Gateway."""

from __future__ import annotations

import ast
import json
import os
import re
import textwrap
from collections.abc import Callable
from typing import Any

from openai import OpenAI

from .context import system_prompt
from .settings import AI_SETUP_HINT, detect_ai, load_env

# Models wrap code differently: backticks or tildes, three or more characters,
# a language tag, extra info, indentation, CRLF, or even a missing closing
# fence. Parse fences line by line so only the code inside is ever returned.
_OPEN_FENCE = re.compile(r"^[ \t]{0,3}(?P<fence>`{3,}|~{3,})(?P<info>[^\r\n]*)$")
_CLOSE_FENCE = re.compile(r"^[ \t]{0,3}(?P<fence>`{3,}|~{3,})[ \t]*$")
_STRAY_FENCE = re.compile(
    r"^[ \t]{0,3}(?:`{3,}|~{3,})[ \t]*(?:python3?|py)?[ \t]*$",
    re.IGNORECASE,
)
_SCRIPT_SIGNAL = re.compile(
    r"(?m)^\s*(?:import|from|def|class|if|for|while|with|try)\b|\bprint\s*\("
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


def _fenced_blocks(text: str) -> list[str]:
    """Return the body of every fenced block, in order."""
    lines = text.splitlines()
    blocks: list[str] = []
    index = 0
    while index < len(lines):
        opening = _OPEN_FENCE.match(lines[index])
        if opening is None:
            index += 1
            continue

        fence = opening.group("fence")
        marker, width = fence[0], len(fence)
        body: list[str] = []
        index += 1
        while index < len(lines):
            closing = _CLOSE_FENCE.match(lines[index])
            if (
                closing is not None
                and closing.group("fence")[0] == marker
                and len(closing.group("fence")) >= width
            ):
                index += 1
                break
            body.append(lines[index])
            index += 1
        blocks.append(_clean_block("\n".join(body)))
    return blocks


def _parses_as_python(code: str) -> bool:
    try:
        ast.parse(code)
    except SyntaxError:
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
    """Return only the Python code from a model response.

    Fenced blocks win over prose, and the most script-like block wins when
    there are several. A response that is itself a script is also accepted.
    Anything else returns an empty string, so prose is never executed.
    """
    text = text.strip()
    if not text:
        return ""

    blocks = [block for block in _fenced_blocks(text) if block.strip()]
    if blocks:
        code = max(blocks, key=_rank)
        if _SCRIPT_SIGNAL.search(code) or _parses_as_python(code):
            return code.rstrip() + "\n"
        return ""

    if _SCRIPT_SIGNAL.search(text) and _parses_as_python(text):
        return text.rstrip() + "\n"
    return ""


def build_messages(schema: dict[str, Any], question: str) -> list[dict[str, str]]:
    """The only payload the model gets: the data-free schema and the question."""
    return [
        {"role": "system", "content": system_prompt()},
        {
            "role": "user",
            "content": (
                "Dataset schema (JSON):\n"
                f"{json.dumps(schema, indent=2)}\n\n"
                "Request:\n"
                f"{question.strip()}"
            ),
        },
    ]


def _client() -> OpenAI:
    settings = detect_ai()
    token = settings.api_key or os.environ.get("VERCEL_OIDC_TOKEN", "").strip()
    if not token:
        raise LLMError(f"No AI Gateway credentials.\n\n{AI_SETUP_HINT}")
    return OpenAI(
        api_key=token,
        base_url=settings.base_url,
        timeout=120.0,
        max_retries=0,
    )


def generate_code(
    question: str,
    schema: dict[str, Any],
    *,
    on_delta: Callable[[str], None] | None = None,
) -> str:
    """Ask for one script. No retries, no self-correction loop."""
    if not question.strip():
        raise LLMError("Ask a question first.")

    load_env()
    settings = detect_ai()
    try:
        stream = _client().chat.completions.create(
            model=settings.model,
            messages=build_messages(schema, question),
            stream=True,
            temperature=0.2,
            max_tokens=8000,
        )
        parts: list[str] = []
        for chunk in stream:
            if not chunk.choices:
                continue
            text = chunk.choices[0].delta.content or ""
            if isinstance(text, str) and text:
                parts.append(text)
                if on_delta is not None:
                    on_delta(text)
    except LLMError:
        raise
    except Exception as exc:  # surface one clear message
        raise LLMError(f"AI Gateway request failed: {exc}") from exc

    raw = "".join(parts)
    code = extract_code(raw)
    if not code.strip():
        preview = raw.strip()
        if len(preview) > 1_200:
            preview = preview[:1_200] + "\n..."
        raise LLMError(
            "The model did not return a usable Python script. "
            f"Response:\n\n{preview or '(empty response)'}"
        )
    return code
