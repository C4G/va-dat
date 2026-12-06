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
    FindingSeriesSummary,
    HumanFinding,
    RateStats,
)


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


def _render_rate_stats_sub(stats: RateStats | None, fallback: str) -> str:
    """Render a compact min/max/SD subtitle for a multi-run rate card."""
    if stats is None or stats.sample_size < 2:
        return fallback
    sd_str = _pct(stats.stdev) if stats.stdev is not None else "N/A"
    return f"min {_pct(stats.min)} · max {_pct(stats.max)} · SD {sd_str}"


def _render_match_items(matches: tuple[FindingPageMatch, ...]) -> str:
    """Render HTML blocks for per-page match IDs, reasons, and review notes."""
    if not matches:
        return '<p class="muted">No match recorded.</p>'
    items: list[str] = []
    for match in matches:
        if match.finding_ids:
            ids_html = " ".join(f"<code>{escape(fid)}</code>" for fid in match.finding_ids)
        else:
            ids_html = '<span class="muted">No match</span>'
        parts = [
            f'<div class="match-entry">'
            f'<div class="match-header">'
            f'<span class="match-url">{escape(match.page_url)}</span> '
            f'<span class="match-ids">{ids_html}</span>'
            f"</div>"
        ]
        if match.match_reason:
            parts.append(
                f'<div class="match-reason"><strong>Reason:</strong> {escape(match.match_reason)}</div>'
            )
        if match.review_notes:
            parts.append(
                f'<div class="match-notes"><strong>Notes:</strong> {escape(match.review_notes)}</div>'
            )
        parts.append("</div>")
        items.append("".join(parts))
    return "".join(items)


def _render_finding_detail_panel(item: FindingSeriesSummary, *, multi_run: bool) -> str:
    """Render the expandable per-finding detail panel for programmatic and LLM matches."""
    hf = item.finding
    overlap_html = ""
    if item.programmatic_caught and item.llm_catch_count > 0:
        overlap_html = (
            '<p class="overlap-note">'
            "Programmatically covered — LLM match shown below for visibility "
            "(excluded from headline LLM catch rate)."
            "</p>"
        )

    prog_html = (
        _render_match_items(item.programmatic_matches)
        if item.programmatic_matches
        else '<p class="muted">No programmatic match.</p>'
    )

    if item.llm_matches_by_run:
        if multi_run:
            llm_blocks: list[str] = []
            for run_num, matches in item.llm_matches_by_run:
                llm_blocks.append(
                    f'<div class="run-match-group">'
                    f'<div class="run-match-label">Run {run_num}</div>'
                    f"{_render_match_items(matches)}"
                    f"</div>"
                )
            llm_html = "".join(llm_blocks)
        else:
            llm_html = "".join(
                _render_match_items(matches) for _run_num, matches in item.llm_matches_by_run
            )
    else:
        llm_html = '<p class="muted">No LLM match.</p>'

    meta_parts = [f"ID: <code>{escape(hf.human_finding_id)}</code>"]
    if hf.source_element.strip():
        meta_parts.append(f"Element: {escape(hf.source_element)}")
    meta_parts.append(f"Scope: {escape(_format_scope(hf))}")
    meta_parts.append(f"WCAG: {escape(_format_wcag(hf))}")

    return (
        f'<div class="finding-detail-panel">'
        f'<div class="detail-meta">{" · ".join(meta_parts)}</div>'
        f"{overlap_html}"
        f'<div class="detail-grid">'
        f'<div class="detail-section">'
        f"<h4>Programmatic Match Details</h4>"
        f"{prog_html}"
        f"</div>"
        f'<div class="detail-section">'
        f"<h4>LLM Match Details</h4>"
        f"{llm_html}"
        f"</div>"
        f"</div>"
        f"</div>"
    )


