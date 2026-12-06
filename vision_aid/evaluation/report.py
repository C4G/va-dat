"""Self-contained HTML report renderer for automated model evaluations."""

from __future__ import annotations

from decimal import Decimal
from html import escape
from pathlib import Path

from vision_aid.evaluation.pricing import format_usd
from vision_aid.evaluation.schemas import (
    EvaluationReport,
    EvaluationRun,
    FindingPageMatch,
    RateStats,
)


def _pct(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value * 100:.1f}%"


def _usd(value: Decimal) -> str:
    return f"${format_usd(value)}"


def _render_matches_cell(matches: tuple[FindingPageMatch, ...]) -> str:
    if not matches:
        return '<span class="muted">Miss</span>'
    parts: list[str] = []
    for match in matches:
        ids = ", ".join(escape(fid) for fid in match.finding_ids) if match.finding_ids else "None"
        reason = escape(match.match_reason) if match.match_reason else ""
        notes = escape(match.review_notes) if match.review_notes else ""
        detail = f"<div><strong>{escape(match.page_url)}</strong>: <code>{ids}</code>"
        if reason:
            detail += f" — {reason}"
        if notes:
            detail += f' <span class="muted">(Notes: {notes})</span>'
        detail += "</div>"
        parts.append(detail)
    return "".join(parts)


def _render_rate_stats_sub(stats: RateStats | None, fallback: str) -> str:
    if stats is None or stats.sample_size < 2:
        return fallback
    sd_str = _pct(stats.stdev) if stats.stdev is not None else "N/A"
    return f"min {_pct(stats.min)} · max {_pct(stats.max)} · SD {sd_str}"


def _render_series_llm_matches(
    matches_by_run: tuple[tuple[int, tuple[FindingPageMatch, ...]], ...],
    *,
    show_run_prefix: bool,
) -> str:
    if not matches_by_run:
        return '<span class="muted">Miss</span>'
    parts: list[str] = []
    for run_num, matches in matches_by_run:
        cell = _render_matches_cell(matches)
        if show_run_prefix:
            parts.append(f"<div><em>Run {run_num}</em>: {cell}</div>")
        else:
            parts.append(cell)
    return "".join(parts)


