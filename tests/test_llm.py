"""Unit tests for the AI Gateway client. No network, no model calls."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sandbox_poc import llm
from sandbox_poc.llm import (
    LLMError,
    _run_deterministic_checks,
    extract_code,
    generate_code,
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


@pytest.fixture(autouse=True)
def no_real_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "load_env", lambda: ())
    # Keep LangSmith inert even when the developer's shell enables it.
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.delenv("LANGCHAIN_TRACING_V2", raising=False)


@pytest.fixture(autouse=True)
def no_external_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not shell out to ruff from unit tests."""
    monkeypatch.setattr(llm, "_run_deterministic_checks", lambda code: (code, ""))


class FakeStream:
    def __init__(
        self,
        chunks: list[str | None],
        *,
        finish_reason: str | None = "stop",
        usage: object | None = None,
    ) -> None:
        self.chunks = chunks
        self.finish_reason = finish_reason
        self.usage = usage

    def __iter__(self):
        for chunk in self.chunks:
            if chunk is None:
                yield SimpleNamespace(choices=[], usage=None)
                continue
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=chunk),
                        finish_reason=None,
                    )
                ],
                usage=None,
            )

        if self.finish_reason is not None:
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=None),
                        finish_reason=self.finish_reason,
                    )
                ],
                usage=self.usage,
            )
        elif self.usage is not None:
            yield SimpleNamespace(choices=[], usage=self.usage)


class FakeCompletions:
    def __init__(
        self,
        responses: list[FakeStream],
        captured: list[dict[str, object]],
    ) -> None:
        self.responses = list(responses)
        self.captured = captured
        self.index = 0

    def create(self, **kwargs: object) -> FakeStream:
        self.captured.append(kwargs)
        response = self.responses[self.index]
        self.index += 1
        return response


class FakeClient:
    def __init__(
        self,
        responses: list[FakeStream],
        captured: list[dict[str, object]] | None = None,
    ) -> None:
        self.captured = captured if captured is not None else []
        self.chat = SimpleNamespace(
            completions=FakeCompletions(responses, self.captured)
        )


def code_response(
    code: str,
    *,
    finish_reason: str = "stop",
    usage: object | None = None,
) -> FakeStream:
    return FakeStream(
        ["```python\n", f"{code}\n", "```\n"],
        finish_reason=finish_reason,
        usage=usage,
    )


def token_usage(prompt: int = 100, completion: int = 20, reasoning: int = 0) -> object:
    return SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        completion_tokens_details=SimpleNamespace(reasoning_tokens=reasoning),
    )


def patch_client(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[FakeStream],
) -> FakeClient:
    client = FakeClient(responses)
    monkeypatch.setattr(llm, "_client", lambda: client)
    monkeypatch.setattr(llm, "detect_ai", lambda: SimpleNamespace(model="test-model"))
    return client


def test_extract_code_takes_the_first_fenced_block() -> None:
    text = "Here you go:\n\n```python\nprint('hi')\n```\n\nDone."
    assert extract_code(text) == "print('hi')\n"


def test_extract_code_accepts_an_unlabelled_fence() -> None:
    assert extract_code("```\nprint(1)\n```") == "print(1)\n"


def test_extract_code_accepts_a_python3_fence() -> None:
    assert extract_code("```python3\nprint(3)\n```") == "print(3)\n"


def test_extract_code_accepts_tilde_fences() -> None:
    assert extract_code("~~~python\nprint(4)\n~~~") == "print(4)\n"


def test_extract_code_accepts_a_longer_closing_fence() -> None:
    assert extract_code("```python\nprint(5)\n````") == "print(5)\n"


def test_extract_code_accepts_extra_info_after_the_language() -> None:
    text = '```python title="analysis"\nprint(6)\n```'
    assert extract_code(text) == "print(6)\n"


def test_extract_code_handles_crlf_and_indentation() -> None:
    text = "  ```python\r\n  import pandas as pd\r\n  print(7)\r\n  ```\r\n"
    assert extract_code(text) == "import pandas as pd\nprint(7)\n"


def test_extract_code_prefers_the_script_over_other_blocks() -> None:
    text = (
        "Example JSON:\n\n"
        '```json\n{"a": 1}\n```\n\n'
        "```python\nimport pandas as pd\nprint(8)\n```\n"
    )
    assert extract_code(text) == "import pandas as pd\nprint(8)\n"


def test_extract_code_drops_empty_blocks() -> None:
    assert extract_code("```\n```\n```python\nprint(9)\n```") == "print(9)\n"


def test_extract_code_handles_an_unclosed_fence() -> None:
    assert extract_code("```python\nprint(10)") == "print(10)\n"


