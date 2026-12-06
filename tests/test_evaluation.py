"""End-to-end integration tests for `visionaid-evaluate`.

Everything from Excel parsing, snapshot capture, programmatic checks, LLM prompt
execution, automated matching, cost guardrails, and HTML report generation runs
for real. Only HTTP (`requests.get`) and the provider SDKs (`anthropic`, `openai`)
are faked at the network boundary.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import openai
import openpyxl
import requests

from vision_aid.evaluation.cli import main

URL_HOME = "https://example.org/"
URL_ABOUT = "https://example.org/about/"

HOME_HTML = (
    "<html><head><title>Home</title></head><body>"
    "<h1>Welcome</h1><h3>Skipped Heading</h3>"
    "<img src='hero.png'>"
    "<a href='/more'>Click here</a>"
    "<form><label for='email'>Email</label><input id='email' type='text'></form>"
    "</body></html>"
)

ABOUT_HTML = (
    "<html lang='en'><head><title>About</title></head><body>"
    "<h1>About Us</h1>"
    "<a href='/info'>Read more</a>"
    "</body></html>"
)

_OBJECT_PROMPT_MARKERS = (
    "Evaluate the page title.",
    "Evaluate whether the heading structure",
    "Evaluate whether the landmark structure",
)


def _write_workbook(path: Path, urls: list[str], defect_rows: list[dict[str, str]]) -> Path:
    """Create a realistic Excel audit workbook (intentionally shuffled column order)."""
    headers = [
        "Issue Title",
        "Page name",
        "Steps to Reproduce",
        "WCAG Sc",
        "element name",
        "actual result",
        "expected result",
        "Recommendation for Fix",
        "Sr. #",
    ]
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)

    url_sheet = workbook.create_sheet("URL list")
    url_sheet.append(["Page", "URL"])
    for idx, url in enumerate(urls, start=1):
        url_sheet.append([f"Page {idx}", url])

    defect_sheet = workbook.create_sheet("Defect report")
    defect_sheet.append(headers)
    for row in defect_rows:
        defect_sheet.append([row.get(header, "") for header in headers])

    workbook.save(path)
    workbook.close()
    return path


def _sample_audit(path: Path) -> Path:
    """Write a two-page audit with one programmatic-style, one LLM-style, and one Global finding."""
    return _write_workbook(
        path,
        urls=[URL_HOME, URL_ABOUT],
        defect_rows=[
            {
                "Sr. #": "1",
                "Page name": "Home",
                "element name": "Hero image",
                "Issue Title": "Missing alt text on hero image",
                "Steps to Reproduce": f"Open {URL_HOME} and inspect the hero image.",
                "actual result": "Image has no alt attribute",
                "expected result": "Descriptive alt attribute",
                "Recommendation for Fix": "Add alt text",
                "WCAG Sc": "1.1.1",
            },
            {
                "Sr. #": "2",
                "Page name": "Home",
                "element name": "Link",
                "Issue Title": "Non-descriptive link text",
                "Steps to Reproduce": f"Open {URL_HOME} and read the 'Click here' link.",
                "actual result": "Link says Click here",
                "expected result": "Descriptive link text",
                "Recommendation for Fix": "Describe link destination",
                "WCAG Sc": "2.4.4",
            },
            {
                "Sr. #": "3",
                "Page name": "Global",
                "element name": "Navigation",
                "Issue Title": "Missing main landmark",
                "Steps to Reproduce": f"Check landmarks starting from {URL_HOME}.",
                "actual result": "No main landmark",
                "expected result": "Page has a main landmark",
                "Recommendation for Fix": "Wrap main content in <main>",
                "WCAG Sc": "1.3.1",
            },
        ],
    )


def _fake_http(monkeypatch, pages: dict[str, str]) -> list[str]:
    """Fake `requests.get` returning canned HTML for each URL."""
    fetched: list[str] = []

    def fake_get(url: str, **_kwargs):
        fetched.append(url)
        if url not in pages:
            raise requests.HTTPError(f"404 Not Found: {url}")
        raw = pages[url].encode("utf-8")
        return SimpleNamespace(
            status_code=200,
            content=raw,
            text=pages[url],
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr(requests, "get", fake_get)
    return fetched


def _extract_matcher_payload(prompt: str) -> dict[str, Any]:
    marker = "\n\nData: "
    raw = prompt[prompt.index(marker) + len(marker) :]
    retry_marker = "\n\nYour previous answer was rejected:"
    if retry_marker in raw:
        raw = raw[: raw.index(retry_marker)]
    return json.loads(raw)


def _match_first_candidate(payload: dict[str, Any], *, target_title_substring: str) -> str:
    """Return valid matcher JSON matching the first candidate to the named human finding."""
    candidates = payload.get("candidate_findings") or []
    decisions = []
    used = False
    for hf in payload["human_findings"]:
        if not used and candidates and target_title_substring in hf["problem"]:
            decisions.append(
                {
                    "human_finding_id": hf["human_finding_id"],
                    "finding_ids": [candidates[0]["finding_id"]],
                    "match_reason": "Matched in integration test",
                    "review_notes": "",
                }
            )
            used = True
        else:
            decisions.append(
                {
                    "human_finding_id": hf["human_finding_id"],
                    "finding_ids": [],
                    "match_reason": "",
                    "review_notes": "",
                }
            )
    return json.dumps({"decisions": decisions})


def _fake_providers(
    monkeypatch,
    *,
    on_model_call=None,
    on_matcher_call=None,
    input_tokens: int = 1_000,
    output_tokens: int = 200,
) -> list[dict[str, Any]]:
    """Replace Anthropic and OpenAI SDKs with local fakes and record every call."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")

    def dispatch(provider: str, kwargs: dict[str, Any]) -> tuple[str, int, int]:
        prompt = kwargs["messages"][0]["content"]
        is_matcher = "response_format" in kwargs or "format" in (kwargs.get("output_config") or {})
        record: dict[str, Any] = {
            "provider": provider,
            "model": kwargs["model"],
            "is_matcher": is_matcher,
            "prompt": prompt,
        }
        calls.append(record)
        if is_matcher:
            payload = _extract_matcher_payload(prompt)
            record["payload"] = payload
            if on_matcher_call is not None:
                text = on_matcher_call(payload, record)
            else:
                text = _match_first_candidate(payload, target_title_substring="__none__")
        elif on_model_call is not None:
            text = on_model_call(prompt, record)
        else:
            text = "{}" if any(m in prompt for m in _OBJECT_PROMPT_MARKERS) else "[]"
        return text, input_tokens, output_tokens

    class FakeStream:
        def __init__(self, model: str, text: str, in_tok: int, out_tok: int):
            self._events = [
                SimpleNamespace(
                    type="message_start",
                    message=SimpleNamespace(
                        id="msg-1",
                        model=model,
                        type="message",
                        usage=SimpleNamespace(
                            input_tokens=in_tok,
                            output_tokens=0,
                            cache_read_input_tokens=0,
                            cache_creation_input_tokens=0,
                        ),
                    ),
                ),
                SimpleNamespace(
                    type="content_block_start",
                    content_block=SimpleNamespace(type="text", text=text),
                ),
                SimpleNamespace(
                    type="message_delta",
                    delta=SimpleNamespace(stop_reason="end_turn"),
                    usage=SimpleNamespace(output_tokens=out_tok),
                ),
                SimpleNamespace(type="message_stop"),
            ]

        def __enter__(self):
            return iter(self._events)

        def __exit__(self, *_):
            return False

    class FakeAnthropic:
        def __init__(self, **_):
            self.messages = SimpleNamespace(create=self._create)

        def _create(self, **kwargs):
            text, in_tok, out_tok = dispatch("anthropic", kwargs)
            if kwargs.get("stream"):
                return FakeStream(kwargs["model"], text, in_tok, out_tok)
            return SimpleNamespace(
                id="msg-1",
                model=kwargs["model"],
                type="message",
                content=[SimpleNamespace(type="text", text=text)],
                usage=SimpleNamespace(
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                ),
                stop_reason="end_turn",
            )

    class FakeOpenAI:
        def __init__(self, **_):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            text, in_tok, out_tok = dispatch("openai", kwargs)
            return SimpleNamespace(
                id="chatcmpl-1",
                model=kwargs["model"],
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=text),
                        finish_reason="stop",
                    )
                ],
                usage=SimpleNamespace(
                    prompt_tokens=in_tok,
                    completion_tokens=out_tok,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=0),
                ),
            )

    monkeypatch.setattr(anthropic, "Anthropic", FakeAnthropic)
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    return calls