def render_report(report: EvaluationReport) -> str:
    """Render an EvaluationReport as a single self-contained HTML document."""
    summary = report.series_summary
    completed_runs: list[EvaluationRun] = [r for r in report.runs if r.complete and r.score is not None]
    primary_run = completed_runs[0] if completed_runs else None

    if primary_run is not None and primary_run.score is not None:
        score = primary_run.score
        llm_rate_str = _pct(
            summary.llm_rate_stats.mean if summary.llm_rate_stats is not None else None
        )
        llm_sub = _render_rate_stats_sub(
            summary.llm_rate_stats,
            f"{score.llm_catches_on_non_programmatic}/{score.non_programmatic_findings} non-programmatic findings",
        )
        prog_rate_str = _pct(summary.programmatic_rate)
        prog_fraction = f"{score.programmatic_catches}/{score.total_findings} total findings"
        overall_rate_str = _pct(
            summary.overall_rate_stats.mean if summary.overall_rate_stats is not None else None
        )
        overall_sub = _render_rate_stats_sub(
            summary.overall_rate_stats,
            f"{score.overall_catches}/{score.total_findings} total findings",
        )
        llm_cost_per_run = _usd(summary.mean_llm_cost_usd)
    else:
        llm_rate_str = "N/A"
        llm_sub = "0/0 non-programmatic findings"
        prog_rate_str = "N/A"
        prog_fraction = "0/0 total findings"
        overall_rate_str = "N/A"
        overall_sub = "0/0 total findings"
        llm_cost_per_run = _usd(Decimal(0))

    role_rows = "\n".join(
        f"<tr>"
        f"<td>{escape(rc.label)}</td>"
        f"<td><code>{escape(rc.model)}</code></td>"
        f"<td>{rc.requests}</td>"
        f"<td>{rc.input_tokens:,}</td>"
        f"<td>{rc.output_tokens:,}</td>"
        f"<td>{_usd(rc.estimated_cost_usd)}</td>"
        f"</tr>"
        for rc in report.role_costs
    )

    run_rows = "\n".join(
        f"<tr>"
        f"<td>Run {run.run_number}</td>"
        f"<td>{'Complete' if run.complete else 'Incomplete'}</td>"
        f"<td>{_pct(run.score.programmatic_rate) if run.score else 'N/A'}</td>"
        f"<td>{_pct(run.score.llm_rate) if run.score else 'N/A'}</td>"
        f"<td>{_pct(run.score.overall_rate) if run.score else 'N/A'}</td>"
        f"<td>{_usd(run.llm_cost_usd)}</td>"
        f"<td>{escape(run.incomplete_reason or '')}</td>"
        f"</tr>"
        for run in report.runs
    )

    finding_rows_list: list[str] = []
    multi_run = report.requested_runs > 1 or summary.completed_runs > 1
    for item in summary.finding_summaries:
        hf = item.finding
        prog_badge = "Caught" if item.programmatic_caught else "Miss"
        if multi_run:
            llm_badge = f"{item.llm_catch_count}/{item.completed_runs}"
            overall_badge = f"{item.overall_catch_count}/{item.completed_runs}"
        else:
            llm_badge = "Caught" if item.llm_catch_count else "Miss"
            overall_badge = "Caught" if item.overall_catch_count else "Miss"
        finding_rows_list.append(
            f"<tr>"
            f"<td><code>{escape(hf.human_finding_id)}</code></td>"
            f"<td>{escape(hf.page_scope)}</td>"
            f"<td>{escape(hf.source_element)}</td>"
            f"<td>{escape(hf.problem)}</td>"
            f"<td>{prog_badge}</td>"
            f"<td>{llm_badge}</td>"
            f"<td>{overall_badge}</td>"
            f"<td>{_render_matches_cell(item.programmatic_matches)}</td>"
            f"<td>{_render_series_llm_matches(item.llm_matches_by_run, show_run_prefix=multi_run)}</td>"
            f"</tr>"
        )
    finding_rows = "\n".join(finding_rows_list)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Model Evaluation Report — {escape(report.model)}</title>
  <style>
    :root {{ color-scheme: light; font-family: system-ui, -apple-system, sans-serif; }}
    body {{ margin: 2rem auto; max-width: 1200px; padding: 0 1.25rem; color: #1a1a1a; line-height: 1.5; }}
    h1, h2 {{ margin-top: 1.5rem; }}
    .meta {{ color: #555; font-size: 0.92rem; margin-bottom: 1.5rem; }}
    .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 1rem; margin: 1.5rem 0; }}
    .card {{ border: 1px solid #d8dee4; border-radius: 8px; padding: 1rem 1.25rem; background: #fafbfc; }}
    .card.headline {{ border-color: #0969da; background: #f0f6ff; }}
    .card-label {{ font-size: 0.85rem; color: #555; text-transform: uppercase; letter-spacing: 0.03em; }}
    .card-value {{ font-size: 1.75rem; font-weight: 700; margin-top: 0.25rem; }}
    .card-sub {{ font-size: 0.85rem; color: #555; }}
    table {{ width: 100%; border-collapse: collapse; margin: 1rem 0 1.5rem; font-size: 0.9rem; }}
    th, td {{ border: 1px solid #d8dee4; padding: 0.5rem 0.65rem; text-align: left; vertical-align: top; }}
    th {{ background: #f3f4f6; }}
    .muted {{ color: #666; }}
    details {{ margin-top: 1.5rem; }}
    summary {{ cursor: pointer; font-weight: 600; font-size: 1.05rem; }}
    @media print {{
      body {{ margin: 0; max-width: none; }}
      details {{ display: block; }}
    }}
  </style>
</head>
<body>
  <h1>Automated Model Evaluation: {escape(report.model)}</h1>
  <div class="meta">
    Generated: {escape(report.generated_at)} |
    Matcher: <code>{escape(report.matcher_model)}</code> |
    Audit: {escape(report.human_audit_filename)} |
    Pages: {len(report.page_urls)} |
    Runs: {len(completed_runs)}/{report.requested_runs} |
    Pricing: {escape(report.pricing_version)} |
    Cost Guardrail: {_usd(report.max_cost_usd)}
  </div>

  <section class="cards" aria-label="Headline metrics">
    <div class="card headline">
      <div class="card-label">LLM Catch Rate</div>
      <div class="card-value">{llm_rate_str}</div>
      <div class="card-sub">{llm_sub}</div>
    </div>
    <div class="card headline">
      <div class="card-label">LLM Cost / Run</div>
      <div class="card-value">{llm_cost_per_run}</div>
      <div class="card-sub">Total run spend: {_usd(report.total_cost_usd)}</div>
    </div>
    <div class="card">
      <div class="card-label">Programmatic Rate</div>
      <div class="card-value">{prog_rate_str}</div>
      <div class="card-sub">{prog_fraction}</div>
    </div>
    <div class="card">
      <div class="card-label">Overall Rate</div>
      <div class="card-value">{overall_rate_str}</div>
      <div class="card-sub">{overall_sub}</div>
    </div>
  </section>

  <h2>Runs Summary</h2>
  <table>
    <thead>
      <tr>
        <th>Run</th>
        <th>Status</th>
        <th>Programmatic</th>
        <th>LLM</th>
        <th>Overall</th>
        <th>LLM Cost</th>
        <th>Notes</th>
      </tr>
    </thead>
    <tbody>
      {run_rows}
    </tbody>
  </table>

  <h2>Cost Breakdown by Role</h2>
  <table>
    <thead>
      <tr>
        <th>Role</th>
        <th>Model</th>
        <th>Requests</th>
        <th>Input Tokens</th>
        <th>Output Tokens</th>
        <th>Estimated Cost</th>
      </tr>
    </thead>
    <tbody>
      {role_rows}
    </tbody>
  </table>

  <details open>
    <summary>Granular Findings ({len(summary.finding_summaries)})</summary>
    <table>
      <thead>
        <tr>
          <th>ID</th>
          <th>Scope</th>
          <th>Element</th>
          <th>Issue</th>
          <th>Programmatic</th>
          <th>LLM</th>
          <th>Overall</th>
          <th>Programmatic Matches</th>
          <th>LLM Matches</th>
        </tr>
      </thead>
      <tbody>
        {finding_rows}
      </tbody>
    </table>
  </details>
</body>
</html>
"""


def write_report(report: EvaluationReport, output_dir: Path) -> Path:
    """Write ONLY report.html into *output_dir* and return its path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.html"
    report_path.write_text(render_report(report), encoding="utf-8")
    return report_path