def _render_rates_table(
    report: EvaluationReport,
    primary_run: EvaluationRun | None,
    *,
    multi_run: bool,
) -> str:
    """Render the detection rates summary table for single-run or multi-run reports."""
    summary = report.series_summary
    if multi_run:
        rows: list[str] = []
        llm_stats = summary.llm_rate_stats
        overall_stats = summary.overall_rate_stats
        rows.append(
            f"<tr>"
            f'<th scope="row">LLM (non-programmatic)</th>'
            f'<td class="num">{_pct(llm_stats.mean) if llm_stats else "N/A"}</td>'
            f'<td class="num">{_pct(llm_stats.min) if llm_stats else "N/A"}</td>'
            f'<td class="num">{_pct(llm_stats.max) if llm_stats else "N/A"}</td>'
            f'<td class="num">{_pct(llm_stats.stdev) if llm_stats else "N/A"}</td>'
            f"</tr>"
        )
        rows.append(
            f"<tr>"
            f'<th scope="row">Overall</th>'
            f'<td class="num">{_pct(overall_stats.mean) if overall_stats else "N/A"}</td>'
            f'<td class="num">{_pct(overall_stats.min) if overall_stats else "N/A"}</td>'
            f'<td class="num">{_pct(overall_stats.max) if overall_stats else "N/A"}</td>'
            f'<td class="num">{_pct(overall_stats.stdev) if overall_stats else "N/A"}</td>'
            f"</tr>"
        )
        prog_val = _pct(summary.programmatic_rate)
        prog_sd = "0.0%" if summary.programmatic_rate is not None else "N/A"
        rows.append(
            f"<tr>"
            f'<th scope="row">Programmatic</th>'
            f'<td class="num">{prog_val}</td>'
            f'<td class="num">{prog_val}</td>'
            f'<td class="num">{prog_val}</td>'
            f'<td class="num">{prog_sd}</td>'
            f"</tr>"
        )
        return (
            '<table id="rates-table">'
            "<thead><tr>"
            '<th scope="col">Metric</th>'
            '<th scope="col" class="num">Mean</th>'
            '<th scope="col" class="num">Min</th>'
            '<th scope="col" class="num">Max</th>'
            '<th scope="col" class="num">Std Dev</th>'
            "</tr></thead>"
            f"<tbody>{''.join(rows)}</tbody>"
            "</table>"
        )

    score = primary_run.score if primary_run is not None else None
    llm_frac = (
        f"{score.llm_catches_on_non_programmatic}/{score.non_programmatic_findings}"
        if score is not None
        else "0/0"
    )
    prog_frac = f"{score.programmatic_catches}/{score.total_findings}" if score is not None else "0/0"
    overall_frac = f"{score.overall_catches}/{score.total_findings}" if score is not None else "0/0"
    return (
        '<table id="rates-table">'
        "<thead><tr>"
        '<th scope="col">Metric</th>'
        '<th scope="col" class="num">Rate</th>'
        '<th scope="col" class="num">Matched / Eligible</th>'
        "</tr></thead>"
        "<tbody>"
        f'<tr><th scope="row">LLM (non-programmatic)</th>'
        f'<td class="num">{_pct(score.llm_rate) if score else "N/A"}</td>'
        f'<td class="num">{llm_frac}</td></tr>'
        f'<tr><th scope="row">Programmatic</th>'
        f'<td class="num">{_pct(score.programmatic_rate) if score else "N/A"}</td>'
        f'<td class="num">{prog_frac}</td></tr>'
        f'<tr><th scope="row">Overall</th>'
        f'<td class="num">{_pct(score.overall_rate) if score else "N/A"}</td>'
        f'<td class="num">{overall_frac}</td></tr>'
        "</tbody>"
        "</table>"
    )


def _badge(text: str, kind: str) -> str:
    """Render a styled status badge span."""
    return f'<span class="badge badge-{kind}">{escape(text)}</span>'


def _frequency_badge(caught: int, total: int, *, multi_run: bool) -> str:
    """Render a catch-frequency or Caught/Missed badge for one finding."""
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
        return _badge(label, kind)
    return _badge("Caught", "ok") if caught > 0 else _badge("Miss", "miss")


