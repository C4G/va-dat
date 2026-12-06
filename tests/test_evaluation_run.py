"""End-to-end CLI tests for `visionaid-evaluate run`."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import openai
import openpyxl
import pytest

from vision_aid.evaluation.cli import main

DEFAULT_DEFECT_HEADERS = [
    "Sr. #",
    "element name",
    "Browser Combination",
    "Page name",
    "Issue Title",
    "Steps to Reproduce",
    "actual result",
    "expected result",
    "Recommendation for Fix",
    "WCAG Sc",
]

# HTML that triggers programmatic checks (missing alt on <img>, missing lang on <html>)
# and also has headings/links/forms for LLM prompts.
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


def _write_workbook(
    path: Path,
    *,
    urls: list[str],
    defect_rows: list[dict[str, str]],
) -> Path:
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)

    url_sheet = workbook.create_sheet("URL list")
    url_sheet.append(["Page", "URL"])
    for index, url in enumerate(urls, start=1):
        url_sheet.append([f"Page {index}", url])

    defect_sheet = workbook.create_sheet("Defect report")
    defect_sheet.append(DEFAULT_DEFECT_HEADERS)
    for row in defect_rows:
        defect_sheet.append([row.get(header, "") for header in DEFAULT_DEFECT_HEADERS])

    workbook.save(path)
    workbook.close()
    return path


def _write_snapshots(
    snapshots_dir: Path,
    pages: dict[str, str],
    *,
    human_audit_filename: str = "audit.xlsx",
) -> Path:
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for idx, (url, html) in enumerate(pages.items(), start=1):
        filename = f"page-{idx:03d}.html"
        (snapshots_dir / filename).write_text(html, encoding="utf-8")
        entries.append({"source_url": url, "html": filename})
    manifest = snapshots_dir / "snapshots.json"
    manifest.write_text(
        json.dumps(
            {"human_audit_filename": human_audit_filename, "snapshots": entries},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return snapshots_dir


_OBJECT_PROMPT_MARKERS = (
    "Evaluate the page title.",
    "Evaluate whether the heading structure",
    "Evaluate whether the landmark structure",
)


def _empty_model_response(prompt: str) -> str:
    """Return a schema-valid empty JSON response matching the prompt's expected shape."""
    if any(marker in prompt for marker in _OBJECT_PROMPT_MARKERS):
        return "{}"
    return "[]"


def _extract_matcher_payload(prompt: str) -> dict[str, Any]:
    """Parse the JSON Data payload appended to a matcher prompt."""
    marker = "\n\nData: "
    idx = prompt.index(marker) + len(marker)
    raw = prompt[idx:]
    retry_marker = "\n\nYour previous answer was rejected:"
    if retry_marker in raw:
        raw = raw[: raw.index(retry_marker)]
    return json.loads(raw)


def _fake_providers(
    monkeypatch,
    *,
    on_model_call=None,
    on_matcher_call=None,
    input_tokens: int = 1000,
    output_tokens: int = 200,
):
    """Fake Anthropic and OpenAI SDK clients, recording every call."""
    calls: list[dict[str, Any]] = []

    def dispatch(provider: str, kwargs: dict[str, Any]) -> tuple[str, int, int]:
        prompt = kwargs["messages"][0]["content"]
        is_matcher = (
            "response_format" in kwargs
            or "format" in (kwargs.get("output_config") or {})
        )
        record = {
            "provider": provider,
            "model": kwargs["model"],
            "is_matcher": is_matcher,
            "prompt": prompt,
            "kwargs": kwargs,
        }
        calls.append(record)
        if is_matcher:
            payload = _extract_matcher_payload(prompt)
            record["payload"] = payload
            if on_matcher_call is not None:
                text = on_matcher_call(payload, record, calls)
            else:
                text = json.dumps(
                    {
                        "decisions": [
                            {
                                "human_finding_id": hf["human_finding_id"],
                                "finding_ids": [],
                                "match_reason": "",
                                "review_notes": "",
                            }
                            for hf in payload["human_findings"]
                        ]
                    }
                )
        else:
            if on_model_call is not None:
                text = on_model_call(prompt, record, calls)
            else:
                text = _empty_model_response(prompt)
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
            completions = SimpleNamespace(create=self._create)
            self.chat = SimpleNamespace(completions=completions)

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
                    prompt_tokens_details=SimpleNamespace(
                        cached_tokens=0, cache_write_tokens=0
                    ),
                ),
            )

    monkeypatch.setattr(anthropic, "Anthropic", FakeAnthropic)
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    return calls


