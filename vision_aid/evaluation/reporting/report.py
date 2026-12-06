"""Self-contained HTML report renderer for automated model evaluations."""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape

from vision_aid.evaluation.pricing import format_usd
from vision_aid.evaluation.schemas import (
    EvaluationReport,
    EvaluationRun,
    HumanFinding,
    RateStats,
)

_PACKAGE = "vision_aid.evaluation.reporting"


def _pct(value: float | None) -> str:
    """Format a 0..1 ratio as a percentage string, or 'N/A' when missing."""
    if value is None:
        return "N/A"
    return f"{value * 100:.1f}%"


def _usd(value: Decimal) -> str:
    """Format a Decimal USD amount with a leading dollar sign."""
    return f"${format_usd(value)}"


def _format_wcag(finding: HumanFinding) -> str:
    """Format WCAG criteria for a human finding."""
    if finding.wcag_evidence:
        return ", ".join(finding.wcag_evidence)
    raw_wcag = finding.raw_evidence.get("WCAG Sc", "").strip()
    return raw_wcag or "—"


def _format_scope(finding: HumanFinding) -> str:
    """Return a display label for a human finding's page scope."""
    return "Global" if finding.page_scope == "global" else "Page-local"


def _rate_stats_sub(stats: RateStats | None, fallback: str) -> str:
    """Format a compact min/max/SD subtitle for a multi-run rate card."""
    if stats is None or stats.sample_size < 2:
        return fallback
    sd_str = _pct(stats.stdev) if stats.stdev is not None else "N/A"
    return f"min {_pct(stats.min)} · max {_pct(stats.max)} · SD {sd_str}"


def _frequency_badge(caught: int, total: int, *, multi_run: bool) -> dict[str, str]:
    """Build label/kind metadata for a catch-frequency or Caught/Miss badge."""
    if multi_run:
        label = f"{caught}/{total}"
        if total == 0:
            kind = "neutral"
        elif caught == total:
            kind = "ok"
        elif caught == 0:
            kind = "miss"
        else:
            kind = "partial"
        return {"label": label, "kind": kind}
    return (
        {"label": "Caught", "kind": "ok"}
        if caught > 0
        else {"label": "Miss", "kind": "miss"}
    )


@lru_cache(maxsize=1)
def _template_env() -> Environment:
    """Build the Jinja2 environment for evaluation HTML reports."""
    return Environment(
        loader=PackageLoader(_PACKAGE, "templates"),
        autoescape=select_autoescape(["html", "xml", "jinja"]),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )


@lru_cache(maxsize=4)
def _load_asset(subdir: str, filename: str) -> str:
    """Load a static CSS/JS asset bundled with the reporting package."""
    return files(_PACKAGE).joinpath(subdir, filename).read_text(encoding="utf-8")


def _build_rate_rows(
    report: EvaluationReport,
    primary_run: EvaluationRun | None,
    *,
    multi_run: bool,
) -> list[dict[str, str]]:
    """Build formatted rows for the detection rates table."""
    summary = report.series_summary
    if multi_run:
        llm_stats = summary.llm_rate_stats
        overall_stats = summary.overall_rate_stats
        prog_val = _pct(summary.programmatic_rate)
        prog_sd = "0.0%" if summary.programmatic_rate is not None else "N/A"
        return [
            {
                "label": "LLM (non-programmatic)",
                "mean": _pct(llm_stats.mean) if llm_stats else "N/A",
                "min": _pct(llm_stats.min) if llm_stats else "N/A",
                "max": _pct(llm_stats.max) if llm_stats else "N/A",
                "stdev": _pct(llm_stats.stdev) if llm_stats else "N/A",
            },
            {
                "label": "Overall",
                "mean": _pct(overall_stats.mean) if overall_stats else "N/A",
                "min": _pct(overall_stats.min) if overall_stats else "N/A",
                "max": _pct(overall_stats.max) if overall_stats else "N/A",
                "stdev": _pct(overall_stats.stdev) if overall_stats else "N/A",
            },
            {
                "label": "Programmatic",
                "mean": prog_val,
                "min": prog_val,
                "max": prog_val,
                "stdev": prog_sd,
            },
        ]

    score = primary_run.score if primary_run is not None else None
    return [
        {
            "label": "LLM (non-programmatic)",
            "rate": _pct(score.llm_rate) if score else "N/A",
            "fraction": (
                f"{score.llm_catches_on_non_programmatic}/{score.non_programmatic_findings}"
                if score is not None
                else "0/0"
            ),
        },
        {
            "label": "Programmatic",
            "rate": _pct(score.programmatic_rate) if score else "N/A",
            "fraction": (
                f"{score.programmatic_catches}/{score.total_findings}"
                if score is not None
                else "0/0"
            ),
        },
        {
            "label": "Overall",
            "rate": _pct(score.overall_rate) if score else "N/A",
            "fraction": (
                f"{score.overall_catches}/{score.total_findings}"
                if score is not None
                else "0/0"
            ),
        },
    ]


