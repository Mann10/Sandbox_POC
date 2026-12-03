"""Unit tests for the per-stage prompt templates. No network, no model calls."""

from __future__ import annotations

import pytest

from sandbox_poc.prompts import (
    PROMPTS_DIR,
    analysis_messages,
    load_template,
    prep_messages,
    render,
    repair_messages,
)

SCHEMA = {
    "name": "sales.csv",
    "rows": 6,
    "columns": [
        {"name": "region", "type": "string", "nullable": False, "distinct": 3},
    ],
    "delimiter": ",",
    "encoding": "utf-8",
}


@pytest.mark.parametrize(
    ("name", "placeholder"),
    [
        ("prep", "{{schema}}"),
        ("analysis", "{{prep_code}}"),
        ("repair", "{{diagnostics}}"),
    ],
)
def test_templates_load_and_keep_their_placeholders(
    name: str, placeholder: str
) -> None:
    text = load_template(name)
    assert text
    assert placeholder in text


def test_prompts_directory_exists() -> None:
    assert PROMPTS_DIR.is_dir()
    assert {path.stem for path in PROMPTS_DIR.glob("*.md")} == {
        "prep",
        "analysis",
        "repair",
    }


def test_render_preserves_braces_and_does_not_reexpand_values() -> None:
    template = "schema={{schema}} code={{code}}"
    rendered = render(template, schema='{"a": 1}', code='x = f"{{schema}}"')

    assert rendered == 'schema={"a": 1} code=x = f"{{schema}}"'


def test_render_leaves_unknown_placeholders_untouched() -> None:
    assert render("hi {{missing}}", schema="x") == "hi {{missing}}"


def test_prep_messages_send_only_the_schema_and_question() -> None:
    messages = prep_messages(SCHEMA, "  revenue by region?  ")

    assert [message["role"] for message in messages] == ["system", "user"]
    assert "never the raw data" in messages[0]["content"]
    # Conciseness lives in the skill, so it is part of every system prompt.
    assert "25-40 lines" in messages[0]["content"]

    user = messages[1]["content"]
    assert '"name": "sales.csv"' in user
    assert "revenue by region?" in user
    assert "sample" not in user.lower()
    assert "top values" not in user.lower()
    # The sandbox only has the CSV; the model must not read a schema file.
    assert "no schema.json" in user.lower()


def test_analysis_messages_include_the_prep_code() -> None:
    messages = analysis_messages(SCHEMA, "chart it", "print('prep')")

    user = messages[1]["content"]
    assert "print('prep')" in user
    assert "```python" in user


def test_repair_messages_include_diagnostics_and_current_code() -> None:
    messages = repair_messages(SCHEMA, "chart it", "print('bad')", "F401")

    user = messages[1]["content"]
    assert "print('bad')" in user
    assert "F401" in user
