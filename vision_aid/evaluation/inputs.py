"""Human audit Excel parsing and HTML snapshot capture/loading."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import openpyxl
import requests


@dataclass(frozen=True)
class HumanFinding:
    """One accessibility finding imported from the human audit."""

    human_finding_id: str
    source_row: int
    page_scope: Literal["home", "global", "page"]
    source_element: str
    problem: str
    raw_evidence: dict[str, str]
    wcag_evidence: tuple[str, ...]

DEFECT_SHEET = "Defect report"
URL_LIST_SHEET = "URL list"
HOMEPAGE_SCOPES: set[Literal["home", "global"]] = {"home", "global"}
REQUIRED_DEFECT_HEADERS = (
    "element name",
    "Page name",
    "Issue Title",
    "Steps to Reproduce",
    "actual result",
    "expected result",
    "Recommendation for Fix",
    "WCAG Sc",
)
DEFAULT_TIMEOUT_SECONDS = 30
SNAPSHOTS_FILENAME = "snapshots.json"


def _read_sheet_rows(excel: openpyxl.Workbook, name: str):
    """Return `(headers, row_iter)` for a required Excel tab."""
    if name not in excel.sheetnames:
        raise ValueError(f"Human audit is missing required '{name}' tab")
    rows = excel[name].iter_rows(values_only=True)
    header_row = next(rows, None)
    if header_row is None:
        raise ValueError(f"Human audit {name} has no header row")
    return tuple(str(value or "").strip() for value in header_row), rows


def load_human_findings(path: Path) -> dict[str, tuple[HumanFinding, ...]]:
    """Read URLs and Defect report rows in one Excel file open, grouped by page URL."""
    excel = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        url_headers, url_rows = _read_sheet_rows(excel, URL_LIST_SHEET)
        if "URL" not in url_headers:
            raise ValueError("Human audit URL list has no URL column")
        url_col = url_headers.index("URL")
        urls = tuple(
            str(row[url_col]).strip()
            for row in url_rows
            if len(row) > url_col
            and row[url_col] is not None
            and str(row[url_col]).strip()
        )
        if not urls:
            raise ValueError("Human audit URL list has no target URLs")
        if len(urls) != len(set(urls)):
            raise ValueError("Human audit URL list contains duplicate target URLs")

        defect_headers, defect_rows = _read_sheet_rows(excel, DEFECT_SHEET)
        missing = [h for h in REQUIRED_DEFECT_HEADERS if h not in defect_headers]
        if missing:
            raise ValueError(
                "Human audit Defect report is missing required columns: "
                + ", ".join(missing)
            )

        findings: list[HumanFinding] = []
        for number, values in enumerate(defect_rows, start=2):
            if all(value is None or not str(value).strip() for value in values):
                continue
            raw = {
                header: "" if value is None else str(value)
                for header, value in zip(defect_headers, values, strict=False)
                if header
            }
            if not raw["Issue Title"].strip():
                raise ValueError(f"Defect report row {number} has no Issue Title")
            scope = raw["Page name"].strip().casefold()
            page_scope: Literal["home", "global", "page"] = (
                scope if scope in HOMEPAGE_SCOPES else "page"
            )
            findings.append(
                HumanFinding(
                    human_finding_id=f"human-row-{number}",
                    source_row=number,
                    page_scope=page_scope,
                    source_element=raw["element name"],
                    problem=raw["Issue Title"],
                    raw_evidence=raw,
                    wcag_evidence=tuple(
                        dict.fromkeys(re.findall(r"\b\d+\.\d+\.\d+\b", raw["WCAG Sc"]))
                    ),
                )
            )
    finally:
        excel.close()

    if not findings:
        raise ValueError("Human audit has no human findings")

    by_page: dict[str, list[HumanFinding]] = {url: [] for url in urls}
    for finding in findings:
        if finding.page_scope == "global":
            for page_findings in by_page.values():
                page_findings.append(finding)
            continue
        reproduced = {
            match.rstrip(".,;:)]}")
            for match in re.findall(
                r'https?://[^\s<>"\']+', finding.raw_evidence["Steps to Reproduce"]
            )
        }
        assigned: set[str] = set()
        for url in reproduced:
            if url not in by_page:
                parsed = urlsplit(url)
                if parsed.fragment:
                    url = parsed._replace(fragment="").geturl()
                if url not in by_page and parsed.path == "/Contact/":
                    url = parsed._replace(path="/contact/", fragment="").geturl()
            if url in by_page:
                assigned.add(url)
        if len(assigned) != 1:
            raise ValueError(
                f"Defect report row {finding.source_row} must map to exactly "
                "one listed target URL in Steps to Reproduce"
            )
        by_page[assigned.pop()].append(finding)
    return {url: tuple(page_findings) for url, page_findings in by_page.items()}


def capture_snapshots(
    human_audit: Path,
    output_dir: Path,
    *,
    urls: tuple[str, ...] | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> Path:
    """Download each page listed in the audit into a fresh snapshot directory."""
    if output_dir.exists():
        raise FileExistsError(f"Output directory already exists: {output_dir}")
    target_urls = urls if urls is not None else tuple(load_human_findings(human_audit))
    output_dir.mkdir(parents=True, exist_ok=False)
    snapshots = []
    for number, source_url in enumerate(target_urls, start=1):
        response = requests.get(source_url, allow_redirects=True, timeout=timeout)
        response.raise_for_status()
        html_filename = f"page-{number:03d}.html"
        (output_dir / html_filename).write_bytes(response.content)
        snapshots.append({"source_url": source_url, "html": html_filename})
    manifest_path = output_dir / SNAPSHOTS_FILENAME
    manifest_path.write_text(
        json.dumps(
            {"human_audit_filename": human_audit.name, "snapshots": snapshots},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest_path


def load_snapshots(snapshots_path: Path) -> dict[str, Path]:
    """Load a snapshots folder or snapshots.json file into a URL -> HTML path map."""
    manifest_path = (
        snapshots_path / SNAPSHOTS_FILENAME
        if snapshots_path.is_dir()
        else snapshots_path
    )
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("snapshots"), list):
        raise TypeError("Snapshot manifest must contain a 'snapshots' list")
    directory = manifest_path.parent.resolve()
    result: dict[str, Path] = {}
    for entry in data["snapshots"]:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("source_url"), str)
            or not isinstance(entry.get("html"), str)
        ):
            raise TypeError(
                "Each snapshot entry must contain string 'source_url' and 'html' fields"
            )
        source_url = entry["source_url"]
        if source_url in result:
            raise ValueError(f"Snapshot manifest contains duplicate URL: {source_url}")
        rel_html = Path(entry["html"])
        html_path = (directory / rel_html).resolve()
        if rel_html.is_absolute() or not html_path.is_relative_to(directory):
            raise ValueError(
                f"Snapshot HTML path escapes snapshot directory: {entry['html']}"
            )
        if not html_path.is_file():
            raise ValueError(f"Snapshot HTML file does not exist: {html_path}")
        result[source_url] = html_path
    if not result:
        raise ValueError("Snapshot manifest contains no snapshots")
    return result
