#!/usr/bin/env python3
"""Annotate an XLSX defect report, audit every page, merge CSVs, and score it.

The model and XLSX file are positional arguments. The API key may be supplied
with ``--api-key`` or loaded from ``.env`` / the provider-specific environment
variable. All generated artifacts are stored in one timestamped run directory.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv
from openpyxl import load_workbook

from annotate_accessibility_report import annotate, find_report_sheet, url_from_row
from call_audit_api import DEFAULT_ENDPOINT, provider_settings, request_report
from score_accessibility_report import main as score_main


USER_AGENT = "Mozilla/5.0 (compatible; VisionAidBatchAudit/1.0)"


def extract_report_urls(annotated_xlsx: Path) -> list[str]:
    """Return unique page URLs from the annotated defect table, in row order."""
    # Normal mode preserves cell hyperlinks, which url_from_row also supports.
    workbook = load_workbook(annotated_xlsx, data_only=True)
    try:
        sheet, header_row, headers = find_report_sheet(workbook)
        urls: dict[str, None] = {}
        for row_number in range(header_row + 1, sheet.max_row + 1):
            url = url_from_row(sheet, row_number, headers)
            if url:
                urls.setdefault(url, None)
        return list(urls)
    finally:
        workbook.close()


def page_stem(index: int, url: str) -> str:
    parts = urlsplit(url)
    path = parts.path.strip("/") or "home"
    label = re.sub(r"[^a-zA-Z0-9]+", "-", f"{parts.netloc}-{path}").strip("-").lower()
    return f"{index:03d}-{label[:100]}"


def download_pages(
    urls: list[str], destination: Path, timeout: float, user_agent: str = USER_AGENT
) -> list[tuple[str, Path]]:
    destination.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    session.headers["User-Agent"] = user_agent
    pages: list[tuple[str, Path]] = []
    for index, url in enumerate(urls, start=1):
        print(f"[{index}/{len(urls)}] Downloading {url}")
        response = session.get(url, timeout=timeout)
        response.raise_for_status()
        path = destination / f"{page_stem(index, url)}.html"
        path.write_bytes(response.content)
        pages.append((url, path))
    return pages


def merge_csv_files(csv_paths: list[Path], output: Path) -> int:
    """Merge identically shaped CSV reports, retaining only the first header."""
    fieldnames: list[str] | None = None
    rows: list[dict[str, str]] = []
    for path in csv_paths:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            current = reader.fieldnames
            if not current:
                raise ValueError(f"CSV report has no header: {path}")
            if fieldnames is None:
                fieldnames = current
            elif current != fieldnames:
                raise ValueError(f"CSV columns in {path} do not match the first report")
            rows.extend(reader)
    if fieldnames is None:
        raise ValueError("No CSV reports were generated")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def default_run_directory(xlsx: Path) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path("audit_runs") / f"{xlsx.stem}-{timestamp}"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", help="Model ID used by the audit API")
    parser.add_argument("xlsx", type=Path, help="Accessibility defect XLSX report")
    parser.add_argument("--api-key", help="Provider key; otherwise loaded from .env/environment")
    parser.add_argument("--env-file", type=Path, default=Path(".env"), help="Environment file (default: .env)")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help=f"Audit endpoint (default: {DEFAULT_ENDPOINT})")
    parser.add_argument("--output-dir", type=Path, help="Run directory (default: timestamped directory under audit_runs)")
    parser.add_argument("--request-timeout", type=float, default=1800.0, help="Audit API stream timeout in seconds")
    parser.add_argument("--fetch-timeout", type=float, default=30.0, help="Web page request timeout in seconds")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> tuple[Path, Path, Path]:
    if not args.xlsx.is_file():
        raise ValueError(f"XLSX file does not exist: {args.xlsx}")
    if args.xlsx.suffix.lower() != ".xlsx":
        raise ValueError("Defect report must be an .xlsx file")
    if args.request_timeout <= 0 or args.fetch_timeout <= 0:
        raise ValueError("Timeouts must be greater than zero")

    load_dotenv(args.env_file)
    provider, _key_field, env_name = provider_settings(args.model)
    api_key = args.api_key or os.getenv(env_name, "")
    if not api_key:
        raise ValueError(
            f"{provider} model {args.model!r} requires --api-key, {env_name}, or a value in {args.env_file}"
        )

    run_dir = args.output_dir or default_run_directory(args.xlsx)
    if run_dir.exists() and any(run_dir.iterdir()):
        raise ValueError(f"Output directory is not empty: {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=True)
    pages_dir = run_dir / "pages"
    reports_dir = run_dir / "page_reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    print("Step 1/5: Annotating defect workbook")
    workbook_copy = run_dir / args.xlsx.name
    shutil.copy2(args.xlsx, workbook_copy)
    annotated_xlsx = annotate(workbook_copy, args.fetch_timeout, USER_AGENT)

    print("Step 2/5: Downloading pages listed in the annotated workbook")
    urls = extract_report_urls(annotated_xlsx)
    if not urls:
        raise ValueError("No webpage URLs were found in the annotated workbook")
    pages = download_pages(urls, pages_dir, args.fetch_timeout)

    print(f"Step 3/5: Auditing {len(pages)} downloaded page(s) with {args.model}")
    page_csvs: list[Path] = []
    for index, (url, html_path) in enumerate(pages, start=1):
        print(f"[{index}/{len(pages)}] Auditing {url}")
        html_content = html_path.read_text(encoding="utf-8", errors="replace")
        csv_content = request_report(
            endpoint=args.endpoint,
            model=args.model,
            html_content=html_content,
            api_key=api_key,
            timeout=args.request_timeout,
        )
        csv_path = reports_dir / f"{html_path.stem}.csv"
        csv_path.write_text(csv_content, encoding="utf-8")
        page_csvs.append(csv_path)

    print("Step 4/5: Combining per-page CSV reports")
    combined_csv = run_dir / "combined_report.csv"
    row_count = merge_csv_files(page_csvs, combined_csv)
    print(f"Combined {row_count} finding(s) into {combined_csv}")

    print("Step 5/5: Scoring combined report against the annotated workbook")
    score_html = run_dir / "score_report.html"
    score_status = score_main([
        str(combined_csv), str(annotated_xlsx), "--output", str(score_html),
        "--timeout", str(args.fetch_timeout),
    ])
    if score_status:
        raise ValueError(f"Scoring failed with exit status {score_status}")
    return annotated_xlsx, combined_csv, score_html


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        annotated_xlsx, combined_csv, score_html = run(args)
    except (OSError, requests.RequestException, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print("Batch audit complete:")
    print(f"  Annotated workbook: {annotated_xlsx}")
    print(f"  Combined CSV:       {combined_csv}")
    print(f"  Score report:       {score_html}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
