"""Render page and combined HTML reports."""

from __future__ import annotations

import os
import re
import tempfile
from datetime import UTC, datetime
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from jinja2 import (
    Environment,
    PackageLoader,
    StrictUndefined,
    TemplateError,
    select_autoescape,
)

from vision_aid.evaluation.review import detection_counts

if TYPE_CHECKING:
    from vision_aid.evaluation.execution.pricing import PriceSchedule
    from vision_aid.evaluation.page import PageReview

EXPECTED = {
    "llm_eligible": "LLM",
    "programmatic": "Programmatic checks",
    "unavailable_evidence": "Not testable from the page file",
    "ambiguous": "Not testable from the page file",
}


SERIES_SUMMARY = (
    "Summarizes consistency and cost across repeated automated accessibility "
    "evaluations compared against a human audit."
)
RUN_SUMMARY = (
    "Compares automated accessibility findings from AI and programmatic checks "
    "against a human accessibility audit."
)
_TIMESTAMP_PREFIX = re.compile(r"^(\d{8})T\d{6}")


def display_model_name(model: str) -> str:
    """Use uppercase GPT in report labels while preserving saved model IDs."""
    return "GPT-" + model[4:].replace("-", " ").title() if model.startswith("gpt-") else model


def format_report_date(identifier: str | None) -> str:
    """Return a human-readable date parsed from a timestamped run/series ID, or today (UTC)."""
    parsed = None
    if identifier:
        match = _TIMESTAMP_PREFIX.match(identifier)
        if match:
            try:
                parsed = datetime.strptime(match.group(1), "%Y%m%d")
            except ValueError:
                parsed = None
    date = parsed or datetime.now(UTC)
    return f"{date:%B} {date.day}, {date.year}"


def format_reasoning_effort(configuration: dict[str, Any] | None) -> str | None:
    """Format a configured reasoning effort for display, or None when unset."""
    effort = (configuration or {}).get("reasoning_effort")
    if not effort:
        return None
    return str(effort).replace("_", " ").capitalize()


def _plural(count: int, singular: str, plural: str) -> str:
    """Return `count singular/plural`."""
    return f"{count} {singular if count == 1 else plural}"


def format_site_scope(urls: list[str], findings_count: int) -> str:
    """Summarize the site hostname (when shared), page count, and finding count."""
    parts: list[str] = []
    hosts = {host for url in urls if (host := urlparse(url).netloc)}
    if len(hosts) == 1:
        parts.append(next(iter(hosts)))
    if urls:
        parts.append(_plural(len(urls), "page", "pages"))
    if findings_count:
        parts.append(_plural(findings_count, "human audit finding", "human audit findings"))
    return " \u00b7 ".join(parts)


def format_page_scope(url: str, findings_count: int) -> str:
    """Summarize a single evaluated page and its finding count."""
    if findings_count:
        return f"{url} \u00b7 {_plural(findings_count, 'human audit finding', 'human audit findings')}"
    return url


def header_metadata(
    identifier: str | None,
    configuration: dict[str, Any] | None,
    scope: str,
    runs: str | None = None,
) -> list[dict[str, str]]:
    """Build the label/value items shown in the report header metadata strip."""
    items = [{"label": "Date", "value": format_report_date(identifier)}]
    effort = format_reasoning_effort(configuration)
    if effort:
        items.append({"label": "Reasoning effort", "value": effort})
    if scope:
        items.append({"label": "Scope", "value": scope})
    if runs:
        items.append({"label": "Runs", "value": runs})
    return items


def _cost_details(manifest: dict[str, Any], schedules: list[PriceSchedule]) -> dict[str, Any]:
    """Build the cost section from the run's saved usage and prices."""
    usage = manifest["usage"]
    model = manifest["configuration"].get("model")
    if model is None:
        raise ValueError("Cannot render complete report: model is missing")
    token_usage = [
        {"label": label, "count": f"{usage[key]:,}"}
        for key, label in (
            ("input_tokens", "Input tokens"),
            ("output_tokens", "Output tokens"),
            ("cached_input_tokens", "Cached input tokens"),
            ("cache_creation_input_tokens", "Cache-write input tokens"),
        )
        if key in {"input_tokens", "output_tokens"} or usage[key]
    ]
    model_prices = []
    seen = set()
    for schedule in schedules:
        if schedule.identity in seen:
            continue
        seen.add(schedule.identity)
        rates = schedule.data["models"][model]
        upper = rates.get("long_context")
        tiers = [{"label": "All requests", "rates": rates}]
        if upper:
            threshold = f"{upper['above_input_tokens']:,}"
            tiers = [
                {"label": f"Up to {threshold}", "rates": rates},
                {"label": f"Over {threshold}", "rates": upper},
            ]
        model_prices.append({
            "model": display_model_name(model), "description": schedule.price_description,
            "tiers": tiers,
            "show_cache_read": bool(usage["cached_input_tokens"]),
            "show_cache_write": bool(usage["cache_creation_input_tokens"]),
        })
    return {
        "cost": f"{Decimal(manifest['estimated_cost_usd']):.6f}",
        "model_name": display_model_name(model),
        "token_usage": token_usage, "model_prices": model_prices,
    }


