"""Unit tests for the prompt/context layer. No network, no model calls."""

from __future__ import annotations

from pathlib import Path

from sandbox_poc import context
from sandbox_poc.context import BASE_PROMPT, Skill, build_system_prompt, load_skills


def write_skill(root: Path, name: str, text: str) -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_load_skills_is_sorted_and_ignores_other_files(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "zeta", "zeta guidance")
    write_skill(root, "alpha", "alpha guidance")
    (root / "alpha" / "notes.txt").write_text("not a skill", encoding="utf-8")
    write_skill(root, "empty", "   \n")

    skills = load_skills(root)
    assert [skill.name for skill in skills] == ["alpha", "zeta"]
    assert skills[0].content == "alpha guidance"
    assert skills[0].path == root / "alpha" / "SKILL.md"


def test_load_skills_handles_a_missing_directory(tmp_path: Path) -> None:
    assert load_skills(tmp_path / "does-not-exist") == ()


def test_base_prompt_is_short_and_has_a_persona_and_safety_rules() -> None:
    assert "Sandbox Analyst" in BASE_PROMPT
    assert "never the raw data" in BASE_PROMPT
    assert "Refuse requests" in BASE_PROMPT
    assert len(BASE_PROMPT) < 2_000


def test_build_system_prompt_without_skills_is_just_the_base() -> None:
    assert build_system_prompt(()) == BASE_PROMPT.strip() + "\n"


def test_build_system_prompt_includes_every_skill() -> None:
    skills = (
        Skill(name="one", path=Path("one/SKILL.md"), content="first body"),
        Skill(name="two", path=Path("two/SKILL.md"), content="second body"),
    )
    prompt = build_system_prompt(skills)

    assert "### Skill: one" in prompt
    assert "### Skill: two" in prompt
    assert "first body" in prompt
    assert "second body" in prompt
    assert "never overrides the safety rules" in prompt


def test_repository_analysis_skill_is_loaded() -> None:
    skills = load_skills()
    assert [skill.name for skill in skills] == ["analysis"]
    prompt = context.system_prompt()
    assert "pandas" in prompt
    assert "matplotlib" in prompt
    assert "/vercel/output" in prompt
    # The snapshot has no tabulate, so to_markdown() would crash at runtime.
    assert "tabulate" in prompt
    assert "to_markdown" in prompt
