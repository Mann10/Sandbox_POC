"""Load and render the per-stage user prompt templates.

Templates live in ``prompts/*.md`` at the project root and are read on every
call (no cache), so edits take effect on the next run just like the skills
loader. Placeholders look like ``{{schema}}`` and are replaced in a single
pass, so braces inside injected JSON or Python code are never re-scanned.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .context import system_prompt
from .settings import PROJECT_ROOT

PROMPTS_DIR = PROJECT_ROOT / "prompts"
_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


def load_template(name: str) -> str:
    """Read one ``prompts/<name>.md`` template and strip outer whitespace."""
    path = PROMPTS_DIR / f"{name}.md"
    return path.read_text(encoding="utf-8").strip()


def render(template: str, **values: str) -> str:
    """Replace ``{{name}}`` placeholders in a single pass.

    Injected code can contain ``{{...}}`` (for example an escaped f-string),
    so values must never be scanned a second time.
    """

    def replace(match: re.Match[str]) -> str:
        return values.get(match.group(1), match.group(0))

    return _PLACEHOLDER.sub(replace, template)


def _messages(name: str, **values: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": render(load_template(name), **values)},
    ]


def _schema_text(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2)


def prep_messages(schema: dict[str, Any], question: str) -> list[dict[str, str]]:
    """Stage A payload: compact DataFrame normalization and prep."""
    return _messages("prep", schema=_schema_text(schema), question=question.strip())


def analysis_messages(
    schema: dict[str, Any],
    question: str,
    prep_code: str,
) -> list[dict[str, str]]:
    """Stage B payload: compact combined script."""
    return _messages(
        "analysis",
        schema=_schema_text(schema),
        question=question.strip(),
        prep_code=prep_code.strip(),
    )


def repair_messages(
    schema: dict[str, Any],
    question: str,
    current_code: str,
    diagnostics: str,
) -> list[dict[str, str]]:
    """Targeted repair payload keeping the script short."""
    return _messages(
        "repair",
        schema=_schema_text(schema),
        question=question.strip(),
        current_code=current_code.strip(),
        diagnostics=diagnostics.strip(),
    )
