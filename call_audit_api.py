#!/usr/bin/env python3
"""Submit an HTML file to the VisionAid audit API and save its CSV report.

Examples:
    python call_audit_api.py claude-sonnet-4-6 page.html
    python call_audit_api.py gpt-5.2 page.html --api-key "$OPENAI_API_KEY"
    python call_audit_api.py gemini-2.5-pro page.html -o page-report.csv

When ``--api-key`` is omitted, the provider-specific environment variable is
used: ANTHROPIC_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Iterable

import requests

from processing_scripts.llm_client.client import is_gemini_model, is_openai_model


DEFAULT_ENDPOINT = "http://localhost:8000/api/audit"


def provider_settings(model: str) -> tuple[str, str, str]:
    """Return provider name, request field, and environment variable."""
    if is_openai_model(model):
        return "OpenAI", "openai_api_key", "OPENAI_API_KEY"
    if is_gemini_model(model):
        return "Gemini", "gemini_api_key", "GEMINI_API_KEY"
    return "Anthropic", "api_key", "ANTHROPIC_API_KEY"


def result_from_lines(lines: Iterable[str]) -> dict:
    """Consume an NDJSON response, displaying progress and returning its result."""
    result: dict | None = None
    for line_number, line in enumerate(lines, start=1):
        if not line or not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValueError(f"API returned invalid NDJSON on line {line_number}: {error}") from error
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "progress":
            message = event.get("message") or event.get("stage") or "Working…"
            print(message, file=sys.stderr)
    if result is None:
        raise ValueError("API response ended without a result event")
    return result


def request_report(
    endpoint: str,
    model: str,
    html_content: str,
    api_key: str,
    timeout: float,
) -> str:
    _provider, key_field, _env_name = provider_settings(model)
    payload = {"model": model, "html_content": html_content, key_field: api_key}
    try:
        with requests.post(
            endpoint,
            json=payload,
            stream=True,
            timeout=(10, timeout),
            headers={"Accept": "application/x-ndjson"},
        ) as response:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "")
            if "application/x-ndjson" in content_type:
                result = result_from_lines(response.iter_lines(decode_unicode=True))
            else:
                # Preserve a useful error when a proxy or server returns JSON.
                try:
                    result = response.json()
                except requests.JSONDecodeError as error:
                    raise ValueError(
                        f"API returned unexpected content type {content_type or '(missing)'}"
                    ) from error
    except requests.RequestException as error:
        raise ValueError(f"API request failed: {error}") from error

    if not result.get("success"):
        raise ValueError(f"Audit failed: {result.get('error', 'unknown API error')}")
    if result.get("summary", {}).get("dry_run"):
        raise ValueError("The API ran in dry-run mode and did not generate a CSV report")
    csv_report = result.get("csv_report")
    if not csv_report:
        raise ValueError("Audit completed, but the API did not return a CSV report")
    return csv_report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", help="Model ID, such as claude-sonnet-4-6 or gpt-5.2")
    parser.add_argument("file", type=Path, help="HTML file to audit")
    parser.add_argument("--api-key", help="Provider API key (otherwise read from the environment)")
    parser.add_argument("-o", "--output", type=Path, help="CSV destination (default: <file stem>.report.csv)")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help=f"Audit endpoint (default: {DEFAULT_ENDPOINT})")
    parser.add_argument(
        "--timeout",
        type=float,
        default=1800.0,
        help="Streaming response timeout in seconds (default: 1800)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    provider, _key_field, env_name = provider_settings(args.model)
    api_key = args.api_key or os.getenv(env_name, "")
    if not api_key:
        print(
            f"error: {provider} model {args.model!r} requires --api-key or {env_name}",
            file=sys.stderr,
        )
        return 2
    if not args.file.is_file():
        print(f"error: input file does not exist: {args.file}", file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print("error: --timeout must be greater than zero", file=sys.stderr)
        return 2

    output = args.output or args.file.with_name(f"{args.file.stem}.report.csv")
    try:
        html_content = args.file.read_text(encoding="utf-8")
        csv_report = request_report(
            endpoint=args.endpoint,
            model=args.model,
            html_content=html_content,
            api_key=api_key,
            timeout=args.timeout,
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(csv_report, encoding="utf-8")
    except (OSError, UnicodeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    print(f"Saved CSV report to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