def _sample_llm_finding(prompt: str, _record: dict[str, Any]) -> str:
    if any(m in prompt for m in _OBJECT_PROMPT_MARKERS):
        return "{}"
    if "Click here" in prompt or "Read more" in prompt:
        text = "Click here" if "Click here" in prompt else "Read more"
        return json.dumps(
            [
                {
                    "text": text,
                    "is_clear": False,
                    "reason": "Link text is ambiguous out of context",
                    "location_hint": "main content",
                    "recommended_fix": "Use descriptive text",
                }
            ]
        )
    return "[]"


def test_capture_and_run_end_to_end_with_cache_reuse(tmp_path, monkeypatch):
    """Capture downloads snapshots; run builds cache + report.html; second run reuses cache."""
    monkeypatch.chdir(tmp_path)
    audit = _sample_audit(tmp_path / "audit.xlsx")
    fetched = _fake_http(monkeypatch, {URL_HOME: HOME_HTML, URL_ABOUT: ABOUT_HTML})
    snapshots_dir = tmp_path / "snapshots"

    assert main(["capture", "--human-audit", str(audit), "--output-dir", str(snapshots_dir)]) == 0
    assert fetched == [URL_HOME, URL_ABOUT]
    assert (snapshots_dir / "snapshots.json").is_file()
    assert (snapshots_dir / "page-001.html").is_file()
    assert (snapshots_dir / "page-002.html").is_file()

    def on_matcher(payload: dict[str, Any], _record: dict[str, Any]) -> str:
        if payload["source"] == "programmatic":
            return _match_first_candidate(payload, target_title_substring="Missing alt text")
        return _match_first_candidate(payload, target_title_substring="Non-descriptive link text")

    calls = _fake_providers(monkeypatch, on_model_call=_sample_llm_finding, on_matcher_call=on_matcher)

    # First run builds programmatic-matches.json and writes a single report.html.
    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(audit),
            "--max-cost-usd",
            "5",
            "--yes",
        ]
    )
    assert exit_code == 0
    cache_path = snapshots_dir / "programmatic-matches.json"
    assert cache_path.is_file()
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert set(cache["pages"].keys()) == {URL_HOME, URL_ABOUT}

    reports = list((tmp_path / ".model-evaluation").rglob("report.html"))
    assert len(reports) == 1
    html = reports[0].read_text(encoding="utf-8")
    assert "Missing alt text on hero image" in html
    assert "Non-descriptive link text" in html

    prog_calls_first = [c for c in calls if c["is_matcher"] and c["payload"]["source"] == "programmatic"]
    assert len(prog_calls_first) == 2

    # Second run reuses the cached programmatic matches without re-calling the matcher for them.
    calls.clear()
    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(audit),
            "--max-cost-usd",
            "5",
            "--yes",
        ]
    )
    assert exit_code == 0
    prog_calls_second = [c for c in calls if c["is_matcher"] and c["payload"]["source"] == "programmatic"]
    assert prog_calls_second == []


