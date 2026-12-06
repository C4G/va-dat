"""Integration test: a live audit and report with the provider SDKs faked.

Everything from HTML extraction to the CSV report runs for real. Only the
Anthropic and OpenAI SDK clients are replaced, so no network calls are made
and no key is needed.
"""

from __future__ import annotations

import csv
import re
from types import SimpleNamespace

import anthropic
import openai
import pytest

from entry_points.generate_report import generate_report
from entry_points.run_pipeline import run_pipeline
from processing_scripts.llm_client.request import LLMRequestClient, LLMRequestConfig

PAGE = (
    "<html><head></head><body>"
    "<img src='a.png'><img src='b.png'>"
    "<a href='/x'></a><button></button>"
    "<form><input type='text'></form>"
    "</body></html>"
)

# Request fields that differ between the default request and a preset.
SHAPE_KEYS = ("temperature", "max_tokens", "max_completion_tokens", "reasoning_effort")

EXPECTED = {
    # No preset: the request the pipeline sent before this change.
    "claude-haiku-4-5-20251001": {
        "audit": {"temperature": 0.1, "max_tokens": 8192},
        "dedup": {"temperature": 0.0, "max_tokens": 512},
    },
    # Preset: reasoning effort, no temperature, max_completion_tokens.
    "gpt-6-luna": {
        "audit": {"max_completion_tokens": 24192, "reasoning_effort": "medium"},
        "dedup": {"max_completion_tokens": 24192, "reasoning_effort": "medium"},
    },
}


def _fake_sdks(monkeypatch):
    """Replace both SDK clients with fakes that record every request.

    Audit prompts get an empty JSON object back. The dedup prompt (the only
    one listing "IDX" lines) gets ``[1]``, marking the first row a duplicate.
    """
    requests = {"audit": [], "dedup": []}

    def answer(prompt, kwargs):
        kind = "dedup" if "IDX 1 |" in prompt else "audit"
        requests[kind].append({"prompt": prompt, **kwargs})
        return "[1]" if kind == "dedup" else "{}"

    class FakeAnthropic:
        """Anthropic client whose messages.create answers locally."""

        def __init__(self, **_):
            """Expose ``messages.create``."""
            self.messages = SimpleNamespace(create=self._create)

        def _create(self, **kwargs):
            """Return a Messages-shaped response."""
            text = answer(kwargs["messages"][0]["content"], kwargs)
            return SimpleNamespace(
                model=kwargs["model"],
                content=[SimpleNamespace(type="text", text=text)],
                usage=SimpleNamespace(input_tokens=1, output_tokens=1),
                stop_reason="end_turn",
            )

    class FakeOpenAI:
        """OpenAI client whose chat.completions.create answers locally."""

        def __init__(self, **_):
            """Expose ``chat.completions.create``."""
            completions = SimpleNamespace(create=self._create)
            self.chat = SimpleNamespace(completions=completions)

        def _create(self, **kwargs):
            """Return a Chat Completions-shaped response."""
            text = answer(kwargs["messages"][0]["content"], kwargs)
            return SimpleNamespace(
                model=kwargs["model"],
                choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            )

    monkeypatch.setattr(anthropic, "Anthropic", FakeAnthropic)
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    return requests


@pytest.mark.parametrize("model", EXPECTED)
def test_audit_and_report_send_the_right_request(tmp_path, monkeypatch, model):
    """A live run produces a deduplicated report using the model's request shape."""
    requests = _fake_sdks(monkeypatch)
    html = tmp_path / "page.html"
    html.write_text(PAGE, encoding="utf-8")
    output_dir = tmp_path / "out"

    manifest = run_pipeline(
        html_path=str(html),
        output_dir=output_dir,
        api_key="test-key",
        model=model,
        dry_run=False,
        include_summaries=False,
    )
    report = generate_report(output_dir, tmp_path / "report", api_key="test-key", model=model)

    # Every prompt the pipeline ran succeeded through the request client.
    executed = manifest["prompts_executed"]
    assert executed and all(p["status"] == "success" for p in executed)
    assert len(requests["audit"]) == len(executed)

    # Dedup ran (not silently skipped) and removed the row it was told to.
    assert len(requests["dedup"]) == 1
    rows_sent = len(re.findall(r"^IDX \d+ \|", requests["dedup"][0]["prompt"], re.M))
    with report.open(encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == rows_sent - 1

    # Each request used the shape expected for this model.
    for kind in ("audit", "dedup"):
        for request in requests[kind]:
            shape = {key: request[key] for key in SHAPE_KEYS if key in request}
            assert shape == EXPECTED[model][kind], kind


SAMPLE_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "matches": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["matches"],
    "additionalProperties": False,
}