def _build_context(report: EvaluationReport) -> dict[str, Any]:
    """Assemble template context for report.html.jinja."""
    summary = report.series_summary
    completed_runs: list[EvaluationRun] = [
        r for r in report.runs if r.complete and r.score is not None
    ]
    primary_run = completed_runs[0] if completed_runs else None
    multi_run = report.requested_runs > 1 or summary.completed_runs > 1

    if primary_run is not None and primary_run.score is not None:
        score = primary_run.score
        cards = {
            "llm_rate": _pct(
                summary.llm_rate_stats.mean
                if summary.llm_rate_stats is not None
                else None
            ),
            "llm_sub": _rate_stats_sub(
                summary.llm_rate_stats,
                f"{score.llm_catches_on_non_programmatic}/{score.non_programmatic_findings} non-programmatic findings",
            ),
            "prog_rate": _pct(summary.programmatic_rate),
            "prog_sub": f"{score.programmatic_catches}/{score.total_findings} total findings",
            "overall_rate": _pct(
                summary.overall_rate_stats.mean
                if summary.overall_rate_stats is not None
                else None
            ),
            "overall_sub": _rate_stats_sub(
                summary.overall_rate_stats,
                f"{score.overall_catches}/{score.total_findings} total findings",
            ),
            "llm_cost_per_run": _usd(summary.mean_llm_cost_usd),
        }
    else:
        cards = {
            "llm_rate": "N/A",
            "llm_sub": "0/0 non-programmatic findings",
            "prog_rate": "N/A",
            "prog_sub": "0/0 total findings",
            "overall_rate": "N/A",
            "overall_sub": "0/0 total findings",
            "llm_cost_per_run": _usd(Decimal(0)),
        }

    role_rows = [
        {
            "label": rc.label,
            "model": rc.model,
            "requests": f"{rc.requests:,}",
            "input_tokens": f"{rc.input_tokens:,}",
            "output_tokens": f"{rc.output_tokens:,}",
            "estimated_cost": _usd(rc.estimated_cost_usd),
        }
        for rc in report.role_costs
    ]
    totals = {
        "requests": f"{sum(rc.requests for rc in report.role_costs):,}",
        "input_tokens": f"{sum(rc.input_tokens for rc in report.role_costs):,}",
        "output_tokens": f"{sum(rc.output_tokens for rc in report.role_costs):,}",
    }

    run_rows = [
        {
            "run_number": run.run_number,
            "status_label": "Complete" if run.complete else "Incomplete",
            "status_kind": "ok" if run.complete else "miss",
            "programmatic_rate": _pct(run.score.programmatic_rate)
            if run.score
            else "N/A",
            "llm_rate": _pct(run.score.llm_rate) if run.score else "N/A",
            "overall_rate": _pct(run.score.overall_rate) if run.score else "N/A",
            "llm_cost": _usd(run.llm_cost_usd),
            "notes": run.incomplete_reason or "",
        }
        for run in report.runs
    ]

    finding_rows = []
    for item in summary.finding_summaries:
        hf = item.finding
        finding_rows.append(
            {
                "finding_id": hf.human_finding_id,
                "problem": hf.problem,
                "source_element": hf.source_element.strip(),
                "wcag": _format_wcag(hf),
                "scope": _format_scope(hf),
                "prog_badge": (
                    {"label": "Caught", "kind": "ok"}
                    if item.programmatic_caught
                    else {"label": "Miss", "kind": "miss"}
                ),
                "llm_badge": _frequency_badge(
                    item.llm_catch_count, item.completed_runs, multi_run=multi_run
                ),
                "overall_badge": _frequency_badge(
                    item.overall_catch_count, item.completed_runs, multi_run=multi_run
                ),
                "show_overlap_note": item.programmatic_caught
                and item.llm_catch_count > 0,
                "programmatic_matches": item.programmatic_matches,
                "llm_matches_by_run": item.llm_matches_by_run,
            }
        )

    return {
        "report": report,
        "styles": _load_asset("css", "report.css"),
        "script": _load_asset("js", "report.js"),
        "page_count": len(report.page_urls),
        "completed_runs_count": len(completed_runs),
        "multi_run": multi_run,
        "max_cost_usd": _usd(report.max_cost_usd),
        "total_cost_usd": _usd(report.total_cost_usd),
        "cards": cards,
        "rate_rows": _build_rate_rows(report, primary_run, multi_run=multi_run),
        "role_rows": role_rows,
        "totals": totals,
        "run_rows": run_rows,
        "finding_rows": finding_rows,
    }


def render_report(report: EvaluationReport) -> str:
    """Render an EvaluationReport as a single self-contained HTML document."""
    template = _template_env().get_template("report.html.jinja")
    return template.render(_build_context(report))


def write_report(report: EvaluationReport, output_dir: Path) -> Path:
    """Write ONLY report.html into *output_dir* and return its path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.html"
    report_path.write_text(render_report(report), encoding="utf-8")
    return report_path
