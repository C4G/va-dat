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
                text = "[]"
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
        return "[]"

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
        return "[]"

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
        return "[]"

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