def test_openai_call_passes_strict_json_schema_and_omits_when_unused(monkeypatch):
    """OpenAI requests include strict response_format only when json_schema is given."""
    recorded: list[dict] = []

    class FakeOpenAI:
        def __init__(self, **_):
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create),
            )

        def _create(self, **kwargs):
            recorded.append(kwargs)
            return SimpleNamespace(
                id="resp-openai-1",
                model=kwargs["model"],
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"matches": ["F-1"]}'),
                        finish_reason="stop",
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
            )

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    client = LLMRequestClient(
        api_key="test-key",
        request_config=LLMRequestConfig(
            model="gpt-6-luna",
            reasoning_effort="medium",
            temperature=None,
            max_output_tokens=2048,
        ),
    )

    structured = client.call("Grade findings", json_schema=SAMPLE_JSON_SCHEMA)
    plain = client.call("Grade findings")

    assert structured["success"] is True
    assert structured["response"] == '{"matches": ["F-1"]}'
    assert structured["model"] == "gpt-6-luna"
    assert structured["stop_reason"] == "stop"
    assert structured["usage"]["input_tokens"] == 10
    assert structured["usage"]["output_tokens"] == 5

    assert recorded[0]["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "response",
            "schema": SAMPLE_JSON_SCHEMA,
            "strict": True,
        },
    }
    assert plain["success"] is True
    assert "response_format" not in recorded[1]


def test_anthropic_call_passes_json_schema_output_config_and_omits_when_unused(
    monkeypatch,
):
    """Anthropic requests include output_config.format only when json_schema is given."""
    recorded: list[dict] = []

    class FakeAnthropic:
        def __init__(self, **_):
            self.messages = SimpleNamespace(create=self._create)

        def _create(self, **kwargs):
            recorded.append(kwargs)
            return SimpleNamespace(
                id="msg-anthropic-1",
                model=kwargs["model"],
                type="message",
                content=[SimpleNamespace(type="text", text='{"matches": ["F-2"]}')],
                usage=SimpleNamespace(input_tokens=12, output_tokens=7),
                stop_reason="end_turn",
            )

    monkeypatch.setattr(anthropic, "Anthropic", FakeAnthropic)
    client = LLMRequestClient(
        api_key="test-key",
        model="claude-haiku-4-5-20251001",
    )

    structured = client.call("Grade findings", json_schema=SAMPLE_JSON_SCHEMA)
    plain = client.call("Grade findings")

    assert structured["success"] is True
    assert structured["response"] == '{"matches": ["F-2"]}'
    assert structured["model"] == "claude-haiku-4-5-20251001"
    assert structured["stop_reason"] == "end_turn"
    assert structured["usage"]["input_tokens"] == 12
    assert structured["usage"]["output_tokens"] == 7

    assert recorded[0]["output_config"] == {
        "format": {
            "type": "json_schema",
            "schema": SAMPLE_JSON_SCHEMA,
        }
    }
    assert plain["success"] is True
    assert "output_config" not in recorded[1]


def test_anthropic_adaptive_thinking_preserves_effort_with_json_schema(monkeypatch):
    """Anthropic adaptive thinking keeps output_config.effort alongside json_schema format."""
    recorded: list[dict] = []

    class FakeStream:
        def __enter__(self):
            return iter(
                [
                    SimpleNamespace(
                        type="message_start",
                        message=SimpleNamespace(
                            id="msg-stream-1",
                            model="claude-opus-4-6",
                            type="message",
                            usage=SimpleNamespace(input_tokens=20, output_tokens=0),
                        ),
                    ),
                    SimpleNamespace(
                        type="content_block_start",
                        content_block=SimpleNamespace(type="text", text='{"matches":'),
                    ),
                    SimpleNamespace(
                        type="content_block_delta",
                        delta=SimpleNamespace(type="text_delta", text=' ["F-3"]}'),
                    ),
                    SimpleNamespace(
                        type="message_delta",
                        delta=SimpleNamespace(stop_reason="end_turn"),
                        usage=SimpleNamespace(output_tokens=9),
                    ),
                    SimpleNamespace(type="message_stop"),
                ]
            )

        def __exit__(self, *_):
            return False

    class FakeAnthropic:
        def __init__(self, **_):
            self.messages = SimpleNamespace(create=self._create)

        def _create(self, **kwargs):
            recorded.append(kwargs)
            return FakeStream()

    monkeypatch.setattr(anthropic, "Anthropic", FakeAnthropic)
    client = LLMRequestClient(
        api_key="test-key",
        request_config=LLMRequestConfig(
            model="claude-opus-4-6",
            reasoning_effort="medium",
            temperature=None,
            max_output_tokens=4096,
            adaptive_thinking=True,
        ),
    )

    result = client.call("Grade findings", json_schema=SAMPLE_JSON_SCHEMA)

    assert result["success"] is True
    assert result["response"] == '{"matches": ["F-3"]}'
    assert recorded[0]["stream"] is True
    assert recorded[0]["output_config"] == {
        "effort": "medium",
        "format": {
            "type": "json_schema",
            "schema": SAMPLE_JSON_SCHEMA,
        },
    }


def test_gemini_call_rejects_json_schema(monkeypatch):
    """Gemini requests fail cleanly rather than silently ignoring json_schema."""
    from google import genai

    called = False

    class FakeGenAI:
        def __init__(self, **_):
            self.models = SimpleNamespace(generate_content=self._generate)

        def _generate(self, **_):
            nonlocal called
            called = True
            raise AssertionError("Gemini SDK should not be called with json_schema")

    monkeypatch.setattr(genai, "Client", FakeGenAI)
    client = LLMRequestClient(api_key="test-key", model="gemini-2.5-flash")

    result = client.call("Grade findings", json_schema=SAMPLE_JSON_SCHEMA)

    assert called is False
    assert result["success"] is False
    assert "json_schema" in result["error"]
    assert result["failure"]["type"] == "ValueError"