_STYLES = """
    :root {
      color-scheme: light;
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      --bg: #ffffff;
      --surface: #f8fafc;
      --surface-accent: #eff6ff;
      --border: #d8dee4;
      --border-accent: #2563eb;
      --text: #111827;
      --muted: #4b5563;
      --ok-bg: #dcfce7;
      --ok-fg: #166534;
      --miss-bg: #fee2e2;
      --miss-fg: #991b1b;
      --partial-bg: #fef3c7;
      --partial-fg: #92400e;
      --neutral-bg: #f3f4f6;
      --neutral-fg: #374151;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0 auto;
      max-width: 1240px;
      padding: 1.75rem 1.25rem 3rem;
      color: var(--text);
      background: var(--bg);
      line-height: 1.5;
    }
    .skip-link {
      position: absolute;
      left: -9999px;
      top: 0;
      background: var(--text);
      color: #fff;
      padding: 0.5rem 0.75rem;
      z-index: 100;
    }
    .skip-link:focus { left: 1rem; top: 1rem; }
    header.report-header {
      border-bottom: 1px solid var(--border);
      padding-bottom: 1rem;
      margin-bottom: 1.5rem;
    }
    .header-top {
      display: flex;
      flex-wrap: wrap;
      align-items: flex-start;
      justify-content: space-between;
      gap: 1rem;
    }
    h1 { margin: 0 0 0.35rem; font-size: 1.7rem; line-height: 1.25; }
    h2 { margin: 2rem 0 0.75rem; font-size: 1.2rem; border-bottom: 1px solid var(--border); padding-bottom: 0.35rem; }
    h4 { margin: 0 0 0.4rem; font-size: 0.85rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }
    .meta { color: var(--muted); font-size: 0.9rem; margin: 0.25rem 0 0.75rem; }
    .section-nav { display: flex; flex-wrap: wrap; gap: 0.75rem; font-size: 0.9rem; margin-top: 0.5rem; }
    .section-nav a { color: #1d4ed8; text-decoration: none; }
    .section-nav a:hover { text-decoration: underline; }
    .notice {
      margin: 1rem 0 0;
      padding: 0.75rem 1rem;
      border: 1px solid #f59e0b;
      border-radius: 6px;
      background: #fffbeb;
      color: #78350f;
      font-size: 0.92rem;
    }
    .btn {
      font: inherit;
      font-size: 0.88rem;
      font-weight: 500;
      padding: 0.45rem 0.85rem;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: var(--surface);
      color: var(--text);
      cursor: pointer;
    }
    .btn:hover { background: #e5e7eb; }
    .cards {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 1rem;
      margin: 1.25rem 0 1.75rem;
    }
    .card {
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 1rem 1.25rem;
      background: var(--surface);
    }
    .card.headline {
      border: 2px solid var(--border-accent);
      background: var(--surface-accent);
    }
    .card-label {
      font-size: 0.8rem;
      font-weight: 600;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .card-value {
      font-size: 2rem;
      font-weight: 700;
      margin-top: 0.2rem;
      font-variant-numeric: tabular-nums;
      line-height: 1.2;
    }
    .card-sub { font-size: 0.86rem; color: var(--muted); margin-top: 0.3rem; }
    .table-scroll { overflow-x: auto; }
    table {
      width: 100%;
      border-collapse: collapse;
      margin: 0.75rem 0 1.25rem;
      font-size: 0.9rem;
    }
    th, td {
      border: 1px solid var(--border);
      padding: 0.55rem 0.7rem;
      text-align: left;
      vertical-align: top;
    }
    thead th { background: #f3f4f6; font-weight: 600; }
    tfoot th, tfoot td { background: var(--surface); font-weight: 600; }
    .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
    .nowrap { white-space: nowrap; }
    .muted { color: var(--muted); }
    code {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 0.84em;
      background: #f3f4f6;
      padding: 0.1rem 0.3rem;
      border-radius: 4px;
    }
    .badge {
      display: inline-block;
      padding: 0.15rem 0.5rem;
      border-radius: 999px;
      font-size: 0.8rem;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }
    .badge-ok { background: var(--ok-bg); color: var(--ok-fg); }
    .badge-miss { background: var(--miss-bg); color: var(--miss-fg); }
    .badge-partial { background: var(--partial-bg); color: var(--partial-fg); }
    .badge-neutral { background: var(--neutral-bg); color: var(--neutral-fg); }
    .section-header-row {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 0.75rem;
      margin: 2rem 0 0.5rem;
      border-bottom: 1px solid var(--border);
      padding-bottom: 0.35rem;
    }
    .section-header-row h2 { margin: 0; border-bottom: none; padding-bottom: 0; }
    .section-help { margin: 0.25rem 0 0.75rem; color: var(--muted); font-size: 0.9rem; }
    .issue-col { min-width: 320px; width: 52%; }
    details.finding-disclosure { margin: 0; }
    summary.finding-summary {
      cursor: pointer;
      list-style: disclosure-closed;
      font-weight: 600;
    }
    details.finding-disclosure[open] > summary.finding-summary {
      list-style: disclosure-open;
    }
    .issue-title { display: inline; }
    .issue-meta {
      display: block;
      font-weight: 400;
      font-size: 0.82rem;
      color: var(--muted);
      margin-top: 0.15rem;
    }
    .finding-detail-panel {
      margin-top: 0.7rem;
      padding: 0.75rem 0.9rem;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: var(--surface);
      font-weight: 400;
      font-size: 0.87rem;
    }
    .detail-meta { color: var(--muted); font-size: 0.82rem; margin-bottom: 0.6rem; }
    .overlap-note {
      margin: 0 0 0.65rem;
      padding: 0.45rem 0.65rem;
      border-left: 3px solid var(--border-accent);
      background: var(--surface-accent);
      font-size: 0.84rem;
    }
    .detail-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 0.85rem;
    }
    .detail-section p { margin: 0.2rem 0; }
    .run-match-group { margin-bottom: 0.6rem; }
    .run-match-label { font-weight: 600; font-size: 0.84rem; margin-bottom: 0.2rem; }
    .match-entry {
      padding: 0.45rem 0.55rem;
      border: 1px solid #e5e7eb;
      border-radius: 5px;
      background: #ffffff;
      margin-bottom: 0.45rem;
    }
    .match-header { margin-bottom: 0.2rem; word-break: break-word; }
    .match-url { font-weight: 600; }
    .match-reason, .match-notes { margin-top: 0.2rem; }
    @media print {
      body { margin: 0; max-width: none; padding: 0.5rem; font-size: 10pt; }
      .no-print, .section-nav, .skip-link { display: none !important; }
      .table-scroll { overflow: visible; }
      thead { display: table-header-group; }
      tr, .card, .finding-detail-panel { break-inside: avoid; }
      .card.headline { border-color: #111827; background: #ffffff; }
      .card, .finding-detail-panel, .match-entry { background: #ffffff; }
    }
"""