def test_extract_code_ignores_a_language_on_the_closing_fence() -> None:
    text = "```python\nimport pandas as pd\nprint(12)\n```python"
    assert extract_code(text) == "import pandas as pd\nprint(12)\n"


def test_extract_code_strips_doubled_fences() -> None:
    text = "````python\n```python\nprint(11)\n```\n````"
    assert extract_code(text) == "print(11)\n"


def test_extract_code_rejects_prose() -> None:
    assert extract_code("I can't help with that.") == ""


def test_extract_code_rejects_a_fenced_refusal() -> None:
    assert extract_code("```\nI can't help with that.\n```") == ""


def test_extract_code_returns_unfenced_text() -> None:
    assert extract_code("print(2)") == "print(2)\n"


def test_extract_code_handles_empty_text() -> None:
    assert extract_code("   ") == ""


def test_prep_messages_send_only_the_schema_and_question() -> None:
    messages = llm._build_prep_messages(SCHEMA, "  revenue by region?  ")

    assert [message["role"] for message in messages] == ["system", "user"]
    assert "never the raw data" in messages[0]["content"]

    user = messages[1]["content"]
    assert '"name": "sales.csv"' in user
    assert "revenue by region?" in user
    assert "sample" not in user.lower()
    assert "top values" not in user.lower()


def test_analysis_and_fix_messages_include_previous_code() -> None:
    analysis = llm._build_analysis_messages(SCHEMA, "chart it", "print('prep')")
    assert "print('prep')" in analysis[1]["content"]

    fix = llm._build_fix_messages(SCHEMA, "chart it", "print('bad')", "F401")
    assert "print('bad')" in fix[1]["content"]
    assert "F401" in fix[1]["content"]


def test_generate_code_runs_prep_then_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = patch_client(
        monkeypatch,
        [
            code_response("import pandas as pd\ndf = pd.read_csv('sales.csv')"),
            code_response(
                "import pandas as pd\ndf = pd.read_csv('sales.csv')\nprint(len(df))"
            ),
        ],
    )

    code = generate_code("count rows", SCHEMA)

    assert code == (
        "import pandas as pd\ndf = pd.read_csv('sales.csv')\nprint(len(df))\n"
    )
    assert len(client.captured) == 2
    assert client.captured[0]["stream"] is True
    assert client.captured[0]["stream_options"] == {"include_usage": True}
    assert client.captured[0]["reasoning_effort"] == "none"
    assert client.captured[0]["extra_body"] == {
        "chat_template_kwargs": {"enable_thinking": False},
    }
    assert "Part 1" in client.captured[0]["messages"][1]["content"]
    assert "Part 1 code" in client.captured[1]["messages"][1]["content"]


def test_generate_code_emits_stage_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_client(
        monkeypatch,
        [code_response("print(1)"), code_response("print(1)")],
    )

    chunks: list[str] = []
    generate_code("say hi", SCHEMA, on_delta=chunks.append)

    text = "".join(chunks)
    assert "# === Step 1A: Data Prep ===" in text
    assert "# === Step 1B: Combined Script ===" in text