def test_run_end_to_end_builds_cache_scores_and_writes_only_report_html(
    tmp_path, monkeypatch, capsys
):
    """A single run caches programmatic matches, grades LLM findings, and writes only report.html."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    url_about = "https://example.org/about/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home, url_about],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text on hero image",
                "Steps to Reproduce": f"Open {url_home} and inspect hero.png",
                "actual result": "Image has no alt attribute",
                "expected result": "Image has alt text",
                "Recommendation for Fix": "Add alt attribute",
                "WCAG Sc": "1.1.1",
            },
            {
                "Sr. #": "2",
                "element name": "Click here link",
                "Page name": "Home",
                "Issue Title": "Ambiguous link text",
                "Steps to Reproduce": f"Open {url_home} and check link",
                "actual result": "Link says Click here",
                "expected result": "Descriptive link text",
                "Recommendation for Fix": "Use meaningful text",
                "WCAG Sc": "2.4.4",
            },
            {
                "Sr. #": "3",
                "element name": "Navigation link",
                "Page name": "Global",
                "Issue Title": "Global vague link text",
                "Steps to Reproduce": "Check every page",
                "actual result": "Link text is vague",
                "expected result": "Clear link text",
                "Recommendation for Fix": "Clarify link text",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    snapshots_dir = _write_snapshots(
        tmp_path / "snapshots",
        {url_home: HOME_HTML, url_about: ABOUT_HTML},
    )

    def fake_model_call(prompt: str, record: dict, _calls: list) -> str:
        # Return an unclear link finding when the link_clarity prompt runs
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
        return _empty_model_response(prompt)

    def fake_matcher_call(payload: dict, _record: dict, _calls: list) -> str:
        decisions = []
        source_kind = payload["source"]
        candidates = payload["candidate_findings"]
        for hf in payload["human_findings"]:
            hf_id = hf["human_finding_id"]
            if source_kind == "programmatic" and hf_id == "human-row-2":
                # Match the missing alt programmatic finding on Home
                alt_ids = [
                    c["finding_id"]
                    for c in candidates
                    if "alt" in c["problem"].lower() or "alt" in c["prompt"].lower()
                ]
                decisions.append(
                    {
                        "human_finding_id": hf_id,
                        "finding_ids": alt_ids[:1],
                        "match_reason": "Programmatic check flagged missing alt" if alt_ids else "",
                        "review_notes": "",
                    }
                )
            elif source_kind == "llm" and hf_id == "human-row-3" and candidates:
                decisions.append(
                    {
                        "human_finding_id": hf_id,
                        "finding_ids": [candidates[0]["finding_id"]],
                        "match_reason": "LLM flagged ambiguous Click here link",
                        "review_notes": "",
                    }
                )
            elif (
                source_kind == "llm"
                and hf_id == "human-row-4"
                and payload["source_url"] == url_about
                and candidates
            ):
                # Global finding caught only on About page — should still count as caught once!
                decisions.append(
                    {
                        "human_finding_id": hf_id,
                        "finding_ids": [candidates[0]["finding_id"]],
                        "match_reason": "LLM flagged vague Read more link on About page",
                        "review_notes": "",
                    }
                )
            else:
                decisions.append(
                    {
                        "human_finding_id": hf_id,
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "",
                    }
                )
        return json.dumps({"decisions": decisions})

    calls = _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "--model",
            "claude-haiku-5-5",
            "--max-cost-usd",
            "2.00",
            "--yes",
        ]
    )

    assert exit_code == 0
    stdout = capsys.readouterr().out
    assert "claude-haiku-5-5" in stdout
    assert "gpt-6-luna" in stdout
    assert "2.00" in stdout or "$2" in stdout

    # Cache created inside snapshots dir, keyed by page URL
    cache_path = snapshots_dir / "programmatic-matches.json"
    assert cache_path.is_file()
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert set(cache["pages"].keys()) == {url_home, url_about}

    # Verify LLM matcher received page_evidence in memory
    llm_matcher_calls = [
        c for c in calls if c["is_matcher"] and c["payload"]["source"] == "llm"
    ]
    assert len(llm_matcher_calls) == 2
    assert llm_matcher_calls[0]["payload"]["page_evidence"]
    assert "cl01_payload" in llm_matcher_calls[0]["payload"]["page_evidence"]

    # Verify ONLY report.html is written in the new evaluation folder
    eval_root = tmp_path / ".model-evaluation"
    eval_dirs = [p for p in eval_root.iterdir() if p.is_dir()]
    assert len(eval_dirs) == 1
    written_files = list(eval_dirs[0].rglob("*"))
    assert [p.name for p in written_files] == ["report.html"]

    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")
    # 3 total human findings:
    # - Programmatic: 1/3 (33.3%)
    # - Non-programmatic: 2 findings (human-row-3 + Global human-row-4), both caught by LLM -> 2/2 (100.0%)
    # - Overall: 3/3 (100.0%)
    assert "33.3%" in html
    assert "100.0%" in html
    assert "Missing alt text on hero image" in html
    assert "Ambiguous link text" in html
    assert "Global vague link text" in html
    assert "LLM flagged vague Read more link on About page" in html


def test_run_reuses_programmatic_cache_without_staleness_locks(
    tmp_path, monkeypatch
):
    """A second run reuses programmatic-matches.json without calling the programmatic matcher."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    calls = _fake_providers(monkeypatch)
    args = [
        "run",
        "--snapshots",
        str(snapshots_dir),
        "--human-audit",
        str(workbook),
        "--max-cost-usd",
        "1.00",
        "--yes",
    ]

    assert main(args) == 0
    prog_calls_first = [
        c for c in calls if c["is_matcher"] and c["payload"]["source"] == "programmatic"
    ]
    assert len(prog_calls_first) == 1

    # Modify the HTML snapshot slightly to prove no SHA-256 staleness lock rejects reuse.
    (snapshots_dir / "page-001.html").write_text(
        HOME_HTML + "<!-- touched -->", encoding="utf-8"
    )
    calls.clear()

    assert main(args) == 0
    prog_calls_second = [
        c for c in calls if c["is_matcher"] and c["payload"]["source"] == "programmatic"
    ]
    assert prog_calls_second == []


