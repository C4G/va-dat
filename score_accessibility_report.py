#!/usr/bin/env python3
"""Score a CSV accessibility report against an annotated XLSX report.

The annotated workbook is treated as the reference report. Findings are matched
by their CSS selector. Repeated findings for an element are deduplicated by WCAG
identifier when one is present, otherwise by selector alone.
"""

from __future__ import annotations

import argparse
import csv
import html
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable
from urllib.parse import urldefrag

import requests
from bs4 import BeautifulSoup, Tag
from openpyxl import load_workbook


SELECTOR_HEADERS = ("element_path", "element path", "selector", "css selector")
WCAG_HEADERS = ("wcag_sc", "wcag sc", "wcag", "wcag identifier", "success criterion")
TITLE_HEADERS = ("issue_title", "issue title", "defect", "finding")
PAGE_HEADERS = ("page_title", "page title", "page name", "web page name")
URL_HEADERS = ("url", "page url", "web page url", "steps to reproduce")
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def normalize_header(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def normalize_selector(value: object) -> str:
    """Normalize insignificant CSS whitespace without changing the selector."""
    selector = " ".join(str(value or "").strip().split())
    return re.sub(r"\s*([>+~])\s*", r" \1 ", selector).strip()


def normalize_wcag(value: object) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    # Excel may expose a numeric-looking value as 1.3; preserve textual values.
    identifiers = re.findall(r"(?<!\d)\d+(?:\.\d+){1,3}(?!\d)", value)
    return ", ".join(dict.fromkeys(identifiers)) if identifiers else value.casefold()


def first_value(row: dict[str, object], aliases: Iterable[str]) -> str:
    normalized = {normalize_header(key): value for key, value in row.items()}
    for alias in aliases:
        value = normalized.get(normalize_header(alias))
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


@dataclass(frozen=True)
class Finding:
    selector: str
    wcag: str
    title: str
    source_row: int
    page: str = ""
    url: str = ""
    identity: str = ""
    resolution: str = "not attempted"

    @property
    def key(self) -> tuple[str, str]:
        return self.identity or self.selector, self.wcag


def normalize_url(value: str) -> str:
    match = URL_RE.search(value or "")
    if not match:
        return ""
    url = match.group(0).rstrip(".,);]")
    return urldefrag(url)[0]


def finding_from_row(
    row: dict[str, object], row_number: int, page_urls: dict[str, str] | None = None
) -> Finding | None:
    selector = normalize_selector(first_value(row, SELECTOR_HEADERS))
    if not selector:
        return None
    page = first_value(row, PAGE_HEADERS)
    url = normalize_url(first_value(row, URL_HEADERS))
    if not url and page_urls:
        url = url_for_page(page, page_urls)
    return Finding(
        selector=selector,
        wcag=normalize_wcag(first_value(row, WCAG_HEADERS)),
        title=first_value(row, TITLE_HEADERS),
        source_row=row_number,
        page=page,
        url=url,
    )


def normalized_page(value: str) -> str:
    return normalize_header(value).replace("global", "").strip()


def url_for_page(page: str, page_urls: dict[str, str]) -> str:
    wanted = normalized_page(page)
    if not wanted:
        return ""
    exact = page_urls.get(wanted)
    if exact:
        return exact
    candidates = [
        (name, url) for name, url in page_urls.items()
        if name and (wanted.startswith(name) or name.startswith(wanted))
    ]
    return max(candidates, key=lambda item: len(item[0]))[1] if candidates else ""


def read_csv_findings(
    path: Path, page_urls: dict[str, str] | None = None
) -> tuple[list[Finding], int]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"{path} does not contain a header row")
        findings = [
            finding
            for row_number, row in enumerate(reader, start=2)
            if (finding := finding_from_row(row, row_number, page_urls)) is not None
        ]
        return findings, reader.line_num - 1


def locate_xlsx_table(workbook) -> tuple[object, int, list[str]]:
    aliases = {normalize_header(value) for value in SELECTOR_HEADERS}
    for sheet in workbook.worksheets:
        for row_number in range(1, min(sheet.max_row, 50) + 1):
            headers = [normalize_header(cell.value) for cell in sheet[row_number]]
            if aliases.intersection(headers):
                return sheet, row_number, headers
    raise ValueError(
        "Could not find a workbook table with an element_path, selector, or CSS selector column"
    )


def workbook_page_urls(workbook) -> dict[str, str]:
    result: dict[str, str] = {}
    for sheet in workbook.worksheets:
        for row_number in range(1, min(sheet.max_row, 50) + 1):
            headers = [normalize_header(cell.value) for cell in sheet[row_number]]
            if "url" not in headers:
                continue
            url_column = headers.index("url")
            page_column = next(
                (headers.index(name) for name in ("web page name", "page name", "page title") if name in headers),
                None,
            )
            if page_column is None:
                continue
            for values in sheet.iter_rows(min_row=row_number + 1, values_only=True):
                if url_column >= len(values) or page_column >= len(values):
                    continue
                url = normalize_url(str(values[url_column] or ""))
                page = normalized_page(str(values[page_column] or ""))
                if page and url:
                    result[page] = url
            break
    return result


