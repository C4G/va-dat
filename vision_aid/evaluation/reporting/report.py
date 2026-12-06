"""Self-contained HTML report renderer for automated model evaluations."""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape

from vision_aid.evaluation.pricing import format_usd
from vision_aid.evaluation.schemas import EvaluationReport, HumanFinding, RateStats

_PACKAGE = "vision_aid.evaluation.reporting"


def _pct(value: float | None) -> str:
    return "N/A" if value is None else f"{value * 100:.1f}%"


def _usd(value: Decimal) -> str:
    return f"${format_usd(value)}"


def _wcag(finding: HumanFinding) -> str:
    if finding.wcag_evidence:
        return ", ".join(finding.wcag_evidence)
    return finding.raw_evidence.get("WCAG Sc", "").strip() or "—"


def _rate_sub(stats: RateStats | None, fallback: str) -> str:
    if stats is None or stats.sample_size < 2:
        return fallback
    return f"min {_pct(stats.min)} · max {_pct(stats.max)} · SD {_pct(stats.stdev)}"


@lru_cache(maxsize=1)
def _template_env() -> Environment:
    env = Environment(
        loader=PackageLoader(_PACKAGE, "templates"),
        autoescape=select_autoescape(["html", "xml", "jinja"]),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["pct"] = _pct
    env.filters["usd"] = _usd
    env.filters["wcag"] = _wcag
    env.filters["rate_sub"] = _rate_sub
    return env


@lru_cache(maxsize=4)
def _load_asset(subdir: str, filename: str) -> str:
    return files(_PACKAGE).joinpath(subdir, filename).read_text(encoding="utf-8")


def render_report(report: EvaluationReport) -> str:
    """Render an EvaluationReport as a single self-contained HTML document."""
    completed = [r for r in report.runs if r.complete and r.score is not None]
    multi_run = report.requested_runs > 1 or report.series_summary.completed_runs > 1
    template = _template_env().get_template("report.html.jinja")
    return template.render(
        report=report,
        summary=report.series_summary,
        primary_score=completed[0].score if completed else None,
        completed_runs_count=len(completed),
        multi_run=multi_run,
        styles=_load_asset("css", "report.css"),
        script=_load_asset("js", "report.js"),
    )


def write_report(report: EvaluationReport, output_dir: Path) -> Path:
    """Write ONLY report.html into *output_dir* and return its path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.html"
    report_path.write_text(render_report(report), encoding="utf-8")
    return report_path
