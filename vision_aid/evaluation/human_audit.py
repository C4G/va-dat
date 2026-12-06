"""Read human findings from the audit workbook and assign them to pages."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import openpyxl

from vision_aid.evaluation.schemas import HumanAudit, HumanFinding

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


def list_audit_urls(path: Path) -> tuple[str, ...]:
    """Read target URLs in order from the workbook's URL list tab."""
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if URL_LIST_SHEET not in workbook.sheetnames:
            raise ValueError(
                f"Human audit workbook is missing required '{URL_LIST_SHEET}' tab"
            )
        sheet = workbook[URL_LIST_SHEET]
        rows = sheet.iter_rows(values_only=True)
        header_row = next(rows, None)
        if header_row is None:
            raise ValueError("Human audit URL list has no header row")
        headers = tuple(str(value or "").strip() for value in header_row)
        if "URL" not in headers:
            raise ValueError("Human audit URL list has no URL column")
        index = headers.index("URL")
        urls = tuple(
            str(row[index]).strip()
            for row in rows
            if len(row) > index and row[index] is not None and str(row[index]).strip()
        )
    finally:
        workbook.close()
    if not urls:
        raise ValueError("Human audit URL list has no target URLs")
    if len(urls) != len(set(urls)):
        raise ValueError("Human audit URL list contains duplicate target URLs")
    return urls


def _source_findings(path: Path) -> tuple[HumanFinding, ...]:
    """Read every Defect report row using header-name lookup."""
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if DEFECT_SHEET not in workbook.sheetnames:
            raise ValueError(
                f"Human audit workbook is missing required '{DEFECT_SHEET}' tab"
            )
        sheet = workbook[DEFECT_SHEET]
        rows = sheet.iter_rows(values_only=True)
        header_row = next(rows, None)
        if header_row is None:
            raise ValueError("Human audit Defect report has no header row")
        headers = tuple(str(value or "").strip() for value in header_row)
        missing = [
            header for header in REQUIRED_DEFECT_HEADERS if header not in headers
        ]
        if missing:
            raise ValueError(
                "Human audit Defect report is missing required columns: "
                + ", ".join(missing)
            )
        human_findings: list[HumanFinding] = []
        for number, values in enumerate(rows, start=2):
            if all(value is None or not str(value).strip() for value in values):
                continue
            raw = {
                header: "" if value is None else str(value)
                for header, value in zip(headers, values, strict=False)
                if header
            }
            if not raw["Issue Title"].strip():
                raise ValueError(f"Defect report row {number} has no Issue Title")
            scope = raw["Page name"].strip().casefold()
            page_scope: Literal["home", "global", "page"] = (
                scope if scope in HOMEPAGE_SCOPES else "page"
            )
            human_findings.append(
                HumanFinding(
                    human_finding_id=f"human-row-{number}",
                    source_sheet=DEFECT_SHEET,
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
        workbook.close()
    return tuple(human_findings)


def import_all_human_findings(path: Path) -> dict[str, HumanAudit]:
    """Assign each finding to its page by URL; Global findings go on every page."""
    urls = list_audit_urls(path)
    findings = _source_findings(path)
    if not findings:
        raise ValueError("Human audit has no human findings")
    by_page: dict[str, list[HumanFinding]] = {url: [] for url in urls}
    for finding in findings:
        if finding.page_scope == "global":
            for page_findings in by_page.values():
                page_findings.append(finding)
            continue
        steps = finding.raw_evidence["Steps to Reproduce"]
        reproduced = {
            match.rstrip(".,;:)]}")
            for match in re.findall(r'https?://[^\s<>"\']+', steps)
        }
        assigned: set[str] = set()
        for url in reproduced:
            if url in by_page:
                assigned.add(url)
                continue
            parsed = urlsplit(url)
            # Known alias in the Pristine audit workbook.
            if parsed.path == "/Contact/":
                url = parsed._replace(path="/contact/").geturl()
            if url in by_page:
                assigned.add(url)
        if len(assigned) != 1:
            raise ValueError(
                f"Defect report row {finding.source_row} must map to exactly "
                "one listed target URL in Steps to Reproduce"
            )
        by_page[assigned.pop()].append(finding)
    return {
        url: HumanAudit(path.name, url, tuple(page_findings))
        for url, page_findings in by_page.items()
    }