def read_xlsx_findings(path: Path) -> tuple[list[Finding], str, int, dict[str, str]]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        page_urls = workbook_page_urls(workbook)
        sheet, header_row, headers = locate_xlsx_table(workbook)
        findings: list[Finding] = []
        populated_rows = 0
        for row_number, values in enumerate(
            sheet.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1
        ):
            if not any(value is not None and str(value).strip() for value in values):
                continue
            populated_rows += 1
            row = dict(zip(headers, values))
            finding = finding_from_row(row, row_number, page_urls)
            if finding is not None:
                findings.append(finding)
        return findings, sheet.title, populated_rows, page_urls
    finally:
        workbook.close()


def deduplicate(findings: Iterable[Finding]) -> list[Finding]:
    """Keep one selector/WCAG finding, or one selector when WCAG is absent."""
    unique: dict[tuple[str, str], Finding] = {}
    for finding in findings:
        unique.setdefault(finding.key, finding)
    return list(unique.values())


def dom_identity(element: Tag, url: str) -> str:
    """Return a page-scoped, deterministic path for an already resolved node."""
    parts: list[str] = []
    current: Tag | None = element
    while current is not None and current.name != "[document]":
        parent = current.parent if isinstance(current.parent, Tag) else None
        if parent is None:
            parts.append(current.name)
            break
        siblings = parent.find_all(current.name, recursive=False)
        position = siblings.index(current) + 1
        parts.append(f"{current.name}:nth-of-type({position})")
        current = parent
    return f"{url}::{' > '.join(reversed(parts))}"


def resolve_findings(
    findings: Iterable[Finding], soups: dict[str, BeautifulSoup | Exception]
) -> list[Finding]:
    resolved: list[Finding] = []
    for finding in findings:
        if not finding.url:
            resolved.append(replace(finding, resolution="no page URL"))
            continue
        document = soups.get(finding.url)
        if isinstance(document, Exception) or document is None:
            resolved.append(replace(finding, resolution="page fetch failed"))
            continue
        try:
            matches = document.select(finding.selector)
        except Exception:
            resolved.append(replace(finding, resolution="invalid selector"))
            continue
        if len(matches) == 1:
            resolved.append(replace(
                finding,
                identity=dom_identity(matches[0], finding.url),
                resolution="unique",
            ))
        elif not matches:
            resolved.append(replace(finding, resolution="no element"))
        else:
            resolved.append(replace(finding, resolution=f"ambiguous ({len(matches)} elements)"))
    return resolved


def fetch_pages(
    findings: Iterable[Finding], timeout: float, user_agent: str
) -> dict[str, BeautifulSoup | Exception]:
    session = requests.Session()
    session.headers["User-Agent"] = user_agent
    cache: dict[str, BeautifulSoup | Exception] = {}
    for url in dict.fromkeys(item.url for item in findings if item.url):
        try:
            response = session.get(url, timeout=timeout)
            response.raise_for_status()
            cache[url] = BeautifulSoup(response.content, "lxml")
        except requests.RequestException as error:
            cache[url] = error
            print(f"warning: could not fetch {url}: {error}", file=sys.stderr)
    return cache


def wcag_compatible(expected: Finding, detected: Finding) -> bool:
    return not expected.wcag or not detected.wcag or expected.wcag == detected.wcag


def same_element(expected: Finding, detected: Finding) -> bool:
    if expected.identity and detected.identity:
        return expected.identity == detected.identity
    if expected.url and detected.url and expected.url != detected.url:
        return False
    return expected.selector == detected.selector


def score(expected: list[Finding], detected: list[Finding]) -> tuple[list[Finding], list[Finding], list[Finding]]:
    matched: list[Finding] = []
    missed: list[Finding] = []
    used_detected: set[Finding] = set()
    for finding in expected:
        candidates = [
            candidate
            for candidate in detected
            if same_element(finding, candidate) and wcag_compatible(finding, candidate)
        ]
        if candidates:
            matched.append(finding)
            used_detected.update(candidates)
        else:
            missed.append(finding)
    extras = [finding for finding in detected if finding not in used_detected]
    return matched, missed, extras


