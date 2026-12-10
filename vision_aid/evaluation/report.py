"""Self-contained HTML report renderer for automated model evaluations."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from vision_aid.evaluation.inputs import HumanFinding
from vision_aid.evaluation.pricing import format_usd


def _pct(value: float | None) -> str:
    return "N/A" if value is None else f"{value * 100:.1f}%"


def _usd(value: Decimal) -> str:
    return f"${format_usd(value)}"


def _wcag(finding: HumanFinding) -> str:
    if finding.wcag_evidence:
        return ", ".join(finding.wcag_evidence)
    return finding.raw_evidence.get("WCAG Sc", "").strip() or "—"


def _rate_sub(stats: Mapping[str, Any] | None, fallback: str) -> str:
    if stats is None or stats["sample_size"] < 2:
        return fallback
    return f"min {_pct(stats['min'])} · max {_pct(stats['max'])} · SD {_pct(stats['stdev'])}"


@lru_cache(maxsize=1)
def _template_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(Path(__file__).parent),
        autoescape=select_autoescape(["html", "xml", "jinja"]),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters.update(pct=_pct, usd=_usd, wcag=_wcag, rate_sub=_rate_sub)
    return env


def write_report(report: Mapping[str, Any], output_dir: Path) -> Path:
    """Render *report* as a single self-contained report.html in *output_dir*."""
    completed = [r for r in report["runs"] if r["complete"] and r["score"] is not None]
    summary = report["series_summary"]
    multi_run = report["requested_runs"] > 1 or summary["completed_runs"] > 1
    html = _template_env().get_template("report.html.jinja").render(
        report=report,
        summary=summary,
        primary_score=completed[0]["score"] if completed else None,
        completed_runs_count=len(completed),
        multi_run=multi_run,
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.html"
    report_path.write_text(html, encoding="utf-8")
    return report_path