def test_series_inline_capture_and_lazy_url_filtering(tmp_path, monkeypatch):
    """Inline --capture + --url evaluates a subset lazily, then a full run reuses that cache."""
    monkeypatch.chdir(tmp_path)
    audit = _sample_audit(tmp_path / "audit.xlsx")
    _fake_http(monkeypatch, {URL_HOME: HOME_HTML, URL_ABOUT: ABOUT_HTML})
    snapshots_dir = tmp_path / "captured"
    calls = _fake_providers(monkeypatch, on_model_call=_sample_llm_finding)

    # Subset series (-n 2) with inline --capture: only URL_HOME is evaluated and cached.
    exit_code = main(
        [
            "run",
            "--capture",
            "--output-dir",
            str(snapshots_dir),
            "--human-audit",
            str(audit),
            "--url",
            URL_HOME,
            "-n",
            "2",
            "--max-cost-usd",
            "5",
            "--yes",
        ]
    )
    assert exit_code == 0
    cache = json.loads((snapshots_dir / "programmatic-matches.json").read_text(encoding="utf-8"))
    assert set(cache["pages"].keys()) == {URL_HOME}
    llm_matcher_calls = [c for c in calls if c["is_matcher"] and c["payload"]["source"] == "llm"]
    assert len(llm_matcher_calls) == 2  # 2 runs x 1 URL

    # Full run reuses URL_HOME from cache and only populates URL_ABOUT.
    calls.clear()
    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(audit),
            "--max-cost-usd",
            "5",
            "--yes",
        ]
    )
    assert exit_code == 0
    prog_calls = [c for c in calls if c["is_matcher"] and c["payload"]["source"] == "programmatic"]
    assert [c["payload"]["source_url"] for c in prog_calls] == [URL_ABOUT]