def e(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def finding_rows(findings: Iterable[Finding], status: str) -> str:
    return "\n".join(
        f"<tr><td><span class=\"status {e(status.lower())}\">{e(status)}</span></td>"
        f"<td><code>{e(item.selector)}</code></td><td>{e(item.page or '—')}</td>"
        f"<td>{e(item.resolution)}</td><td>{e(item.wcag or '—')}</td>"
        f"<td>{e(item.title or '—')}</td><td>{item.source_row}</td></tr>"
        for item in findings
    )


def build_html(
    csv_path: Path,
    xlsx_path: Path,
    sheet_name: str,
    expected: list[Finding],
    detected: list[Finding],
    matched: list[Finding],
    missed: list[Finding],
    extras: list[Finding],
    csv_rows: int,
    xlsx_rows: int,
) -> str:
    total = len(expected)
    percent = (len(matched) / total * 100) if total else 0.0
    matched_detected = len(detected) - len(extras)
    precision = matched_detected / len(detected) * 100 if detected else 0.0
    details = finding_rows(matched, "Found") + finding_rows(missed, "Missed")
    extra_rows = finding_rows(extras, "Extra") or '<tr><td colspan="7">None</td></tr>'
    resolved_count = sum(bool(item.identity) for item in expected + detected)
    resolution_total = len(expected) + len(detected)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Accessibility defect score</title>
<style>
:root{{--ink:#172033;--muted:#667085;--line:#dfe3eb;--paper:#fff;--bg:#f4f6fa;--green:#087443;--red:#b42318;--amber:#9a6700}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}}
main{{max-width:1200px;margin:32px auto;padding:0 20px}} h1{{margin-bottom:4px}} .meta{{color:var(--muted);margin-top:0}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:24px 0}}
.card,section{{background:var(--paper);border:1px solid var(--line);border-radius:10px;padding:18px}} .value{{font-size:28px;font-weight:750}}
.label{{color:var(--muted)}} section{{margin:16px 0;overflow:auto}} table{{width:100%;border-collapse:collapse}}
th,td{{padding:10px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}} th{{white-space:nowrap}}
code{{white-space:normal;overflow-wrap:anywhere}} .status{{font-weight:650}} .found{{color:var(--green)}} .missed{{color:var(--red)}} .extra{{color:var(--amber)}}
</style></head><body><main>
<h1>Accessibility defect score</h1>
<p class="meta">Detected: {e(csv_path.name)} ({csv_rows} data rows) · Reference: {e(xlsx_path.name)}, sheet “{e(sheet_name)}” ({xlsx_rows} data rows)</p>
<div class="cards">
 <div class="card"><div class="value">{percent:.1f}%</div><div class="label">Defects found</div></div>
 <div class="card"><div class="value">{len(matched)} / {total}</div><div class="label">Matched reference defects</div></div>
 <div class="card"><div class="value">{len(missed)}</div><div class="label">Missed defects</div></div>
 <div class="card"><div class="value">{len(extras)}</div><div class="label">Unmatched CSV findings</div></div>
 <div class="card"><div class="value">{precision:.1f}%</div><div class="label">Selector precision</div></div>
 <div class="card"><div class="value">{resolved_count} / {resolution_total}</div><div class="label">Uniquely resolved selectors</div></div>
</div>
<section><h2>Reference defects</h2><p>Selectors that uniquely resolve on the same page are compared by DOM element identity. Exact normalized-selector matching is the fallback. WCAG disambiguates findings when present in both reports.</p>
<table><thead><tr><th>Status</th><th>Selector</th><th>Page</th><th>Resolution</th><th>WCAG</th><th>Reference issue</th><th>XLSX row</th></tr></thead><tbody>{details}</tbody></table></section>
<section><h2>Unmatched CSV findings</h2>
<table><thead><tr><th>Status</th><th>Selector</th><th>Page</th><th>Resolution</th><th>WCAG</th><th>CSV issue</th><th>CSV row</th></tr></thead><tbody>{extra_rows}</tbody></table></section>
<p class="meta">Deduplication: resolved DOM element + WCAG when possible; normalized selector + WCAG otherwise. Rows without a selector are excluded.</p>
</main></body></html>"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", type=Path, help="CSV report to score")
    parser.add_argument("xlsx_file", type=Path, help="Annotated XLSX reference report")
    parser.add_argument("-o", "--output", type=Path, help="Output HTML path (default: <CSV stem>.score.html)")
    parser.add_argument("--timeout", type=float, default=20.0, help="Page request timeout in seconds")
    parser.add_argument("--no-resolve", action="store_true", help="Do not fetch pages; compare selector text only")
    parser.add_argument(
        "--user-agent",
        default="Mozilla/5.0 (compatible; AccessibilityReportScorer/1.0)",
        help="HTTP User-Agent used to fetch pages",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    output = args.output or args.csv_file.with_name(f"{args.csv_file.stem}.score.html")
    try:
        xlsx_findings, sheet_name, xlsx_rows, page_urls = read_xlsx_findings(args.xlsx_file)
        csv_findings, csv_rows = read_csv_findings(args.csv_file, page_urls)
        if not args.no_resolve:
            soups = fetch_pages([*xlsx_findings, *csv_findings], args.timeout, args.user_agent)
            xlsx_findings = resolve_findings(xlsx_findings, soups)
            csv_findings = resolve_findings(csv_findings, soups)
        detected = deduplicate(csv_findings)
        expected = deduplicate(xlsx_findings)
        matched, missed, extras = score(expected, detected)
        report = build_html(
            args.csv_file, args.xlsx_file, sheet_name, expected, detected,
            matched, missed, extras, csv_rows, xlsx_rows,
        )
        output.write_text(report, encoding="utf-8")
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"Wrote {output} ({len(matched)}/{len(expected)} reference defects found)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