def test_generate_code_logs_prompt_and_raw_response(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    patch_client(
        monkeypatch,
        [
            code_response("print(1)", usage=token_usage()),
            code_response("print(1)", usage=token_usage()),
        ],
    )

    with caplog.at_level("INFO", logger="sandbox_poc.llm"):
        generate_code("say hi", SCHEMA)

    assert "AI request | Step 1A: Data Prep" in caplog.text
    assert "--- SYSTEM" in caplog.text
    assert "never the raw data" in caplog.text
    assert "--- RAW RESPONSE" in caplog.text
    assert (
        "AI token usage | Step 1A: Data Prep | input=100 | output=20 | total=120"
        in caplog.text
    )


def test_generate_code_repairs_once_when_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks = iter(
        [
            ("print('fixed A')\n", "[ruff] F401"),
            ("print('fixed B')\n", ""),
        ]
    )
    monkeypatch.setattr(llm, "_run_deterministic_checks", lambda code: next(checks))

    client = patch_client(
        monkeypatch,
        [
            code_response("print('prep')"),
            code_response("print('analysis')"),
            code_response("print('repair')"),
        ],
    )

    code = generate_code("say hi", SCHEMA)

    assert code == "print('fixed B')\n"
    assert len(client.captured) == 3
    fix_messages = client.captured[2]["messages"]
    assert "Diagnostics:" in fix_messages[1]["content"]
    assert "F401" in fix_messages[1]["content"]


def test_generate_code_reports_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_client(
        monkeypatch,
        [
            code_response(
                "print(1)",
                finish_reason="length",
                usage=token_usage(completion=16000),
            )
        ],
    )

    with pytest.raises(LLMError, match="truncated"):
        generate_code("say hi", SCHEMA)


def test_generate_code_requires_a_question() -> None:
    with pytest.raises(LLMError, match="Ask a question"):
        generate_code("   ", SCHEMA)


def test_generate_code_rejects_an_empty_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_client(monkeypatch, [FakeStream([], finish_reason="stop")])

    with pytest.raises(LLMError, match="did not return a usable Python script"):
        generate_code("say hi", SCHEMA)


def test_generate_code_rejects_a_prose_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_client(
        monkeypatch,
        [FakeStream(["Which column should I group by?"], finish_reason="stop")],
    )

    with pytest.raises(LLMError, match="Which column should I group by?"):
        generate_code("chart it", SCHEMA)


def test_generate_code_extracts_code_from_a_doubled_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_client(
        monkeypatch,
        [
            FakeStream(
                ["````python\n", "```python\n", "print('hi')\n", "```\n", "````"],
                finish_reason="stop",
            ),
            code_response("print('hi')"),
        ],
    )

    assert generate_code("say hi", SCHEMA) == "print('hi')\n"


def test_generate_code_wraps_gateway_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        def create(self, **kwargs: object) -> None:
            raise RuntimeError("gateway exploded")

    monkeypatch.setattr(llm, "_client", BrokenClient)
    monkeypatch.setattr(llm, "detect_ai", lambda: SimpleNamespace(model="test-model"))

    with pytest.raises(LLMError, match="gateway exploded"):
        generate_code("say hi", SCHEMA)


def test_deterministic_checks_use_ruff_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], cwd: str) -> tuple[int, str]:
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(llm.shutil, "which", lambda name: f"{name}-bin")
    monkeypatch.setattr(llm, "_run_cmd", fake_run)

    code, diagnostics = _run_deterministic_checks("print(1)\n")

    assert diagnostics == ""
    assert code == "print(1)\n"
    joined = [" ".join(call) for call in calls]
    assert all("pyright" not in text for text in joined)
    assert any("--select" in text and "E4,E7,E9,F" in text for text in joined)


def test_deterministic_checks_surface_real_ruff_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results = iter([(0, ""), (0, ""), (1, "F821 undefined name 'x'")])

    def fake_run(args: list[str], cwd: str) -> tuple[int, str]:
        return next(results)

    monkeypatch.setattr(llm.shutil, "which", lambda name: f"{name}-bin")
    monkeypatch.setattr(llm, "_run_cmd", fake_run)

    _, diagnostics = _run_deterministic_checks("print(x)\n")

    assert "F821" in diagnostics


def test_client_disables_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "tracing_enabled", lambda: False)
    captured: dict[str, object] = {}

    class FakeOpenAI:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(llm, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(
        llm,
        "detect_ai",
        lambda: SimpleNamespace(
            api_key="key",
            base_url="https://example.test/v1",
            model="test-model",
        ),
    )

    llm._client()

    assert captured["max_retries"] == 0
    assert captured["timeout"] == 120.0
    assert captured["base_url"] == "https://example.test/v1"


def test_client_requires_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        llm,
        "detect_ai",
        lambda: SimpleNamespace(
            api_key=None, base_url="https://example.test/v1", model="m"
        ),
    )
    monkeypatch.delenv("VERCEL_OIDC_TOKEN", raising=False)

    with pytest.raises(LLMError, match="No AI Gateway credentials"):
        llm._client()


def _stub_openai(monkeypatch: pytest.MonkeyPatch) -> object:
    raw = object()
    monkeypatch.setattr(llm, "OpenAI", lambda **kwargs: raw)
    monkeypatch.setattr(
        llm,
        "detect_ai",
        lambda: SimpleNamespace(
            api_key="key",
            base_url="https://example.test/v1",
            model="test-model",
        ),
    )
    return raw


def test_client_skips_langsmith_when_tracing_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _stub_openai(monkeypatch)
    monkeypatch.setattr(llm, "tracing_enabled", lambda: False)
    monkeypatch.setattr(
        llm, "wrap_openai", lambda client: pytest.fail("should not wrap")
    )

    assert llm._client() is raw


def test_client_wraps_with_langsmith_when_tracing_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _stub_openai(monkeypatch)
    wrapped = object()
    monkeypatch.setattr(llm, "tracing_enabled", lambda: True)
    monkeypatch.setattr(llm, "wrap_openai", lambda client: wrapped)

    assert llm._client() is wrapped
    assert raw is not wrapped


def test_client_falls_back_when_langsmith_wrapping_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _stub_openai(monkeypatch)
    monkeypatch.setattr(llm, "tracing_enabled", lambda: True)

    def boom(client: object) -> object:
        raise RuntimeError("tracer unavailable")

    monkeypatch.setattr(llm, "wrap_openai", boom)

    assert llm._client() is raw