def test_run_confirmation_prompt_abort_and_approve_live(
    tmp_path, monkeypatch, capsys
):
    """Interactive confirmation blocks spend unless 'yes' is entered; --approve-live skips it."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})
    calls = _fake_providers(monkeypatch)

    # Declining confirmation makes zero API calls and writes no evaluation directory.
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")
    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "--max-cost-usd",
            "1.50",
        ]
    )
    assert exit_code != 0
    assert calls == []
    assert not (tmp_path / ".model-evaluation").exists()
    out = capsys.readouterr().out
    assert "Evaluation Plan:" in out
    assert "claude-haiku-5-5" in out
    assert "gpt-6-luna" in out
    assert "$1.5" in out

    # Confirming with 'yes' runs the evaluation.
    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    assert (
        main(
            [
                "run",
                "--snapshots",
                str(snapshots_dir),
                "--human-audit",
                str(workbook),
                "--max-cost-usd",
                "1.50",
            ]
        )
        == 0
    )
    assert len(calls) > 0

    # --approve-live skips input() entirely.
    def fail_if_prompted(_prompt):
        raise AssertionError("input() should not be called with --approve-live")

    monkeypatch.setattr("builtins.input", fail_if_prompted)
    assert (
        main(
            [
                "run",
                "--snapshots",
                str(snapshots_dir),
                "--human-audit",
                str(workbook),
                "--max-cost-usd",
                "1.50",
                "--approve-live",
            ]
        )
        == 0
    )


def test_run_rejects_removed_live_flag_and_non_positive_cost(tmp_path, capsys):
    """--live preview mode is removed and --max-cost-usd must be positive."""
    with pytest.raises(SystemExit) as exc_live:
        main(["run", "--snapshots", str(tmp_path), "--max-cost-usd", "1.00", "--live"])
    assert exc_live.value.code != 0
    assert "--live" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_cost:
        main(["run", "--snapshots", str(tmp_path), "--max-cost-usd", "0"])
    assert exc_cost.value.code != 0


@pytest.mark.parametrize(
    "bad_response_kind,expected_error_hint",
    [
        ("invalid_json", "Expecting value"),
        ("missing_finding", "missing decision"),
        ("unknown_id", "unknown finding_id"),
        ("reused_id", "reused"),
        ("missing_reason", "match_reason"),
    ],
)
def test_matcher_validates_and_retries_once_with_error_appended(
    tmp_path, monkeypatch, bad_response_kind, expected_error_hint
):
    """Invalid matcher responses trigger one retry with the validation error appended."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Link 1",
                "Page name": "Home",
                "Issue Title": "Ambiguous link 1",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "2.4.4",
            },
            {
                "Sr. #": "2",
                "element name": "Link 2",
                "Page name": "Home",
                "Issue Title": "Ambiguous link 2",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    # Pre-seed programmatic cache so only the LLM matcher runs in this test.
    (snapshots_dir / "programmatic-matches.json").write_text(
        json.dumps(
            {
                "pages": {
                    url_home: {
                        "matcher_model": "gpt-6-luna",
                        "programmatic_findings": [],
                        "decisions": {
                            "human-row-2": {"finding_ids": [], "match_reason": "", "review_notes": ""},
                            "human-row-3": {"finding_ids": [], "match_reason": "", "review_notes": ""},
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    def fake_model_call(prompt: str, _record: dict, _calls: list) -> str:
        if "Click here" in prompt:
            return json.dumps(
                [
                    {
                        "text": "Click here",
                        "is_clear": False,
                        "reason": "Ambiguous link text",
                        "location_hint": "body",
                        "recommended_fix": "Describe link target",
                    }
                ]
            )
        return _empty_model_response(prompt)

    attempt = {"count": 0}

    def fake_matcher_call(payload: dict, _record: dict, _calls: list) -> str:
        attempt["count"] += 1
        fid = payload["candidate_findings"][0]["finding_id"]
        if attempt["count"] == 1:
            if bad_response_kind == "invalid_json":
                return "not valid json {"
            if bad_response_kind == "missing_finding":
                return json.dumps(
                    {
                        "decisions": [
                            {
                                "human_finding_id": "human-row-2",
                                "finding_ids": [fid],
                                "match_reason": "Matched",
                                "review_notes": "",
                            }
                        ]
                    }
                )
            if bad_response_kind == "unknown_id":
                return json.dumps(
                    {
                        "decisions": [
                            {
                                "human_finding_id": "human-row-2",
                                "finding_ids": ["llm-does-not-exist"],
                                "match_reason": "Matched",
                                "review_notes": "",
                            },
                            {
                                "human_finding_id": "human-row-3",
                                "finding_ids": [],
                                "match_reason": "",
                                "review_notes": "",
                            },
                        ]
                    }
                )
            if bad_response_kind == "reused_id":
                return json.dumps(
                    {
                        "decisions": [
                            {
                                "human_finding_id": "human-row-2",
                                "finding_ids": [fid],
                                "match_reason": "Matched 1",
                                "review_notes": "",
                            },
                            {
                                "human_finding_id": "human-row-3",
                                "finding_ids": [fid],
                                "match_reason": "Matched 2",
                                "review_notes": "",
                            },
                        ]
                    }
                )
            if bad_response_kind == "missing_reason":
                return json.dumps(
                    {
                        "decisions": [
                            {
                                "human_finding_id": "human-row-2",
                                "finding_ids": [fid],
                                "match_reason": "   ",
                                "review_notes": "",
                            },
                            {
                                "human_finding_id": "human-row-3",
                                "finding_ids": [],
                                "match_reason": "",
                                "review_notes": "",
                            },
                        ]
                    }
                )
        # Valid response on retry (attempt 2)
        return json.dumps(
            {
                "decisions": [
                    {
                        "human_finding_id": "human-row-2",
                        "finding_ids": [fid],
                        "match_reason": "Valid match on retry",
                        "review_notes": "",
                    },
                    {
                        "human_finding_id": "human-row-3",
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "",
                    },
                ]
            }
        )

    calls = _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "--max-cost-usd",
            "1.00",
            "--yes",
        ]
    )

    assert exit_code == 0
    matcher_calls = [c for c in calls if c["is_matcher"]]
    assert len(matcher_calls) == 2
    assert "Your previous answer was rejected:" in matcher_calls[1]["prompt"]
    assert expected_error_hint in matcher_calls[1]["prompt"]


def test_matcher_fails_cleanly_after_second_invalid_response(tmp_path, monkeypatch):
    """A second consecutive invalid matcher response marks the run incomplete and writes report.html."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    calls = _fake_providers(
        monkeypatch,
        on_matcher_call=lambda _payload, _rec, _calls: "not-json",
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "--max-cost-usd",
            "1.00",
            "--yes",
        ]
    )

    assert exit_code != 0
    matcher_calls = [c for c in calls if c["is_matcher"]]
    assert len(matcher_calls) == 2

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    assert len(eval_dirs) == 1
    assert [p.name for p in eval_dirs[0].rglob("*")] == ["report.html"]
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")
    assert "Incomplete" in html


def test_scoring_excludes_programmatic_findings_from_llm_rate_while_grading_all(
    tmp_path, monkeypatch
):
    """LLM catches on programmatic findings are graded and shown, without skewing LLM rate."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Programmatic-caught issue also caught by LLM",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
            {
                "Sr. #": "2",
                "element name": "Click here link",
                "Page name": "Home",
                "Issue Title": "Non-programmatic issue missed by LLM",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    def fake_model_call(prompt: str, _record: dict, _calls: list) -> str:
        if "Click here" in prompt:
            return json.dumps(
                [
                    {
                        "text": "Click here",
                        "is_clear": False,
                        "reason": "Some LLM finding",
                        "location_hint": "body",
                        "recommended_fix": "Fix",
                    }
                ]
            )
        return _empty_model_response(prompt)

    def fake_matcher_call(payload: dict, _record: dict, _calls: list) -> str:
        candidates = payload["candidate_findings"]
        # Both programmatic and LLM catch human-row-2; neither catches human-row-3.
        return json.dumps(
            {
                "decisions": [
                    {
                        "human_finding_id": "human-row-2",
                        "finding_ids": [candidates[0]["finding_id"]],
                        "match_reason": f"Matched by {payload['source']}",
                        "review_notes": "",
                    },
                    {
                        "human_finding_id": "human-row-3",
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "Partial clue only",
                    },
                ]
            }
        )

    calls = _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    assert (
        main(
            [
                "run",
                "--snapshots",
                str(snapshots_dir),
                "--human-audit",
                str(workbook),
                "--max-cost-usd",
                "1.00",
                "--yes",
            ]
        )
        == 0
    )

    # LLM matcher received BOTH human findings (including the programmatic one)
    llm_matcher_calls = [
        c for c in calls if c["is_matcher"] and c["payload"]["source"] == "llm"
    ]
    assert len(llm_matcher_calls) == 1
    assert [hf["human_finding_id"] for hf in llm_matcher_calls[0]["payload"]["human_findings"]] == [
        "human-row-2",
        "human-row-3",
    ]

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")
    # Programmatic: 1/2 (50.0%)
    # LLM (on non-programmatic): 0/1 (0.0%) — NOT 1/1!
    # Overall: 1/2 (50.0%)
    assert "0.0%" in html
    assert "0/1 non-programmatic findings" in html
    assert "50.0%" in html
    assert "Matched by llm" in html
    assert "Partial clue only" in html


def test_budget_guardrail_stops_early_and_writes_incomplete_report(tmp_path, monkeypatch):
    """Exhausting --max-cost-usd stops further requests, writes report.html, and exits non-zero."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    # With 1,000,000 input + 200,000 output tokens on gpt-6-luna (long context: $0.20/M in, $0.75/M out),
    # the very first programmatic matcher call costs $0.35, immediately exceeding $0.10.
    calls = _fake_providers(
        monkeypatch,
        input_tokens=1_000_000,
        output_tokens=200_000,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "--max-cost-usd",
            "0.10",
            "--yes",
        ]
    )

    assert exit_code != 0
    # Stopped right after the single programmatic matcher request exhausted the $0.10 guardrail.
    assert len(calls) == 1

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    assert len(eval_dirs) == 1
    assert [p.name for p in eval_dirs[0].rglob("*")] == ["report.html"]
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")
    assert "Incomplete" in html
    assert "Cost guardrail" in html


def test_multi_run_series_computes_variance_and_catch_frequency(tmp_path, monkeypatch):
    """-n 3 runs the model and LLM matcher 3 times, reuses programmatic cache, and reports stats."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text on hero image",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
            {
                "Sr. #": "2",
                "element name": "Click here link",
                "Page name": "Home",
                "Issue Title": "Ambiguous link text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "2.4.4",
            },
            {
                "Sr. #": "3",
                "element name": "Skipped heading",
                "Page name": "Home",
                "Issue Title": "Heading hierarchy skip",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.3.1",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    # Across 3 runs, programmatic always catches human-row-2 (1/3 = 33.3%).
    # Non-programmatic findings are human-row-3 and human-row-4 (2 findings):
    # - Run 1: LLM catches human-row-3 only -> LLM rate 1/2 (50.0%), Overall 2/3 (66.7%)
    # - Run 2: LLM catches both -> LLM rate 2/2 (100.0%), Overall 3/3 (100.0%)
    # - Run 3: LLM catches neither -> LLM rate 0/2 (0.0%), Overall 1/3 (33.3%)
    # Stats across 3 runs:
    # - LLM rate: mean 50.0%, min 0.0%, max 100.0%, sample stdev 50.0%
    # - Overall rate: mean 66.7%, min 33.3%, max 100.0%, sample stdev 33.3%
    # Per-finding LLM catch frequency:
    # - human-row-2: 0/3
    # - human-row-3: 2/3
    # - human-row-4: 1/3
    llm_matcher_run = {"count": 0}

    def fake_model_call(prompt: str, _record: dict, _calls: list) -> str:
        if "Click here" in prompt:
            return json.dumps(
                [
                    {
                        "text": "Click here",
                        "is_clear": False,
                        "reason": "Ambiguous link text",
                        "location_hint": "body",
                        "recommended_fix": "Describe target",
                    },
                    {
                        "text": "Learn more",
                        "is_clear": False,
                        "reason": "Generic link text",
                        "location_hint": "footer",
                        "recommended_fix": "Describe destination",
                    },
                ]
            )
        return _empty_model_response(prompt)

    def fake_matcher_call(payload: dict, _record: dict, _calls: list) -> str:
        candidates = payload["candidate_findings"]
        if payload["source"] == "programmatic":
            alt_ids = [
                c["finding_id"]
                for c in candidates
                if "alt" in c["problem"].lower() or "alt" in c["prompt"].lower()
            ]
            return json.dumps(
                {
                    "decisions": [
                        {
                            "human_finding_id": "human-row-2",
                            "finding_ids": alt_ids[:1],
                            "match_reason": "Programmatic alt check",
                            "review_notes": "",
                        },
                        {
                            "human_finding_id": "human-row-3",
                            "finding_ids": [],
                            "match_reason": "",
                            "review_notes": "",
                        },
                        {
                            "human_finding_id": "human-row-4",
                            "finding_ids": [],
                            "match_reason": "",
                            "review_notes": "",
                        },
                    ]
                }
            )

        llm_matcher_run["count"] += 1
        run_idx = llm_matcher_run["count"]
        cand_ids = [c["finding_id"] for c in candidates]
        row3_ids = cand_ids[:1] if run_idx in (1, 2) and cand_ids else []
        row4_ids = cand_ids[1:2] if run_idx == 2 and len(cand_ids) > 1 else []
        return json.dumps(
            {
                "decisions": [
                    {
                        "human_finding_id": "human-row-2",
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "",
                    },
                    {
                        "human_finding_id": "human-row-3",
                        "finding_ids": row3_ids,
                        "match_reason": f"Matched link in run {run_idx}" if row3_ids else "",
                        "review_notes": "",
                    },
                    {
                        "human_finding_id": "human-row-4",
                        "finding_ids": row4_ids,
                        "match_reason": f"Matched heading in run {run_idx}" if row4_ids else "",
                        "review_notes": "",
                    },
                ]
            }
        )

    calls = _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "-n",
            "3",
            "--max-cost-usd",
            "5.00",
            "--yes",
        ]
    )

    assert exit_code == 0

    # Programmatic matcher ran once; LLM matcher ran 3 times (once per run).
    prog_calls = [c for c in calls if c["is_matcher"] and c["payload"]["source"] == "programmatic"]
    llm_matcher_calls = [c for c in calls if c["is_matcher"] and c["payload"]["source"] == "llm"]
    assert len(prog_calls) == 1
    assert len(llm_matcher_calls) == 3

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    assert len(eval_dirs) == 1
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")

    # Runs summary shows all 3 completed runs.
    assert "Runs: 3/3" in html
    assert "Run 1" in html
    assert "Run 2" in html
    assert "Run 3" in html

    # Multi-run statistics (mean, min, max, sample stdev) for LLM and Overall rates.
    assert "50.0%" in html  # LLM mean & stdev
    assert "66.7%" in html  # Overall mean
    assert "0.0%" in html  # LLM min
    assert "100.0%" in html  # LLM & Overall max
    assert "33.3%" in html  # Overall min & stdev

    # Per-finding catch frequencies (k/N).
    assert "2/3" in html
    assert "1/3" in html
    assert "0/3" in html


def test_run_rejects_non_positive_runs_count(tmp_path):
    """-n / --runs must be an integer >= 1."""
    with pytest.raises(SystemExit) as exc:
        main(["run", "--snapshots", str(tmp_path), "--max-cost-usd", "1.00", "-n", "0"])
    assert exc.value.code != 0


def test_multi_run_continues_after_provider_and_matcher_failures(tmp_path, monkeypatch):
    """Provider errors and matcher failures mark that run incomplete and continue to remaining runs."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Click here link",
                "Page name": "Home",
                "Issue Title": "Ambiguous link text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    # Pre-seed programmatic cache so only model + LLM matcher calls happen.
    (snapshots_dir / "programmatic-matches.json").write_text(
        json.dumps(
            {
                "pages": {
                    url_home: {
                        "matcher_model": "gpt-6-luna",
                        "programmatic_findings": [],
                        "decisions": {
                            "human-row-2": {"finding_ids": [], "match_reason": "", "review_notes": ""},
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    link_prompt_calls = {"count": 0}
    matcher_calls = {"count": 0}

    def fake_model_call(prompt: str, _record: dict, _calls: list) -> str:
        if "Click here" in prompt:
            link_prompt_calls["count"] += 1
            if link_prompt_calls["count"] == 2:
                raise RuntimeError("transient provider outage")
            return json.dumps(
                [
                    {
                        "text": "Click here",
                        "is_clear": False,
                        "reason": "Ambiguous link text",
                        "location_hint": "body",
                        "recommended_fix": "Describe target",
                    }
                ]
            )
        return _empty_model_response(prompt)

    def fake_matcher_call(payload: dict, _record: dict, _calls: list) -> str:
        matcher_calls["count"] += 1
        # Run 1 -> matcher call 1 (succeeds, catches finding)
        # Run 2 -> fails on model call before matcher
        # Run 3 -> matcher calls 2 and 3 (both invalid JSON -> fails after retry)
        # Run 4 -> matcher call 4 (succeeds, misses finding)
        if matcher_calls["count"] in (2, 3):
            return "not-valid-json"
        candidates = payload["candidate_findings"]
        if matcher_calls["count"] == 1 and candidates:
            return json.dumps(
                {
                    "decisions": [
                        {
                            "human_finding_id": "human-row-2",
                            "finding_ids": [candidates[0]["finding_id"]],
                            "match_reason": "Matched in run 1",
                            "review_notes": "",
                        }
                    ]
                }
            )
        return json.dumps(
            {
                "decisions": [
                    {
                        "human_finding_id": "human-row-2",
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "",
                    }
                ]
            }
        )

    _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "--runs",
            "4",
            "--max-cost-usd",
            "5.00",
            "--yes",
        ]
    )

    # Fewer than 4 runs completed -> non-zero exit.
    assert exit_code != 0

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    assert len(eval_dirs) == 1
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")

    # 2 of 4 runs completed (Runs 1 and 4); Runs 2 and 3 recorded as incomplete with reasons.
    assert "Runs: 2/4" in html
    assert "Run 1" in html
    assert "Run 2" in html
    assert "Run 3" in html
    assert "Run 4" in html
    assert "transient provider outage" in html
    assert "Incomplete" in html
    # Across 2 completed runs (100% and 0%): mean 50.0%, catch frequency 1/2.
    assert "50.0%" in html
    assert "1/2" in html


def test_multi_run_stops_early_when_budget_exhausted(tmp_path, monkeypatch):
    """Reaching --max-cost-usd stops the series early, writes report.html, and exits non-zero."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Click here link",
                "Page name": "Home",
                "Issue Title": "Ambiguous link text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    # Pre-seed programmatic cache so budget goes solely to model + LLM matcher runs.
    (snapshots_dir / "programmatic-matches.json").write_text(
        json.dumps(
            {
                "pages": {
                    url_home: {
                        "matcher_model": "gpt-6-luna",
                        "programmatic_findings": [],
                        "decisions": {
                            "human-row-2": {"finding_ids": [], "match_reason": "", "review_notes": ""},
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # Each request with 100k input + 20k output tokens on haiku/luna ($0.10/M in, $0.50/M out)
    # costs $0.02. HOME_HTML triggers 5 prompts + 1 matcher = $0.12/run.
    # Setting --max-cost-usd 0.15 lets Run 1 complete ($0.12) and stops during Run 2 before Run 3.
    def fake_model_call(prompt: str, _record: dict, _calls: list) -> str:
        if "Click here" in prompt:
            return json.dumps(
                [
                    {
                        "text": "Click here",
                        "is_clear": False,
                        "reason": "Ambiguous link text",
                        "location_hint": "body",
                        "recommended_fix": "Describe target",
                    }
                ]
            )
        return _empty_model_response(prompt)

    calls = _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        input_tokens=100_000,
        output_tokens=20_000,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "-n",
            "3",
            "--max-cost-usd",
            "0.15",
            "--yes",
        ]
    )

    assert exit_code != 0

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    assert len(eval_dirs) == 1
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")

    # Run 1 completed, Run 2 hit budget guardrail, Run 3 was never started.
    assert "Runs: 1/3" in html
    assert "Run 1" in html
    assert "Run 2" in html
    assert "Run 3" not in html
    assert "Cost guardrail" in html
    # Only 1 LLM matcher call completed (Run 1); Run 2 stopped before finishing.
    llm_matcher_calls = [c for c in calls if c["is_matcher"]]
    assert len(llm_matcher_calls) == 1


def test_run_with_capture_downloads_snapshots_and_evaluates_under_one_prompt(
    tmp_path, monkeypatch
):
    """--capture --output-dir prompts once, captures fresh HTML snapshots, and runs evaluation."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    url_about = "https://example.org/about/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home, url_about],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text on hero image",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
            {
                "Sr. #": "2",
                "element name": "Read more link",
                "Page name": "About",
                "Issue Title": "Vague about link",
                "Steps to Reproduce": f"Open {url_about}",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    output_dir = tmp_path / "fresh-snapshots"

    fetched_urls: list[str] = []

    def fake_get(url: str, **_kwargs):
        fetched_urls.append(url)
        body = HOME_HTML if url == url_home else ABOUT_HTML
        return SimpleNamespace(
            content=body.encode("utf-8"),
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr("vision_aid.evaluation.snapshots.requests.get", fake_get)
    calls = _fake_providers(monkeypatch)

    prompts_seen: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts_seen.append(prompt)
        return "yes"

    monkeypatch.setattr("builtins.input", fake_input)

    exit_code = main(
        [
            "run",
            "--capture",
            "--output-dir",
            str(output_dir),
            "--human-audit",
            str(workbook),
            "--max-cost-usd",
            "2.00",
        ]
    )

    assert exit_code == 0
    assert len(prompts_seen) == 1
    assert fetched_urls == [url_home, url_about]
    assert (output_dir / "snapshots.json").is_file()
    assert (output_dir / "page-001.html").is_file()
    assert (output_dir / "page-002.html").is_file()
    assert (output_dir / "programmatic-matches.json").is_file()
    assert len(calls) > 0

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    assert len(eval_dirs) == 1
    assert [p.name for p in eval_dirs[0].rglob("*")] == ["report.html"]


def test_run_capture_flag_validation_rejects_invalid_combinations_before_spending(
    tmp_path, monkeypatch
):
    """--capture/--snapshots/--output-dir constraints are enforced before any HTTP or LLM calls."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
        ],
    )
    existing_dir = tmp_path / "existing-snapshots"
    _write_snapshots(existing_dir, {url_home: HOME_HTML})

    http_called = {"count": 0}

    def fail_get(*_args, **_kwargs):
        http_called["count"] += 1
        raise AssertionError("HTTP fetch should not happen on invalid CLI flags")

    monkeypatch.setattr("vision_aid.evaluation.snapshots.requests.get", fail_get)
    calls = _fake_providers(monkeypatch)

    # 1. --capture without --output-dir
    with pytest.raises(SystemExit) as exc1:
        main(["run", "--capture", "--human-audit", str(workbook), "--max-cost-usd", "1.00", "--yes"])
    assert exc1.value.code != 0

    # 2. --capture paired with --snapshots (mutually exclusive)
    with pytest.raises(SystemExit) as exc2:
        main(
            [
                "run",
                "--capture",
                "--snapshots",
                str(existing_dir),
                "--output-dir",
                str(tmp_path / "out"),
                "--human-audit",
                str(workbook),
                "--max-cost-usd",
                "1.00",
                "--yes",
            ]
        )
    assert exc2.value.code != 0

    # 3. --snapshots paired with --output-dir
    with pytest.raises(SystemExit) as exc3:
        main(
            [
                "run",
                "--snapshots",
                str(existing_dir),
                "--output-dir",
                str(tmp_path / "out"),
                "--human-audit",
                str(workbook),
                "--max-cost-usd",
                "1.00",
                "--yes",
            ]
        )
    assert exc3.value.code != 0

    # 4. --capture with an already-existing --output-dir (rejected before prompting/downloading/spending)
    with pytest.raises(SystemExit) as exc4:
        main(
            [
                "run",
                "--capture",
                "--output-dir",
                str(existing_dir),
                "--human-audit",
                str(workbook),
                "--max-cost-usd",
                "1.00",
                "--yes",
            ]
        )
    assert exc4.value.code != 0

    assert http_called["count"] == 0
    assert calls == []


def test_url_subset_run_lazily_populates_cache_and_full_run_reuses_it(
    tmp_path, monkeypatch
):
    """--url evaluates only requested URLs, caches them lazily, and a subsequent full run reuses them."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    url_about = "https://example.org/about/"
    url_contact = "https://example.org/contact/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home, url_about, url_contact],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text on hero image",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
            {
                "Sr. #": "2",
                "element name": "Read more link",
                "Page name": "About",
                "Issue Title": "Vague about link",
                "Steps to Reproduce": f"Open {url_about}",
                "WCAG Sc": "2.4.4",
            },
            {
                "Sr. #": "3",
                "element name": "Contact link",
                "Page name": "Contact",
                "Issue Title": "Vague contact link",
                "Steps to Reproduce": f"Open {url_contact}",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    snapshots_dir = _write_snapshots(
        tmp_path / "snapshots",
        {url_home: HOME_HTML, url_about: ABOUT_HTML, url_contact: ABOUT_HTML},
    )

    calls = _fake_providers(monkeypatch)

    # First: subset run with two repeatable --url flags (home + about, excluding contact).
    exit_subset = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "--url",
            url_home,
            "--url",
            url_about,
            "--max-cost-usd",
            "2.00",
            "--yes",
        ]
    )
    assert exit_subset == 0

    prog_urls_first = [
        c["payload"]["source_url"]
        for c in calls
        if c["is_matcher"] and c["payload"]["source"] == "programmatic"
    ]
    assert prog_urls_first == [url_home, url_about]

    cache_path = snapshots_dir / "programmatic-matches.json"
    cache_after_subset = json.loads(cache_path.read_text(encoding="utf-8"))
    assert set(cache_after_subset["pages"].keys()) == {url_home, url_about}

    eval_dirs = sorted((tmp_path / ".model-evaluation").iterdir())
    assert len(eval_dirs) == 1
    subset_html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")
    assert "Pages: 2" in subset_html
    assert "Missing alt text on hero image" in subset_html
    assert "Vague about link" in subset_html
    assert "Vague contact link" not in subset_html

    # Second: full run (no --url) reuses home & about from cache and only matches contact!
    calls.clear()
    exit_full = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "--max-cost-usd",
            "2.00",
            "--yes",
        ]
    )
    assert exit_full == 0

    prog_urls_second = [
        c["payload"]["source_url"]
        for c in calls
        if c["is_matcher"] and c["payload"]["source"] == "programmatic"
    ]
    assert prog_urls_second == [url_contact]

    cache_after_full = json.loads(cache_path.read_text(encoding="utf-8"))
    assert set(cache_after_full["pages"].keys()) == {url_home, url_about, url_contact}

    eval_dirs = sorted((tmp_path / ".model-evaluation").iterdir())
    assert len(eval_dirs) == 2
    full_html = (eval_dirs[1] / "report.html").read_text(encoding="utf-8")
    assert "Pages: 3" in full_html
    assert "Vague contact link" in full_html


def test_url_filter_rejects_unknown_url_before_spending(tmp_path, monkeypatch, capsys):
    """Passing an unknown --url fails cleanly before confirmation or any API calls."""
    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})
    calls = _fake_providers(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        main(
            [
                "run",
                "--snapshots",
                str(snapshots_dir),
                "--human-audit",
                str(workbook),
                "--url",
                "https://example.org/does-not-exist/",
                "--max-cost-usd",
                "1.00",
                "--yes",
            ]
        )

    assert exc.value.code != 0
    assert "https://example.org/does-not-exist/" in capsys.readouterr().err
    assert calls == []
    assert not (tmp_path / ".model-evaluation").exists()


def test_single_run_report_surfaces_price_performance_and_expandable_details(
    tmp_path, monkeypatch
):
    """Single-run report.html leads with LLM rate/cost, WCAG/scope table, and expandable per-finding details."""
    from bs4 import BeautifulSoup

    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    url_about = "https://example.org/about/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home, url_about],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text on hero image",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1 Non-text Content",
            },
            {
                "Sr. #": "2",
                "element name": "Click here link",
                "Page name": "Home",
                "Issue Title": "Ambiguous link text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "2.4.4 Link Purpose",
            },
            {
                "Sr. #": "3",
                "element name": "Footer nav link",
                "Page name": "Global",
                "Issue Title": "Global vague link text",
                "Steps to Reproduce": "Check every page",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    snapshots_dir = _write_snapshots(
        tmp_path / "snapshots",
        {url_home: HOME_HTML, url_about: ABOUT_HTML},
    )

    def fake_model_call(prompt: str, _record: dict, _calls: list) -> str:
        if "Click here" in prompt or "Read more" in prompt:
            text = "Click here" if "Click here" in prompt else "Read more"
            return json.dumps(
                [
                    {
                        "text": text,
                        "is_clear": False,
                        "reason": "Ambiguous link text",
                        "location_hint": "body",
                        "recommended_fix": "Use descriptive text",
                    },
                    {
                        "text": "Hero",
                        "is_clear": False,
                        "reason": "Alt text missing on hero",
                        "location_hint": "header",
                        "recommended_fix": "Add alt",
                    },
                ]
            )
        return _empty_model_response(prompt)

    def fake_matcher_call(payload: dict, _record: dict, _calls: list) -> str:
        source_kind = payload["source"]
        candidates = payload["candidate_findings"]
        decisions = []
        for hf in payload["human_findings"]:
            hf_id = hf["human_finding_id"]
            if source_kind == "programmatic" and hf_id == "human-row-2":
                alt_ids = [
                    c["finding_id"]
                    for c in candidates
                    if "alt" in c["problem"].lower() or "alt" in c["prompt"].lower()
                ]
                decisions.append(
                    {
                        "human_finding_id": hf_id,
                        "finding_ids": alt_ids[:1],
                        "match_reason": "Programmatic check caught missing alt",
                        "review_notes": "Deterministic HTML check",
                    }
                )
            elif source_kind == "llm" and hf_id == "human-row-2" and len(candidates) >= 2:
                # LLM ALSO matched the programmatically covered finding!
                decisions.append(
                    {
                        "human_finding_id": hf_id,
                        "finding_ids": [candidates[1]["finding_id"]],
                        "match_reason": "LLM also flagged missing hero alt",
                        "review_notes": "Overlap with programmatic check",
                    }
                )
            elif source_kind == "llm" and hf_id == "human-row-3" and candidates:
                decisions.append(
                    {
                        "human_finding_id": hf_id,
                        "finding_ids": [candidates[0]["finding_id"]],
                        "match_reason": "LLM flagged Click here link",
                        "review_notes": "Clear match on Home",
                    }
                )
            elif source_kind == "llm" and hf_id == "human-row-4":
                decisions.append(
                    {
                        "human_finding_id": hf_id,
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "Global link not reported",
                    }
                )
            else:
                decisions.append(
                    {
                        "human_finding_id": hf_id,
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "",
                    }
                )
        return json.dumps({"decisions": decisions})

    _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "-n",
            "1",
            "--max-cost-usd",
            "2.00",
            "--yes",
        ]
    )
    assert exit_code == 0

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    assert len(eval_dirs) == 1
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    # 1. Self-contained (no external stylesheets or scripts) and printable
    assert not soup.find("link", attrs={"rel": "stylesheet"})
    assert not soup.find("script", attrs={"src": True})
    style_text = "\n".join(s.get_text() for s in soup.find_all("style"))
    assert "@media print" in style_text

    # 2. Prominent headline price-to-performance section at the top
    headline = soup.find("section", attrs={"aria-label": "Headline metrics"})
    assert headline is not None
    headline_text = headline.get_text(" ", strip=True)
    assert "LLM Catch Rate" in headline_text
    assert "50.0%" in headline_text  # 1/2 non-programmatic findings
    assert "1/2 non-programmatic findings" in headline_text
    assert "LLM Cost / Run" in headline_text
    assert "Programmatic Rate" in headline_text
    assert "33.3%" in headline_text  # 1/3 total findings
    assert "Overall Rate" in headline_text
    assert "66.7%" in headline_text  # 2/3 total findings

    # 3. Cost breakdown by role includes all three roles and a total row
    cost_table = soup.find("table", id="cost-table")
    assert cost_table is not None
    cost_text = cost_table.get_text(" ", strip=True)
    assert "Programmatic Matcher" in cost_text
    assert "Model Under Test" in cost_text
    assert "LLM Matcher" in cost_text
    assert "Total" in cost_text

    # 4. Granular findings table has WCAG, Scope (Global vs Page-local), and expandable <details> rows
    findings_table = soup.find("table", id="findings-table")
    assert findings_table is not None
    headers = [th.get_text(" ", strip=True) for th in findings_table.find_all("th")]
    assert "Issue" in headers
    assert "WCAG" in headers
    assert "Scope" in headers
    assert "Programmatic" in headers
    assert "LLM" in headers
    assert "Overall" in headers

    disclosures = findings_table.find_all("details")
    assert len(disclosures) == 3

    table_text = findings_table.get_text(" ", strip=True)
    assert "1.1.1" in table_text
    assert "2.4.4" in table_text
    assert "Page-local" in table_text
    assert "Global" in table_text

    # First finding (programmatically covered) also shows its LLM match details inside its <details>
    first_detail_text = disclosures[0].get_text(" ", strip=True)
    assert "Missing alt text on hero image" in first_detail_text
    assert "Programmatic check caught missing alt" in first_detail_text
    assert "Deterministic HTML check" in first_detail_text
    assert "LLM also flagged missing hero alt" in first_detail_text
    assert "Overlap with programmatic check" in first_detail_text

    # Second finding shows LLM match reason and review notes
    second_detail_text = disclosures[1].get_text(" ", strip=True)
    assert "Ambiguous link text" in second_detail_text
    assert "LLM flagged Click here link" in second_detail_text
    assert "Clear match on Home" in second_detail_text

    # Third finding (unmatched Global) shows its review notes
    third_detail_text = disclosures[2].get_text(" ", strip=True)
    assert "Global vague link text" in third_detail_text
    assert "Global link not reported" in third_detail_text


def test_multi_run_report_renders_spread_role_costs_and_per_run_expandable_matches(
    tmp_path, monkeypatch
):
    """Multi-run (-n 3) report.html shows mean/spread, role costs, runs table, and per-run expandable matches."""
    from bs4 import BeautifulSoup

    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text on hero image",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "1.1.1",
            },
            {
                "Sr. #": "2",
                "element name": "Click here link",
                "Page name": "Home",
                "Issue Title": "Ambiguous link text",
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "2.4.4",
            },
            {
                "Sr. #": "3",
                "element name": "Global nav link",
                "Page name": "Global",
                "Issue Title": "Global vague link",
                "Steps to Reproduce": "Every page",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    llm_run = {"count": 0}

    def fake_model_call(prompt: str, _record: dict, _calls: list) -> str:
        if "Click here" in prompt:
            return json.dumps(
                [
                    {
                        "text": "Click here",
                        "is_clear": False,
                        "reason": "Ambiguous link text",
                        "location_hint": "body",
                        "recommended_fix": "Describe target",
                    },
                    {
                        "text": "Hero",
                        "is_clear": False,
                        "reason": "Missing alt",
                        "location_hint": "header",
                        "recommended_fix": "Add alt",
                    },
                ]
            )
        return _empty_model_response(prompt)

    def fake_matcher_call(payload: dict, _record: dict, _calls: list) -> str:
        candidates = payload["candidate_findings"]
        if payload["source"] == "programmatic":
            alt_ids = [
                c["finding_id"]
                for c in candidates
                if "alt" in c["problem"].lower() or "alt" in c["prompt"].lower()
            ]
            return json.dumps(
                {
                    "decisions": [
                        {
                            "human_finding_id": "human-row-2",
                            "finding_ids": alt_ids[:1],
                            "match_reason": "Programmatic alt rule",
                            "review_notes": "Static HTML check",
                        },
                        {
                            "human_finding_id": "human-row-3",
                            "finding_ids": [],
                            "match_reason": "",
                            "review_notes": "",
                        },
                        {
                            "human_finding_id": "human-row-4",
                            "finding_ids": [],
                            "match_reason": "",
                            "review_notes": "",
                        },
                    ]
                }
            )

        llm_run["count"] += 1
        r = llm_run["count"]
        cand_ids = [c["finding_id"] for c in candidates]
        # Run 1: LLM catches human-row-2 (programmatic overlap) + human-row-3 (non-prog) -> LLM rate 1/2 (50.0%)
        # Run 2: LLM catches human-row-3 + human-row-4 -> LLM rate 2/2 (100.0%)
        # Run 3: LLM catches none -> LLM rate 0/2 (0.0%)
        return json.dumps(
            {
                "decisions": [
                    {
                        "human_finding_id": "human-row-2",
                        "finding_ids": [cand_ids[1]] if r == 1 and len(cand_ids) > 1 else [],
                        "match_reason": "LLM overlap match on run 1" if r == 1 else "",
                        "review_notes": "Programmatic overlap note" if r == 1 else "",
                    },
                    {
                        "human_finding_id": "human-row-3",
                        "finding_ids": [cand_ids[0]] if r in (1, 2) else [],
                        "match_reason": f"LLM caught link in run {r}" if r in (1, 2) else "",
                        "review_notes": f"Link note run {r}" if r in (1, 2) else "Missed link on run 3",
                    },
                    {
                        "human_finding_id": "human-row-4",
                        "finding_ids": [cand_ids[1]] if r == 2 and len(cand_ids) > 1 else [],
                        "match_reason": "LLM caught global link in run 2" if r == 2 else "",
                        "review_notes": "",
                    },
                ]
            }
        )

    _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "-n",
            "3",
            "--max-cost-usd",
            "5.00",
            "--yes",
        ]
    )
    assert exit_code == 0

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    # Headline shows mean + spread for LLM catch rate and LLM cost per run
    headline_text = soup.find("section", attrs={"aria-label": "Headline metrics"}).get_text(
        " ", strip=True
    )
    assert "50.0%" in headline_text
    assert "min 0.0%" in headline_text
    assert "max 100.0%" in headline_text
    assert "SD 50.0%" in headline_text
    assert "LLM Cost / Run" in headline_text
    assert "Series total:" in headline_text

    # Detection rates table has Mean / Min / Max / Std Dev columns
    rates_table = soup.find("table", id="rates-table")
    assert rates_table is not None
    rate_headers = [th.get_text(" ", strip=True) for th in rates_table.find("thead").find_all("th")]
    assert rate_headers == ["Metric", "Mean", "Min", "Max", "Std Dev"]
    rates_text = rates_table.get_text(" ", strip=True)
    assert "LLM (non-programmatic)" in rates_text
    assert "Overall" in rates_text
    assert "Programmatic" in rates_text

    # Runs summary table lists all 3 runs
    runs_table = soup.find("table", id="runs-table")
    assert runs_table is not None
    runs_text = runs_table.get_text(" ", strip=True)
    assert "Run 1" in runs_text
    assert "Run 2" in runs_text
    assert "Run 3" in runs_text

    # Granular findings table shows per-run expandable match reasons & notes
    findings_table = soup.find("table", id="findings-table")
    disclosures = findings_table.find_all("details")
    assert len(disclosures) == 3

    # Finding 1 (programmatically covered) still displays its Run 1 LLM overlap match
    f1_text = disclosures[0].get_text(" ", strip=True)
    assert "Programmatic alt rule" in f1_text
    assert "Static HTML check" in f1_text
    assert "Run 1" in f1_text
    assert "LLM overlap match on run 1" in f1_text
    assert "Programmatic overlap note" in f1_text

    # Finding 2 displays Run 1, Run 2 matches and Run 3 review note
    f2_text = disclosures[1].get_text(" ", strip=True)
    assert "LLM caught link in run 1" in f2_text
    assert "LLM caught link in run 2" in f2_text
    assert "Missed link on run 3" in f2_text

    # Finding 3 (Global) displays Run 2 match
    f3_text = disclosures[2].get_text(" ", strip=True)
    assert "LLM caught global link in run 2" in f3_text


def test_report_html_escapes_untrusted_text_for_xss_safety(tmp_path, monkeypatch):
    """HTML/script payloads in workbook fields, match reasons, and notes are safely escaped."""
    from bs4 import BeautifulSoup

    monkeypatch.chdir(tmp_path)
    url_home = "https://example.org/"
    xss_title = '<script>alert("title-xss")</script> & <b>bold</b>'
    xss_element = '<img src=x onerror="alert(1)">'
    xss_reason = '<script>alert("reason-xss")</script>'
    xss_notes = '"><svg onload=alert(2)>'

    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": xss_element,
                "Page name": "Home",
                "Issue Title": xss_title,
                "Steps to Reproduce": f"Open {url_home}",
                "WCAG Sc": "2.4.4",
            },
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {url_home: HOME_HTML})

    def fake_model_call(prompt: str, _record: dict, _calls: list) -> str:
        if "Click here" in prompt:
            return json.dumps(
                [
                    {
                        "text": "Click here",
                        "is_clear": False,
                        "reason": "Ambiguous link",
                        "location_hint": "body",
                        "recommended_fix": "Fix",
                    }
                ]
            )
        return _empty_model_response(prompt)

    def fake_matcher_call(payload: dict, _record: dict, _calls: list) -> str:
        candidates = payload["candidate_findings"]
        if payload["source"] == "llm" and candidates:
            return json.dumps(
                {
                    "decisions": [
                        {
                            "human_finding_id": "human-row-2",
                            "finding_ids": [candidates[0]["finding_id"]],
                            "match_reason": xss_reason,
                            "review_notes": xss_notes,
                        }
                    ]
                }
            )
        return json.dumps(
            {
                "decisions": [
                    {
                        "human_finding_id": "human-row-2",
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "",
                    }
                ]
            }
        )

    _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    assert (
        main(
            [
                "run",
                "--snapshots",
                str(snapshots_dir),
                "--human-audit",
                str(workbook),
                "--max-cost-usd",
                "1.00",
                "--yes",
            ]
        )
        == 0
    )

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")

    # Raw injected tags must never appear unescaped in HTML
    assert '<script>alert("title-xss")</script>' not in html
    assert '<script>alert("reason-xss")</script>' not in html
    assert '<img src=x onerror="alert(1)">' not in html
    assert "<svg onload=alert(2)>" not in html

    # Only the report's single inline <script> tag exists, and no <img> or <svg> elements were injected
    soup = BeautifulSoup(html, "html.parser")
    assert len(soup.find_all("script")) == 1
    assert soup.find("img") is None
    assert soup.find("svg") is None

    # The escaped text is still faithfully readable in the findings table
    findings_text = soup.find("table", id="findings-table").get_text(" ", strip=True)
    assert 'alert("title-xss")' in findings_text
    assert 'alert("reason-xss")' in findings_text
    assert "<svg onload=alert(2)>" in findings_text


def test_unparseable_model_response_marks_run_incomplete_and_continues_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed model-under-test output marks that run incomplete and continues the series."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")

    home_url = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[home_url],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text",
                "Steps to Reproduce": f"Open {home_url}",
                "actual result": "No alt attribute",
                "expected result": "Descriptive alt attribute",
                "Recommendation for Fix": "Add alt attribute",
                "WCAG Sc": "1.1.1",
            }
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {home_url: HOME_HTML})

    first_prompt_seen = False

    def fake_model_call(prompt: str, _record: dict, _calls: list) -> str:
        nonlocal first_prompt_seen
        if not first_prompt_seen:
            first_prompt_seen = True
            return "this is not valid json at all {{{"
        return _empty_model_response(prompt)

    def fake_matcher_call(_payload: dict, _record: dict, _calls: list) -> str:
        return json.dumps(
            {
                "decisions": [
                    {
                        "human_finding_id": "human-row-2",
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "",
                    }
                ]
            }
        )

    _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "-n",
            "2",
            "--max-cost-usd",
            "1.00",
            "--yes",
        ]
    )
    assert exit_code == 1

    from bs4 import BeautifulSoup

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    runs_table = soup.find("table", id="runs-table")
    body_rows = runs_table.find("tbody").find_all("tr")
    assert len(body_rows) == 2
    assert "Incomplete" in body_rows[0].get_text(" ", strip=True)
    assert "Unparseable model response" in body_rows[0].get_text(" ", strip=True)
    assert "Complete" in body_rows[1].get_text(" ", strip=True)


def test_multi_run_zero_completed_runs_renders_na_for_programmatic_stdev(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When 0 runs complete in a multi-run series, Programmatic Std Dev renders N/A."""
    from bs4 import BeautifulSoup

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")

    home_url = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[home_url],
        defect_rows=[
            {
                "Sr. #": "1",
                "element name": "Hero image",
                "Page name": "Home",
                "Issue Title": "Missing alt text",
                "Steps to Reproduce": f"Open {home_url}",
                "actual result": "No alt attribute",
                "expected result": "Descriptive alt attribute",
                "Recommendation for Fix": "Add alt attribute",
                "WCAG Sc": "1.1.1",
            }
        ],
    )
    snapshots_dir = _write_snapshots(tmp_path / "snapshots", {home_url: HOME_HTML})

    def fake_model_call(_prompt: str, _record: dict, _calls: list) -> str:
        return "not valid json"

    def fake_matcher_call(_payload: dict, _record: dict, _calls: list) -> str:
        return json.dumps(
            {
                "decisions": [
                    {
                        "human_finding_id": "human-row-2",
                        "finding_ids": [],
                        "match_reason": "",
                        "review_notes": "",
                    }
                ]
            }
        )

    _fake_providers(
        monkeypatch,
        on_model_call=fake_model_call,
        on_matcher_call=fake_matcher_call,
    )

    exit_code = main(
        [
            "run",
            "--snapshots",
            str(snapshots_dir),
            "--human-audit",
            str(workbook),
            "-n",
            "2",
            "--max-cost-usd",
            "1.00",
            "--yes",
        ]
    )
    assert exit_code == 1

    eval_dirs = list((tmp_path / ".model-evaluation").iterdir())
    html = (eval_dirs[0] / "report.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    rates_table = soup.find("table", id="rates-table")
    prog_row = next(
        tr for tr in rates_table.find_all("tr") if tr.find("th", string="Programmatic")
    )
    cells = [td.get_text(strip=True) for td in prog_row.find_all("td")]
    assert cells == ["N/A", "N/A", "N/A", "N/A"]