def _chart_rates(counts: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
    """Build the detection bar chart data."""
    rates = []
    for kind, label in (
        ("llm", "LLM"),
        ("programmatic", "Programmatic"),
        ("overall", "Overall"),
    ):
        caught, eligible = counts[kind]["caught"], counts[kind]["eligible"]
        percentage = f"{caught / eligible * 100:.1f}" if eligible else None
        rates.append({
            "label": label, **counts[kind],
            "bar_percent": percentage,
            "percentage": percentage + "%" if percentage is not None else (
                "Not defined: no imported Human findings" if kind == "overall"
                else "Not defined: no eligible Human findings"
            ),
        })
    return rates


def page_data(review: PageReview) -> dict[str, Any]:
    """Build the template data for one page report."""
    manifest = review.manifest
    findings = {item["finding_id"]: item for item in review.llm + review.programmatic}
    counts = detection_counts(review.rows)
    rows = []
    for row in review.rows:
        human, decision = row["human_finding"], row["decision"]
        classification = decision["classification"].strip()
        matched = []
        for kind in ("llm", "programmatic"):
            for identity in row["matches"][kind]:
                finding = findings[identity]
                check = finding["prompt"].replace("_", " ") + " check"
                if finding.get("screen_only"):
                    check += "; shown on screen only, not in the tool's CSV report"
                matched.append(
                    {
                        "id": finding["finding_id"],
                        "source": "LLM" if kind == "llm" else "Programmatic checks",
                        "check": check,
                        "check_id": finding["prompt"],
                        "checklist": finding["checklist"],
                        "problem": finding["problem"],
                        "element": finding["element"],
                        "location": finding["location"],
                    }
                )
        rows.append(
            {
                "human": human,
                "decision": decision,
                "source_url": manifest["source_url"],
                "expected": EXPECTED[classification],
                "llm_outcome": "Caught" if row["matches"]["llm"] else "Not caught",
                "programmatic_outcome": "Caught"
                if row["matches"]["programmatic"]
                else "Not caught",
                "matched": matched,
            }
        )
    rates = _chart_rates(counts)
    return {
        "title": "Page Accessibility Evaluation",
        "summary": RUN_SUMMARY,
        "metadata": header_metadata(
            manifest.get("run_id"),
            manifest.get("configuration"),
            format_page_scope(manifest["source_url"], len(rows)),
        ),
        "manifest": manifest,
        "rows": rows,
        "rates": rates,
        **_cost_details(manifest, [review.schedule]),
    }


def full_data(
    manifest: dict[str, Any], pooled: list[dict[str, Any]],
    reviews: list[PageReview],
) -> dict[str, Any]:
    """Build the template data for the combined report."""
    pages = [page_data(review) for review in reviews]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for page in pages:
        for row in page["rows"]:
            grouped.setdefault(row["human"]["human_finding_id"], []).append({
                **row, "source_url": page["manifest"]["source_url"],
            })
    counts = detection_counts(pooled)
    rows = []
    for row in pooled:
        rows.append({
            "human": row["human_finding"],
            "expected": EXPECTED[row["decision"]["classification"]],
            "llm_outcome": "Caught" if row["matches"]["llm"] else "Not caught",
            "programmatic_outcome": "Caught" if row["matches"]["programmatic"] else "Not caught",
            "pages": grouped[row["human_finding"]["human_finding_id"]],
        })
    page_urls = [page["manifest"]["source_url"] for page in pages]
    return {
        "title": "Accessibility Evaluation", "full": True,
        "summary": RUN_SUMMARY,
        "metadata": header_metadata(
            manifest.get("run_id"),
            manifest.get("configuration"),
            format_site_scope(page_urls, len(rows)),
        ),
        "manifest": manifest, "rows": rows, "pages": pages,
        "rates": _chart_rates(counts),
        **_cost_details(manifest, [review.schedule for review in reviews]),
    }


def write_full_report(
    path: Path, manifest: dict[str, Any], pooled: list[dict[str, Any]],
    reviews: list[PageReview],
) -> None:
    """Write the combined report."""
    render_report(path, "full.html.jinja", full_data(manifest, pooled, reviews))


def write_page_report(path: Path, review: PageReview) -> None:
    """Write one page's report."""
    render_report(path, "page.html.jinja", page_data(review))


def render_report(path: Path, template: str, data: dict[str, Any]) -> None:
    """Render the template, then atomically replace the report file."""
    environment = Environment(
        loader=PackageLoader("vision_aid.evaluation.reporting", "templates"),
        autoescape=select_autoescape(("html.jinja",)),
        undefined=StrictUndefined,
    )
    # Only trusted package assets bypass escaping; review data stays escaped.
    assets = files("vision_aid.evaluation.reporting")
    styles = "".join(
        assets.joinpath("css", name).read_text(encoding="utf-8")
        for name in ("report.css", "charts.css", "print.css")
    )
    scripts = {
        name: assets.joinpath("js", f"{name}.js").read_text(encoding="utf-8")
        for name in ("filters", "print")
    }
    try:
        content = environment.get_template(template).render(
            **data, styles=styles, scripts=scripts,
        )
    except TemplateError as error:
        raise ValueError(f"Cannot render complete report: {error}") from error
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
