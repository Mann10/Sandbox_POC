"""Generate one Python analysis script through the Vercel AI Gateway."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from typing import Any

from openai import OpenAI

from .context import system_prompt
from .settings import AI_SETUP_HINT, detect_ai, load_env

_CODE_FENCE = re.compile(
    r"```(?:python3|python|py)?\s*\n(.*?)```", re.IGNORECASE | re.DOTALL
)


class LLMError(RuntimeError):
    """The model call failed or returned something unusable."""


def extract_code(text: str) -> str:
    """Return the first fenced code block, or the whole response if unfenced."""
    text = text.strip()
    if not text:
        return ""
    match = _CODE_FENCE.search(text)
    code = match.group(1).strip() if match else text
    return code + "\n"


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
    if _CODE_FENCE.search(raw) is None:
        preview = raw.strip()
        if len(preview) > 1_200:
            preview = preview[:1_200] + "\n..."
        raise LLMError(
            "The model did not return a fenced Python block. "
            f"Response:\n\n{preview or '(empty response)'}"
        )

    code = extract_code(raw)
    if not code.strip():
        raise LLMError("The model returned an empty code block.")
    return code