_SCRIPT = """
  (function () {
    var printBtn = document.getElementById("print-report");
    if (printBtn) {
      printBtn.addEventListener("click", function () { window.print(); });
    }
    var toggleBtn = document.getElementById("toggle-all-findings");
    function getDisclosures() {
      return Array.prototype.slice.call(document.querySelectorAll("details.finding-disclosure"));
    }
    function syncToggleLabel() {
      if (!toggleBtn) return;
      var items = getDisclosures();
      var allOpen = items.length > 0 && items.every(function (el) { return el.open; });
      toggleBtn.textContent = allOpen ? "Collapse all" : "Expand all";
      toggleBtn.setAttribute("aria-pressed", allOpen ? "true" : "false");
    }
    if (toggleBtn) {
      toggleBtn.addEventListener("click", function () {
        var items = getDisclosures();
        var shouldOpen = !items.every(function (el) { return el.open; });
        items.forEach(function (el) { el.open = shouldOpen; });
        syncToggleLabel();
      });
      getDisclosures().forEach(function (el) {
        el.addEventListener("toggle", syncToggleLabel);
      });
      syncToggleLabel();
    }
    var openedForPrint = [];
    window.addEventListener("beforeprint", function () {
      openedForPrint = [];
      getDisclosures().forEach(function (el) {
        if (!el.open) {
          el.open = true;
          openedForPrint.push(el);
        }
      });
    });
    window.addEventListener("afterprint", function () {
      openedForPrint.forEach(function (el) { el.open = false; });
      openedForPrint = [];
      syncToggleLabel();
    });
  })();
"""


