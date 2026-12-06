"""End-to-end tests for visionaid-evaluate capture and human audit parsing."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest
import requests

from vision_aid.evaluation.cli import DEFAULT_HUMAN_AUDIT, main
from vision_aid.evaluation.human_audit import import_all_human_findings
from vision_aid.evaluation.snapshots import load_snapshots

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
    "Type of Change",
    "comment",
]


def _write_workbook(
    path: Path,
    *,
    urls: list[str] | None = None,
    defect_headers: list[str] | None = None,
    defect_rows: list[dict[str, str]] | None = None,
    include_url_sheet: bool = True,
    include_defect_sheet: bool = True,
) -> Path:
    """Create a fixture Excel audit workbook for testing."""
    workbook = openpyxl.Workbook()
    default_sheet = workbook.active
    workbook.remove(default_sheet)

    if include_url_sheet:
        url_sheet = workbook.create_sheet("URL list")
        url_sheet.append(["Page", "URL"])
        for index, url in enumerate(urls or [], start=1):
            url_sheet.append([f"Page {index}", url])

    if include_defect_sheet:
        defect_sheet = workbook.create_sheet("Defect report")
        headers = defect_headers if defect_headers is not None else DEFAULT_DEFECT_HEADERS
        defect_sheet.append(headers)
        for row in defect_rows or []:
            defect_sheet.append([row.get(header, "") for header in headers])

    workbook.save(path)
    workbook.close()
    return path


def _fake_http(monkeypatch, pages: dict[str, bytes]):
    """Replace requests.get with a fake returning canned HTML bytes."""
    fetched: list[str] = []

    def fake_get(url: str, **kwargs):
        fetched.append(url)
        if url not in pages:
            raise requests.HTTPError(f"404 Not Found for {url}")
        content = pages[url]

        def raise_for_status():
            return None

        return SimpleNamespace(
            status_code=200,
            content=content,
            text=content.decode("utf-8", errors="replace"),
            raise_for_status=raise_for_status,
        )

    monkeypatch.setattr(requests, "get", fake_get)
    return fetched


def test_capture_cli_downloads_pages_in_order_and_writes_snapshots_json(tmp_path, monkeypatch):
    """Capture downloads each listed URL in order into a fresh output directory."""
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
                "Issue Title": "Missing alt text",
                "Steps to Reproduce": f"Open {url_home} and inspect the hero image.",
                "actual result": "No alt attribute",
                "expected result": "Descriptive alt attribute",
                "Recommendation for Fix": "Add alt text",
                "WCAG Sc": "1.1.1 Non-text Content",
            },
            {
                "Sr. #": "2",
                "element name": "Contact heading",
                "Page name": "About",
                "Issue Title": "Skipped heading level",
                "Steps to Reproduce": f"Navigate to {url_about}.",
                "actual result": "Jumps from h1 to h3",
                "expected result": "Sequential heading levels",
                "Recommendation for Fix": "Use h2",
                "WCAG Sc": "1.3.1 Info and Relationships",
            },
        ],
    )
    fetched = _fake_http(
        monkeypatch,
        {
            url_home: b"<html><body><h1>Home</h1></body></html>",
            url_about: b"<html><body><h1>About</h1></body></html>",
        },
    )
    output_dir = tmp_path / "snapshots"

    exit_code = main(
        ["capture", "--human-audit", str(workbook), "--output-dir", str(output_dir)]
    )

    assert exit_code == 0
    assert fetched == [url_home, url_about]
    assert (output_dir / "page-001.html").read_bytes() == b"<html><body><h1>Home</h1></body></html>"
    assert (output_dir / "page-002.html").read_bytes() == b"<html><body><h1>About</h1></body></html>"

    manifest = json.loads((output_dir / "snapshots.json").read_text(encoding="utf-8"))
    assert manifest == {
        "human_audit_filename": "audit.xlsx",
        "snapshots": [
            {"source_url": url_home, "html": "page-001.html"},
            {"source_url": url_about, "html": "page-002.html"},
        ],
    }
    assert load_snapshots(output_dir) == {
        url_home: (output_dir / "page-001.html").resolve(),
        url_about: (output_dir / "page-002.html").resolve(),
    }
    assert load_snapshots(output_dir / "snapshots.json") == load_snapshots(output_dir)


def test_capture_fails_cleanly_when_output_dir_already_exists(tmp_path, monkeypatch, capsys):
    """Capture refuses to overwrite an existing output directory and makes no HTTP calls."""
    url_home = "https://example.org/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_home],
        defect_rows=[
            {
                "element name": "Logo",
                "Page name": "Home",
                "Issue Title": "Missing alt",
                "Steps to Reproduce": f"Visit {url_home}",
                "WCAG Sc": "1.1.1",
            }
        ],
    )
    fetched = _fake_http(monkeypatch, {url_home: b"<html></html>"})
    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()
    sentinel = existing_dir / "keep.txt"
    sentinel.write_text("preserve me", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        main(["capture", "--human-audit", str(workbook), "--output-dir", str(existing_dir)])

    assert exc_info.value.code != 0
    assert "already exists" in capsys.readouterr().err
    assert fetched == []
    assert sentinel.read_text(encoding="utf-8") == "preserve me"


def test_capture_defaults_human_audit_to_pristine_workbook_in_repo_root(tmp_path, capsys):
    """Omitting --human-audit defaults to the private Pristine workbook in the repo root."""
    assert DEFAULT_HUMAN_AUDIT.name == "Pristine Accessibility Defect Report.xlsx"
    assert DEFAULT_HUMAN_AUDIT.parent == Path(__file__).resolve().parents[1]

    if not DEFAULT_HUMAN_AUDIT.exists():
        with pytest.raises(SystemExit) as exc_info:
            main(["capture", "--output-dir", str(tmp_path / "out")])
        assert exc_info.value.code != 0
        assert "Pristine Accessibility Defect Report.xlsx" in capsys.readouterr().err


def test_workbook_parsing_ignores_column_order_and_assigns_global_findings(tmp_path, monkeypatch):
    """Defect report columns are looked up by header name and Global findings apply to every page."""
    url_home = "https://example.org/"
    url_contact = "https://example.org/contact/"
    shuffled_headers = [
        "Extra Notes",
        "WCAG Sc",
        "Issue Title",
        "Recommendation for Fix",
        "Steps to Reproduce",
        "expected result",
        "Page name",
        "actual result",
        "element name",
    ]
    workbook = _write_workbook(
        tmp_path / "shuffled.xlsx",
        urls=[url_home, url_contact],
        defect_headers=shuffled_headers,
        defect_rows=[
            {
                "Extra Notes": "extra",
                "element name": "Skip link",
                "Page name": "Global",
                "Issue Title": "Missing skip to content link",
                "Steps to Reproduce": "Press Tab on any page.",
                "actual result": "Focus goes straight to nav",
                "expected result": "Skip link receives focus first",
                "Recommendation for Fix": "Add a skip link",
                "WCAG Sc": "2.4.1 Bypass Blocks (2.4.1)",
            },
            {
                "element name": "Email input",
                "Page name": "Contact",
                "Issue Title": "Unlabeled email field",
                "Steps to Reproduce": "Open https://example.org/Contact/ and inspect the form.",
                "actual result": "Placeholder only",
                "expected result": "Programmatic label",
                "Recommendation for Fix": "Associate a <label>",
                "WCAG Sc": "1.3.1, 3.3.2",
            },
        ],
    )
    _fake_http(
        monkeypatch,
        {
            url_home: b"<html><body>Home</body></html>",
            url_contact: b"<html><body>Contact</body></html>",
        },
    )
    out_dir = tmp_path / "snaps"

    assert main(["capture", "--human-audit", str(workbook), "--output-dir", str(out_dir)]) == 0

    audits = import_all_human_findings(workbook)
    assert list(audits.keys()) == [url_home, url_contact]

    home_findings = audits[url_home].human_findings
    contact_findings = audits[url_contact].human_findings

    assert len(home_findings) == 1
    assert home_findings[0].page_scope == "global"
    assert home_findings[0].problem == "Missing skip to content link"
    assert home_findings[0].wcag_evidence == ("2.4.1",)
    assert home_findings[0].raw_evidence["Extra Notes"] == "extra"

    assert len(contact_findings) == 2
    assert contact_findings[0] == home_findings[0]
    assert contact_findings[1].page_scope == "page"
    assert contact_findings[1].problem == "Unlabeled email field"
    assert contact_findings[1].wcag_evidence == ("1.3.1", "3.3.2")


@pytest.mark.parametrize(
    ("kwargs", "expected_error"),
    [
        (
            {
                "include_defect_sheet": False,
                "urls": ["https://example.org/"],
            },
            "Defect report",
        ),
        (
            {
                "include_url_sheet": False,
                "defect_rows": [
                    {
                        "element name": "Logo",
                        "Page name": "Global",
                        "Issue Title": "Missing alt",
                        "Steps to Reproduce": "Any page",
                        "WCAG Sc": "1.1.1",
                    }
                ],
            },
            "URL list",
        ),
        (
            {
                "urls": ["https://example.org/", "https://example.org/"],
                "defect_rows": [
                    {
                        "element name": "Logo",
                        "Page name": "Global",
                        "Issue Title": "Missing alt",
                        "Steps to Reproduce": "Any page",
                        "WCAG Sc": "1.1.1",
                    }
                ],
            },
            "duplicate",
        ),
        (
            {
                "urls": ["https://example.org/"],
                "defect_headers": [h for h in DEFAULT_DEFECT_HEADERS if h != "Steps to Reproduce"],
                "defect_rows": [
                    {
                        "element name": "Logo",
                        "Page name": "Global",
                        "Issue Title": "Missing alt",
                        "WCAG Sc": "1.1.1",
                    }
                ],
            },
            "missing required columns",
        ),
        (
            {
                "urls": ["https://example.org/"],
                "defect_rows": [
                    {
                        "element name": "Logo",
                        "Page name": "Home",
                        "Issue Title": "   ",
                        "Steps to Reproduce": "Open https://example.org/",
                        "WCAG Sc": "1.1.1",
                    }
                ],
            },
            "no Issue Title",
        ),
        (
            {
                "urls": ["https://example.org/", "https://example.org/about/"],
                "defect_rows": [
                    {
                        "element name": "Logo",
                        "Page name": "Home",
                        "Issue Title": "Missing alt",
                        "Steps to Reproduce": "Visit https://example.org/ and https://example.org/about/",
                        "WCAG Sc": "1.1.1",
                    }
                ],
            },
            "exactly one listed target URL",
        ),
        (
            {
                "urls": ["https://example.org/"],
                "defect_rows": [
                    {
                        "element name": "Logo",
                        "Page name": "Home",
                        "Issue Title": "Missing alt",
                        "Steps to Reproduce": "No URL mentioned here.",
                        "WCAG Sc": "1.1.1",
                    }
                ],
            },
            "exactly one listed target URL",
        ),
    ],
)
def test_capture_rejects_malformed_workbooks_before_downloading(
    tmp_path, monkeypatch, capsys, kwargs, expected_error
):
    """Malformed workbooks fail cleanly without creating snapshots or making HTTP requests."""
    workbook = _write_workbook(tmp_path / "bad.xlsx", **kwargs)
    fetched = _fake_http(monkeypatch, {"https://example.org/": b"<html></html>"})
    out_dir = tmp_path / "out"

    with pytest.raises(SystemExit) as exc_info:
        main(["capture", "--human-audit", str(workbook), "--output-dir", str(out_dir)])

    assert exc_info.value.code != 0
    assert expected_error in capsys.readouterr().err
    assert fetched == []
    assert not out_dir.exists()


def test_capture_omits_snapshots_json_when_http_download_fails(tmp_path, monkeypatch, capsys):
    """If any page download fails, capture exits non-zero and does not write snapshots.json."""
    url_ok = "https://example.org/"
    url_fail = "https://example.org/missing/"
    workbook = _write_workbook(
        tmp_path / "audit.xlsx",
        urls=[url_ok, url_fail],
        defect_rows=[
            {
                "element name": "Nav",
                "Page name": "Global",
                "Issue Title": "Low contrast",
                "Steps to Reproduce": "Check nav on every page.",
                "WCAG Sc": "1.4.3",
            }
        ],
    )
    _fake_http(monkeypatch, {url_ok: b"<html>OK</html>"})
    out_dir = tmp_path / "out"

    with pytest.raises(SystemExit) as exc_info:
        main(["capture", "--human-audit", str(workbook), "--output-dir", str(out_dir)])

    assert exc_info.value.code != 0
    assert "404 Not Found" in capsys.readouterr().err
    assert not (out_dir / "snapshots.json").exists()
