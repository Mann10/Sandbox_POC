"""Unit tests for the AI Gateway client. No network, no model calls."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sandbox_poc import llm
from sandbox_poc.llm import LLMError, build_messages, extract_code, generate_code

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


class FakeStream:
    def __init__(self, chunks: list[str]) -> None:
        self.chunks = chunks

    def __iter__(self):
        for chunk in self.chunks:
            if chunk is None:
                yield SimpleNamespace(choices=[])
            else:
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=chunk))]
                )


class FakeCompletions:
    def __init__(self, chunks: list[str], captured: dict[str, object]) -> None:
        self.chunks = chunks
        self.captured = captured

    def create(self, **kwargs: object) -> FakeStream:
        self.captured.update(kwargs)
        return FakeStream(self.chunks)


class FakeClient:
    def __init__(self, chunks: list[str], captured: dict[str, object]) -> None:
        self.chat = SimpleNamespace(completions=FakeCompletions(chunks, captured))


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


def test_build_messages_sends_only_the_schema_and_question() -> None:
    messages = build_messages(SCHEMA, "  revenue by region?  ")

    assert [message["role"] for message in messages] == ["system", "user"]
    assert "never the raw data" in messages[0]["content"]

    user = messages[1]["content"]
    assert '"name": "sales.csv"' in user
    assert "revenue by region?" in user
    assert "sample" not in user.lower()
    assert "top values" not in user.lower()


def test_generate_code_streams_and_returns_the_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    chunks = ["```python\n", "print('hi')\n", None, "```\n"]
    monkeypatch.setattr(llm, "_client", lambda: FakeClient(chunks, captured))
    monkeypatch.setattr(
        llm, "detect_ai", lambda: SimpleNamespace(model="test-model")
    )

    deltas: list[str] = []
    code = generate_code("say hi", SCHEMA, on_delta=deltas.append)

    assert code == "print('hi')\n"
    assert "".join(deltas) == "```python\nprint('hi')\n```\n"
    assert captured["model"] == "test-model"
    assert captured["stream"] is True
    assert captured["temperature"] == 0.2


def test_generate_code_requires_a_question() -> None:
    with pytest.raises(LLMError, match="Ask a question"):
        generate_code("   ", SCHEMA)


def test_generate_code_rejects_an_empty_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(llm, "_client", lambda: FakeClient([], {}))
    monkeypatch.setattr(
        llm, "detect_ai", lambda: SimpleNamespace(model="test-model")
    )

    with pytest.raises(LLMError, match="did not return a usable Python script"):
        generate_code("say hi", SCHEMA)


def test_generate_code_extracts_code_from_a_doubled_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunks = ["````python\n", "```python\n", "print('hi')\n", "```\n", "````"]
    monkeypatch.setattr(llm, "_client", lambda: FakeClient(chunks, {}))
    monkeypatch.setattr(
        llm, "detect_ai", lambda: SimpleNamespace(model="test-model")
    )

    assert generate_code("say hi", SCHEMA) == "print('hi')\n"


def test_generate_code_rejects_a_prose_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunks = ["Which column should I group by?"]
    monkeypatch.setattr(llm, "_client", lambda: FakeClient(chunks, {}))
    monkeypatch.setattr(
        llm, "detect_ai", lambda: SimpleNamespace(model="test-model")
    )

    with pytest.raises(LLMError, match="Which column should I group by?"):
        generate_code("chart it", SCHEMA)


def test_generate_code_rejects_an_empty_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunks = ["```python\n", "```"]
    monkeypatch.setattr(llm, "_client", lambda: FakeClient(chunks, {}))
    monkeypatch.setattr(
        llm, "detect_ai", lambda: SimpleNamespace(model="test-model")
    )

    with pytest.raises(LLMError, match="did not return a usable Python script"):
        generate_code("say hi", SCHEMA)


def test_generate_code_wraps_gateway_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        def create(self, **kwargs: object) -> None:
            raise RuntimeError("gateway exploded")

    monkeypatch.setattr(llm, "_client", BrokenClient)
    monkeypatch.setattr(
        llm, "detect_ai", lambda: SimpleNamespace(model="test-model")
    )

    with pytest.raises(LLMError, match="gateway exploded"):
        generate_code("say hi", SCHEMA)


def test_client_disables_retries(monkeypatch: pytest.MonkeyPatch) -> None:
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
        lambda: SimpleNamespace(api_key=None, base_url="https://example.test/v1", model="m"),
    )
    monkeypatch.delenv("VERCEL_OIDC_TOKEN", raising=False)

    with pytest.raises(LLMError, match="No AI Gateway credentials"):
        llm._client()
