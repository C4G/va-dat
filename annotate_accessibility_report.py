#!/usr/bin/env python3
"""Annotate an accessibility defect workbook with HTML element locations.

Usage:
    python annotate_accessibility_report.py "Pristine Accessibility Defect Report.xlsx"

The output is written beside the input as ``<input stem>.annotated.xlsx``.
The script expects the report to contain a sheet whose header row includes
"Steps to Reproduce".  URLs are read from that column (and, as a fallback,
from the rest of the row).  Each distinct page is downloaded only once.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Iterable
from urllib.parse import urldefrag, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup, Tag
from openpyxl import load_workbook


URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
TAG_RE = re.compile(r"<\s*([a-z][a-z0-9-]*)\b", re.IGNORECASE)
QUOTED_RE = re.compile(r"[\"“']([^\"”'\n]{2,100})[\"”']")
HTML_TAGS = {
    "a", "article", "aside", "blockquote", "body", "button", "caption",
    "div", "fieldset", "footer", "form", "h1", "h2", "h3", "h4", "h5",
    "h6", "header", "html", "iframe", "img", "input", "label", "legend",
    "li", "main", "nav", "ol", "option", "p", "section", "select", "span",
    "table", "tbody", "td", "textarea", "th", "thead", "title", "tr", "ul",
    "video",
}

ELEMENT_TAGS = {
    "button": ("button", "input"),
    "content": ("blockquote", "p", "div", "section"),
    "dynamic content": ("video", "iframe", "div", "section"),
    "form": ("input", "select", "textarea", "label", "form"),
    "forms": ("input", "select", "textarea", "label", "form"),
    "heading": ("h1", "h2", "h3", "h4", "h5", "h6"),
    "headings": ("h1", "h2", "h3", "h4", "h5", "h6"),
    "image": ("img",),
    "images": ("img",),
    "link": ("a",),
    "links": ("a",),
    "list": ("ul", "ol", "li"),
    "page title": ("title",),
    "region": ("main", "nav", "header", "footer", "aside", "section"),
    "video": ("video", "iframe"),
}

GENERIC_PHRASES = {
    "home", "page", "heading", "headings", "image", "images", "link", "links",
    "content", "main", "region", "screen reader", "chrome", "browser", "code",
}


def normalized_header(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def find_report_sheet(workbook):
    """Return (worksheet, header_row, normalized-name-to-column mapping)."""
    for sheet in workbook.worksheets:
        for row_number in range(1, min(sheet.max_row, 25) + 1):
            headers = {
                normalized_header(sheet.cell(row_number, column).value): column
                for column in range(1, sheet.max_column + 1)
                if sheet.cell(row_number, column).value is not None
            }
            if "steps to reproduce" in headers and "element name" in headers:
                return sheet, row_number, headers
    raise ValueError(
        'Could not find a report sheet with "element name" and '
        '"Steps to Reproduce" columns.'
    )


def clean_url(raw_url: str) -> str:
    raw_url = raw_url.rstrip(".,);]")
    raw_url, _fragment = urldefrag(raw_url)
    parts = urlsplit(raw_url)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def url_from_row(sheet, row: int, headers: dict[str, int]) -> str | None:
    preferred = headers.get("steps to reproduce")
    columns = ([preferred] if preferred else []) + [
        column for column in range(1, sheet.max_column + 1) if column != preferred
    ]
    for column in columns:
        cell = sheet.cell(row, column)
        candidates = []
        if cell.hyperlink and cell.hyperlink.target:
            candidates.append(cell.hyperlink.target)
        candidates.extend(URL_RE.findall(str(cell.value or "")))
        if candidates:
            return clean_url(candidates[0])
    return None


def row_texts(sheet, row: int, headers: dict[str, int]) -> tuple[str, str, str]:
    def value(name: str) -> str:
        column = headers.get(name)
        return str(sheet.cell(row, column).value or "") if column else ""

    primary = "\n".join(
        value(name) for name in ("issue title", "actual result", "steps to reproduce")
    )
    recommendation = value("recommendation for fix")
    all_text = "\n".join(
        str(sheet.cell(row, column).value or "")
        for column in range(1, sheet.max_column + 1)
    )
    return primary, recommendation, all_text


def desired_tags(element_type: str, primary: str, recommendation: str) -> tuple[str, ...]:
    lower = primary.lower()

    # Highly specific defect language takes precedence over the broad category.
    if "page title" in lower:
        return ("title",)
    heading_levels = re.findall(r"\bh([1-6])\b", lower)
    if heading_levels:
        return tuple(dict.fromkeys(f"h{level}" for level in heading_levels))
    if "navigation region" in lower:
        return ("nav",)
    if "main landmark" in lower or "main region" in lower:
        return ("main",)
    if "blockquote" in lower or "marked-up as a quote" in lower:
        return ("blockquote", "p", "div")
    if "unordered list" in lower:
        return ("ul", "li", "div", "a")
    if "video" in lower:
        return ("video", "iframe")
    if "form field" in lower or "input field" in lower or "mandatory field" in lower:
        return ("input", "select", "textarea", "label")

    explicit = [tag.lower() for tag in TAG_RE.findall(primary) if tag.lower() in HTML_TAGS]
    if explicit:
        return tuple(dict.fromkeys(explicit))

    category = normalized_header(element_type)
    tags = ELEMENT_TAGS.get(category)
    if tags:
        return tags

    # Recommendations often name the intended replacement.  Use these only as a
    # last hint because the recommended element may not exist on the defective page.
    recommended = [
        tag.lower() for tag in TAG_RE.findall(recommendation) if tag.lower() in HTML_TAGS
    ]
    return tuple(dict.fromkeys(recommended)) or ("body",)


def clue_phrases(text: str) -> list[str]:
    phrases: list[str] = []
    for phrase in QUOTED_RE.findall(text):
        phrase = " ".join(phrase.split()).strip(" .,:;\"'“”")
        lower = phrase.lower()
        if lower not in GENERIC_PHRASES and not lower.startswith(("http://", "https://")):
            phrases.append(phrase)
    # Prefer longer, more identifying phrases.
    return sorted(set(phrases), key=len, reverse=True)


def searchable_text(tag: Tag) -> str:
    attributes = " ".join(
        " ".join(value) if isinstance(value, list) else str(value)
        for name, value in tag.attrs.items()
        if name in {"alt", "aria-label", "title", "value", "placeholder", "name", "id", "href", "src"}
    )
    return " ".join((tag.get_text(" ", strip=True), attributes)).lower()


def locate_element(soup: BeautifulSoup, tags: Iterable[str], primary: str) -> Tag | None:
    tags = tuple(tags)
    candidates = list(soup.find_all(tags))
    lower = primary.lower()

    # Missing semantic markup cannot itself be selected.  These fallbacks point
    # to the closest existing container that the report describes.
    if not candidates and "main" in tags:
        candidates = list(soup.select('[role="main"]')) or list(soup.find_all("body"))
    if not candidates and "nav" in tags:
        candidates = list(soup.select('[role="navigation"]'))
    if not candidates and "blockquote" in tags:
        candidates = list(soup.find_all(("p", "div")))
    if not candidates:
        return None

    phrases = clue_phrases(primary)
    structural_words = {
        word for word in ("header", "footer", "main") if re.search(rf"\b{word}\b", lower)
    }

    def score(candidate: Tag) -> tuple[int, int]:
        haystack = searchable_text(candidate)
        points = 0
        for phrase in phrases:
            phrase_lower = phrase.lower()
            if phrase_lower in haystack:
                points += min(60, 15 + len(phrase_lower))
            elif all(word in haystack for word in phrase_lower.split() if len(word) > 2):
                points += 8

        ancestors = {parent.name for parent in candidate.parents if isinstance(parent, Tag)}
        if candidate.name in structural_words or structural_words.intersection(ancestors):
            points += 20
        if "empty alt" in lower and candidate.name == "img" and candidate.get("alt") == "":
            points += 35
        if "missing alt" in lower and candidate.name == "img" and not candidate.has_attr("alt"):
            points += 35
        if "logo" in lower and "logo" in haystack:
            points += 30
        if "back" in lower and candidate.name == "a" and "back" in haystack:
            points += 25
        if "empty" in lower and not candidate.get_text(" ", strip=True):
            points += 10
        # A shallower node is normally a cleaner target when scores tie.
        depth = sum(1 for _ in candidate.parents)
        return points, -depth

    return max(candidates, key=score)


def css_escape(value: str) -> str:
    """Escape an identifier sufficiently for use in a CSS selector."""
    out = []
    for index, char in enumerate(value):
        if char.isalnum() or char in ("-", "_"):
            if index == 0 and char.isdigit():
                out.append(f"\\3{char} ")
            else:
                out.append(char)
        else:
            out.append(f"\\{char}")
    return "".join(out)


def selector_is_unique(soup: BeautifulSoup, selector: str) -> bool:
    try:
        return len(soup.select(selector)) == 1
    except Exception:
        return False


def css_path(element: Tag, soup: BeautifulSoup) -> str:
    element_id = element.get("id")
    if element_id:
        selector = f"#{css_escape(str(element_id))}"
        if selector_is_unique(soup, selector):
            return selector

    parts: list[str] = []
    current: Tag | None = element
    while current is not None and current.name != "[document]":
        part = current.name
        classes = [str(item) for item in current.get("class", []) if item]
        if classes:
            class_selector = part + "".join(f".{css_escape(item)}" for item in classes[:2])
            if selector_is_unique(soup, class_selector):
                parts.insert(0, class_selector)
                return " > ".join(parts)
            part = class_selector

        parent = current.parent if isinstance(current.parent, Tag) else None
        if parent is not None:
            same_name = parent.find_all(current.name, recursive=False)
            if len(same_name) > 1:
                part += f":nth-of-type({same_name.index(current) + 1})"
        parts.insert(0, part)

        selector = " > ".join(parts)
        if selector_is_unique(soup, selector):
            return selector
        current = parent
    return " > ".join(parts)


def annotate(input_path: Path, timeout: float, user_agent: str) -> Path:
    output_path = input_path.with_name(f"{input_path.stem}.annotated.xlsx")
    if output_path == input_path:
        raise ValueError("Output path would overwrite the input workbook")

    workbook = load_workbook(input_path)
    sheet, header_row, headers = find_report_sheet(workbook)
    element_column = sheet.max_column + 1
    path_column = sheet.max_column + 2
    sheet.cell(header_row, element_column, "element_name")
    sheet.cell(header_row, path_column, "element_path")

    session = requests.Session()
    session.headers["User-Agent"] = user_agent
    cache: dict[str, BeautifulSoup | Exception] = {}
    failures = 0

    for row in range(header_row + 1, sheet.max_row + 1):
        if not any(sheet.cell(row, column).value is not None for column in range(1, element_column)):
            continue
        url = url_from_row(sheet, row, headers)
        if not url:
            failures += 1
            print(f"Row {row}: no URL found", file=sys.stderr)
            continue

        if url not in cache:
            try:
                response = session.get(url, timeout=timeout)
                response.raise_for_status()
                cache[url] = BeautifulSoup(response.content, "lxml")
            except requests.RequestException as error:
                cache[url] = error

        cached = cache[url]
        if isinstance(cached, Exception):
            failures += 1
            print(f"Row {row}: could not fetch {url}: {cached}", file=sys.stderr)
            continue

        primary, recommendation, _all_text = row_texts(sheet, row, headers)
        element_type = str(sheet.cell(row, headers["element name"]).value or "")
        tags = desired_tags(element_type, primary, recommendation)
        element = locate_element(cached, tags, primary)
        if element is None:
            failures += 1
            print(f"Row {row}: no matching element found at {url}", file=sys.stderr)
            continue
        sheet.cell(row, element_column, f"<{element.name}>")
        sheet.cell(row, path_column, css_path(element, cached))

    workbook.save(output_path)
    print(
        f"Annotated {sheet.max_row - header_row} rows using {len(cache)} cached page(s); "
        f"{failures} row(s) could not be resolved."
    )
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Add element_name and element_path columns to an accessibility report."
    )
    parser.add_argument("xlsx", type=Path, help="input .xlsx accessibility report")
    parser.add_argument("--timeout", type=float, default=30.0, help="request timeout in seconds")
    parser.add_argument(
        "--user-agent",
        default="Mozilla/5.0 (compatible; AccessibilityReportAnnotator/1.0)",
        help="HTTP User-Agent header",
    )
    args = parser.parse_args()

    if args.xlsx.suffix.lower() != ".xlsx":
        parser.error("input file must have an .xlsx extension")
    if not args.xlsx.is_file():
        parser.error(f"input file does not exist: {args.xlsx}")

    try:
        output = annotate(args.xlsx, args.timeout, args.user_agent)
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(f"Saved: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