def render_report(report: EvaluationReport) -> str:
    """Render an EvaluationReport as a single self-contained HTML document."""
    summary = report.series_summary
    completed_runs: list[EvaluationRun] = [
        r for r in report.runs if r.complete and r.score is not None
    ]
    primary_run = completed_runs[0] if completed_runs else None
    multi_run = report.requested_runs > 1 or summary.completed_runs > 1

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

    notice_html = ""
    if len(completed_runs) < report.requested_runs:
        notice_html = (
            f'<p class="notice" role="note">'
            f"<strong>{len(completed_runs)} of {report.requested_runs} runs completed.</strong> "
            f"Summary rates and catch frequencies cover completed runs only."
            f"</p>"
        )

    total_requests = sum(rc.requests for rc in report.role_costs)
    total_input_tokens = sum(rc.input_tokens for rc in report.role_costs)
    total_output_tokens = sum(rc.output_tokens for rc in report.role_costs)
    role_rows = "\n".join(
        f"<tr>"
        f'<th scope="row">{escape(rc.label)}</th>'
        f"<td><code>{escape(rc.model)}</code></td>"
        f'<td class="num">{rc.requests:,}</td>'
        f'<td class="num">{rc.input_tokens:,}</td>'
        f'<td class="num">{rc.output_tokens:,}</td>'
        f'<td class="num">{_usd(rc.estimated_cost_usd)}</td>'
        f"</tr>"
        for rc in report.role_costs
    )

    run_rows = "\n".join(
        f"<tr>"
        f'<th scope="row" class="nowrap">Run {run.run_number}</th>'
        f"<td>{_badge('Complete', 'ok') if run.complete else _badge('Incomplete', 'miss')}</td>"
        f'<td class="num">{_pct(run.score.programmatic_rate) if run.score else "N/A"}</td>'
        f'<td class="num">{_pct(run.score.llm_rate) if run.score else "N/A"}</td>'
        f'<td class="num">{_pct(run.score.overall_rate) if run.score else "N/A"}</td>'
        f'<td class="num">{_usd(run.llm_cost_usd)}</td>'
        f"<td>{escape(run.incomplete_reason or '')}</td>"
        f"</tr>"
        for run in report.runs
    )

    finding_rows_list: list[str] = []
    for item in summary.finding_summaries:
        hf = item.finding
        wcag_text = _format_wcag(hf)
        scope_text = _format_scope(hf)
        element_suffix = f" · {escape(hf.source_element)}" if hf.source_element.strip() else ""
        prog_badge = _badge("Caught", "ok") if item.programmatic_caught else _badge("Miss", "miss")
        llm_badge = _frequency_badge(
            item.llm_catch_count, item.completed_runs, multi_run=multi_run
        )
        overall_badge = _frequency_badge(
            item.overall_catch_count, item.completed_runs, multi_run=multi_run
        )
        detail_panel = _render_finding_detail_panel(item, multi_run=multi_run)
        finding_rows_list.append(
            f"<tr>"
            f'<td class="issue-col">'
            f'<details class="finding-disclosure">'
            f'<summary class="finding-summary">'
            f'<span class="issue-title">{escape(hf.problem)}</span>'
            f'<span class="issue-meta"><code>{escape(hf.human_finding_id)}</code>{element_suffix}</span>'
            f"</summary>"
            f"{detail_panel}"
            f"</details>"
            f"</td>"
            f'<td class="nowrap">{escape(wcag_text)}</td>'
            f'<td class="nowrap">{escape(scope_text)}</td>'
            f'<td class="nowrap">{prog_badge}</td>'
            f'<td class="nowrap">{llm_badge}</td>'
            f'<td class="nowrap">{overall_badge}</td>'
            f"</tr>"
        )
    finding_rows = "\n".join(finding_rows_list)
    rates_table_html = _render_rates_table(report, primary_run, multi_run=multi_run)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Model Evaluation Report — {escape(report.model)}</title>
  <style>{_STYLES}</style>