def test_matcher_retry_and_series_continuation_on_run_failure(tmp_path, monkeypatch):
    """A bad matcher reply is retried once; a failing run does not abort the series."""
    monkeypatch.chdir(tmp_path)
    audit = _sample_audit(tmp_path / "audit.xlsx")
    _fake_http(monkeypatch, {URL_HOME: HOME_HTML, URL_ABOUT: ABOUT_HTML})
    snapshots_dir = tmp_path / "snapshots"
    assert main(["capture", "--human-audit", str(audit), "--output-dir", str(snapshots_dir)]) == 0

    llm_matcher_attempts = 0

    def on_matcher(payload: dict[str, Any], _record: dict[str, Any]) -> str:
        nonlocal llm_matcher_attempts
        if payload["source"] == "programmatic":
            return _match_first_candidate(payload, target_title_substring="__none__")
        llm_matcher_attempts += 1
        # Run 1 attempt 1: invalid JSON -> retried once and succeeds on attempt 2.
        if llm_matcher_attempts == 1:
            return "not valid json"
        if llm_matcher_attempts == 2:
            return _match_first_candidate(payload, target_title_substring="__none__")
        # Run 2: fail both attempts so run 2 is incomplete while run 1 stays complete.
        return "still invalid json"

    _fake_providers(monkeypatch, on_model_call=_sample_llm_finding, on_matcher_call=on_matcher)

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(audit),
            "--url",
            URL_HOME,
            "-n",
            "2",
            "--max-cost-usd",
            "5",
            "--yes",
        ]
    )
    # Non-zero exit because only 1 of 2 runs completed, but report.html is still generated.
    assert exit_code == 1
    assert llm_matcher_attempts == 4  # 2 attempts for run 1 (retry succeeded) + 2 for run 2 (failed)
    reports = list((tmp_path / ".model-evaluation").rglob("report.html"))
    assert len(reports) == 1


def test_confirmation_abort_and_budget_guardrail(tmp_path, monkeypatch):
    """Declining confirmation makes zero API calls; exhausting --max-cost-usd stops early."""
    monkeypatch.chdir(tmp_path)
    audit = _sample_audit(tmp_path / "audit.xlsx")
    _fake_http(monkeypatch, {URL_HOME: HOME_HTML, URL_ABOUT: ABOUT_HTML})
    snapshots_dir = tmp_path / "snapshots"
    assert main(["capture", "--human-audit", str(audit), "--output-dir", str(snapshots_dir)]) == 0

    calls = _fake_providers(monkeypatch, input_tokens=500_000, output_tokens=100_000)
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")

    # Declining confirmation aborts before any paid API call.
    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(audit),
            "--url",
            URL_HOME,
            "--max-cost-usd",
            "1",
        ]
    )
    assert exit_code == 1
    assert calls == []

    # A tiny budget stops early after the first expensive request and still writes report.html.
    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(audit),
            "--url",
            URL_HOME,
            "-n",
            "3",
            "--max-cost-usd",
            "0.01",
            "--yes",
        ]
    )
    assert exit_code == 1
    assert len(calls) >= 1
    reports = list((tmp_path / ".model-evaluation").rglob("report.html"))
    assert len(reports) == 1