</head>
<body>
  <a class="skip-link" href="#main">Skip to report content</a>
  <header class="report-header">
    <div class="header-top">
      <div>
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
      </div>
      <button type="button" id="print-report" class="btn no-print">Print report</button>
    </div>
    {notice_html}
    <nav class="section-nav no-print" aria-label="Report sections">
      <a href="#price-performance">Price-to-Performance</a>
      <a href="#rates">Detection Rates</a>
      <a href="#cost">Cost by Role</a>
      <a href="#runs">Runs Summary</a>
      <a href="#findings">Granular Findings</a>
    </nav>
  </header>

  <main id="main">
    <section id="price-performance" class="cards" aria-label="Headline metrics">
      <div class="card headline">
        <div class="card-label">LLM Catch Rate</div>
        <div class="card-value">{llm_rate_str}</div>
        <div class="card-sub">{llm_sub}</div>
      </div>
      <div class="card headline">
        <div class="card-label">LLM Cost / Run</div>
        <div class="card-value">{llm_cost_per_run}</div>
        <div class="card-sub">Series total: {_usd(report.total_cost_usd)} / {_usd(report.max_cost_usd)} limit</div>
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

    <section id="rates" aria-labelledby="rates-heading">
      <h2 id="rates-heading">Detection Rates</h2>
      <div class="table-scroll">
        {rates_table_html}
      </div>
    </section>

    <section id="cost" aria-labelledby="cost-heading">
      <h2 id="cost-heading">Cost Breakdown by Role</h2>
      <div class="table-scroll">
        <table id="cost-table">
          <thead>
            <tr>
              <th scope="col">Role</th>
              <th scope="col">Model</th>
              <th scope="col" class="num">Requests</th>
              <th scope="col" class="num">Input Tokens</th>
              <th scope="col" class="num">Output Tokens</th>
              <th scope="col" class="num">Estimated Cost</th>
            </tr>
          </thead>
          <tbody>
            {role_rows}
          </tbody>
          <tfoot>
            <tr>
              <th scope="row" colspan="2">Total (Series)</th>
              <td class="num">{total_requests:,}</td>
              <td class="num">{total_input_tokens:,}</td>
              <td class="num">{total_output_tokens:,}</td>
              <td class="num">{_usd(report.total_cost_usd)}</td>
            </tr>
          </tfoot>
        </table>
      </div>
    </section>

    <section id="runs" aria-labelledby="runs-heading">
      <h2 id="runs-heading">Runs Summary</h2>
      <div class="table-scroll">
        <table id="runs-table">
          <thead>
            <tr>
              <th scope="col">Run</th>
              <th scope="col">Status</th>
              <th scope="col" class="num">Programmatic</th>
              <th scope="col" class="num">LLM</th>
              <th scope="col" class="num">Overall</th>
              <th scope="col" class="num">LLM Cost</th>
              <th scope="col">Notes</th>
            </tr>
          </thead>
          <tbody>
            {run_rows}
          </tbody>
        </table>
      </div>
    </section>

    <section id="findings" aria-labelledby="findings-heading">
      <div class="section-header-row">
        <h2 id="findings-heading">Granular Findings ({len(summary.finding_summaries)})</h2>
        <button type="button" id="toggle-all-findings" class="btn no-print">Expand all</button>
      </div>
      <p class="section-help">
        Expand any issue row to inspect programmatic match details, per-run LLM match IDs, match reasons, and review notes — including LLM matches on programmatically covered findings.
      </p>
      <div class="table-scroll">
        <table id="findings-table">
          <thead>
            <tr>
              <th scope="col" class="issue-col">Issue</th>
              <th scope="col">WCAG</th>
              <th scope="col">Scope</th>
              <th scope="col">Programmatic</th>
              <th scope="col">LLM</th>
              <th scope="col">Overall</th>
            </tr>
          </thead>
          <tbody>
            {finding_rows}
          </tbody>
        </table>
      </div>
    </section>
  </main>
  <script>{_SCRIPT}</script>
</body>
</html>
"""


def write_report(report: EvaluationReport, output_dir: Path) -> Path:
    """Write ONLY report.html into *output_dir* and return its path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.html"
    report_path.write_text(render_report(report), encoding="utf-8")
    return report_path
