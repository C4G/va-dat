"""In-memory automated evaluation runner and scoring."""

from __future__ import annotations

import copy
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from processing_scripts.llm.filters import (
    apply_cl01_filters,
    apply_cl02_filters,
    apply_cl03_filters,
    build_filter_flags,
)
from processing_scripts.llm.registry import PROMPT_REGISTRY
from processing_scripts.llm.slicers import get_slicer, is_empty_slice
from processing_scripts.llm.templates import fill_template
from processing_scripts.llm_client.presets import MODEL_PRESETS
from processing_scripts.llm_client.request import LLMRequestClient
from processing_scripts.llm_preprocessing.forms_checklist_02 import (
    extract as cl02_extract,
)
from processing_scripts.llm_preprocessing.nontext_checklist_03 import (
    extract as cl03_extract,
)
from processing_scripts.llm_preprocessing.semantic_checklist_01 import (
    extract as cl01_extract,
)
from vision_aid.evaluation.human_audit import import_all_human_findings
from vision_aid.evaluation.matcher import DEFAULT_MATCHER_MODEL, Matcher, MatcherFailure
from vision_aid.evaluation.normalization import normalize_prompt_response
from vision_aid.evaluation.pricing import (
    DEFAULT_SCHEDULE,
    BudgetTracker,
    CostLimitReached,
    PriceSchedule,
    api_key_for,
)
from vision_aid.evaluation.programmatic import (
    resolve_programmatic_matches,
    run_programmatic_checks,
)
from vision_aid.evaluation.reporting import write_report
from vision_aid.evaluation.schemas import (
    EvaluationReport,
    EvaluationRole,
    EvaluationRun,
    FindingEvaluation,
    FindingPageMatch,
    FindingSeriesSummary,
    HumanAudit,
    HumanFinding,
    MatchDecision,
    RateStats,
    RoleCost,
    RunScore,
    SeriesSummary,
    ToolFinding,
)
from vision_aid.evaluation.snapshots import load_snapshots

DEFAULT_MODEL = "claude-haiku-5-5"

_ROLE_LABELS = (
    (EvaluationRole.PROGRAMMATIC_MATCHER, "Programmatic Matcher"),
    (EvaluationRole.MODEL_UNDER_TEST, "Model Under Test"),
    (EvaluationRole.LLM_MATCHER, "LLM Matcher"),
)


@dataclass(frozen=True)
class PreparedPage:
    """In-memory prompts and extracted page structure evidence for one snapshot."""

    page_url: str
    prompts: tuple[tuple[str, str], ...]
    page_evidence: dict[str, Any]


def prepare_page_inputs(page_url: str, html_path: Path) -> PreparedPage:
    """Run va-dat extraction, Pass 1 filtering, and prompt building entirely in memory."""
    sem_findings, form_findings, ntext_findings, _ = run_programmatic_checks(
        html_path,
        page_url=page_url,
    )
    html_str = str(html_path)
    cl01_payload = cl01_extract(html_str)
    cl02_payload = cl02_extract(html_str)
    cl03_payload = cl03_extract(html_str)

    page_evidence = {
        "cl01_payload": copy.deepcopy(cl01_payload),
        "cl02_payload": copy.deepcopy(cl02_payload),
        "cl03_payload": copy.deepcopy(cl03_payload),
    }

    filter_flags = build_filter_flags(sem_findings, form_findings, ntext_findings)
    payloads = {
        "CL01": apply_cl01_filters(cl01_payload, filter_flags),
        "CL02": apply_cl02_filters(cl02_payload, filter_flags),
        "CL03": apply_cl03_filters(cl03_payload, filter_flags),
    }

    prompts: list[tuple[str, str]] = []
    for spec in PROMPT_REGISTRY:
        if spec.is_summary:
            continue
        if spec.name in filter_flags["skip_prompts"]:
            continue
        slicer_fn = get_slicer(spec.payload_slicer)
        payload_json = slicer_fn(payloads[spec.checklist])
        if spec.skip_if_empty and is_empty_slice(payload_json):
            continue
        prompts.append((spec.name, fill_template(spec, payload_json)))

    return PreparedPage(
        page_url=page_url,
        prompts=tuple(prompts),
        page_evidence=page_evidence,
    )


def _append_page_match(
    matches_by_id: dict[str, list[FindingPageMatch]],
    *,
    human_finding_id: str,
    page_url: str,
    decision: MatchDecision | None,
) -> None:
    """Record a matched or annotated decision for one human finding on one page."""
    if decision is not None and (decision.matched or decision.review_notes):
        matches_by_id.setdefault(human_finding_id, []).append(
            FindingPageMatch(
                page_url=page_url,
                finding_ids=decision.finding_ids,
                match_reason=decision.match_reason,
                review_notes=decision.review_notes,
            )
        )


def score_run(
    *,
    page_urls: Sequence[str],
    audits_by_url: dict[str, HumanAudit],
    programmatic_decisions_by_url: dict[str, dict[str, MatchDecision]],
    llm_decisions_by_url: dict[str, dict[str, MatchDecision]],
) -> tuple[RunScore, tuple[FindingEvaluation, ...]]:
    """Compute Programmatic, LLM, and Overall catch rates across evaluated pages.

    Each original human finding (including Global findings evaluated on every page)
    is counted once per run; a finding is caught by a source if matched on any page.
    """
    unique_findings: dict[str, HumanFinding] = {}
    prog_matches_by_id: dict[str, list[FindingPageMatch]] = {}
    llm_matches_by_id: dict[str, list[FindingPageMatch]] = {}

    for url in page_urls:
        prog_decisions = programmatic_decisions_by_url.get(url, {})
        llm_decisions = llm_decisions_by_url.get(url, {})
        for hf in audits_by_url[url].human_findings:
            hid = hf.human_finding_id
            unique_findings.setdefault(hid, hf)
            _append_page_match(
                prog_matches_by_id,
                human_finding_id=hid,
                page_url=url,
                decision=prog_decisions.get(hid),
            )
            _append_page_match(
                llm_matches_by_id,
                human_finding_id=hid,
                page_url=url,
                decision=llm_decisions.get(hid),
            )

    evaluations: list[FindingEvaluation] = []
    programmatic_catches = 0
    non_programmatic_count = 0
    llm_catches_on_non_programmatic = 0
    llm_total_catches = 0
    overall_catches = 0

    for hid, hf in unique_findings.items():
        prog_matches = tuple(prog_matches_by_id.get(hid, ()))
        llm_matches = tuple(llm_matches_by_id.get(hid, ()))
        prog_caught = any(m.finding_ids for m in prog_matches)
        llm_caught = any(m.finding_ids for m in llm_matches)
        overall_caught = prog_caught or llm_caught

        if prog_caught:
            programmatic_catches += 1
        else:
            non_programmatic_count += 1
            if llm_caught:
                llm_catches_on_non_programmatic += 1
        if llm_caught:
            llm_total_catches += 1
        if overall_caught:
            overall_catches += 1

        evaluations.append(
            FindingEvaluation(
                finding=hf,
                programmatic_caught=prog_caught,
                llm_caught=llm_caught,
                overall_caught=overall_caught,
                programmatic_matches=prog_matches,
                llm_matches=llm_matches,
            )
        )

    total = len(unique_findings)
    score = RunScore(
        total_findings=total,
        programmatic_catches=programmatic_catches,
        programmatic_rate=(programmatic_catches / total) if total else 0.0,
        non_programmatic_findings=non_programmatic_count,
        llm_catches_on_non_programmatic=llm_catches_on_non_programmatic,
        llm_rate=(
            llm_catches_on_non_programmatic / non_programmatic_count
            if non_programmatic_count
            else None
        ),
        llm_total_catches=llm_total_catches,
        overall_catches=overall_catches,
        overall_rate=(overall_catches / total) if total else 0.0,
    )
    return score, tuple(evaluations)


def _compute_rate_stats(values: Sequence[float]) -> RateStats | None:
    """Compute mean, min, max, and sample standard deviation for a non-empty rate series."""
    if not values:
        return None
    return RateStats(
        mean=statistics.mean(values),
        min=min(values),
        max=max(values),
        stdev=statistics.stdev(values) if len(values) >= 2 else None,
        sample_size=len(values),
    )


def summarize_series(runs: Sequence[EvaluationRun]) -> SeriesSummary:
    """Aggregate multi-run statistics and per-finding catch frequencies over completed runs."""
    completed = [r for r in runs if r.complete and r.score is not None]
    if not completed:
        return SeriesSummary(
            completed_runs=0,
            programmatic_rate=None,
            llm_rate_stats=None,
            overall_rate_stats=None,
            mean_llm_cost_usd=Decimal(0),
            finding_summaries=(),
        )

    llm_rates = [
        r.score.llm_rate
        for r in completed
        if r.score is not None and r.score.llm_rate is not None
    ]
    overall_rates = [r.score.overall_rate for r in completed if r.score is not None]
    prog_rate = (
        completed[0].score.programmatic_rate if completed[0].score is not None else None
    )
    mean_llm_cost = sum((r.llm_cost_usd for r in completed), Decimal(0)) / Decimal(
        len(completed)
    )

    finding_order: list[str] = []
    finding_meta: dict[
        str, tuple[HumanFinding, bool, tuple[FindingPageMatch, ...]]
    ] = {}
    llm_counts: dict[str, int] = {}
    overall_counts: dict[str, int] = {}
    llm_matches_by_run: dict[str, list[tuple[int, tuple[FindingPageMatch, ...]]]] = {}

    for run in completed:
        for item in run.findings:
            hid = item.finding.human_finding_id
            if hid not in finding_meta:
                finding_order.append(hid)
                finding_meta[hid] = (
                    item.finding,
                    item.programmatic_caught,
                    item.programmatic_matches,
                )
                llm_counts[hid] = 0
                overall_counts[hid] = 0
                llm_matches_by_run[hid] = []
            if item.llm_caught:
                llm_counts[hid] += 1
            if item.overall_caught:
                overall_counts[hid] += 1
            if item.llm_matches:
                llm_matches_by_run[hid].append((run.run_number, item.llm_matches))

    finding_summaries = tuple(
        FindingSeriesSummary(
            finding=finding_meta[hid][0],
            programmatic_caught=finding_meta[hid][1],
            programmatic_matches=finding_meta[hid][2],
            completed_runs=len(completed),
            llm_catch_count=llm_counts[hid],
            overall_catch_count=overall_counts[hid],
            llm_matches_by_run=tuple(llm_matches_by_run[hid]),
        )
        for hid in finding_order
    )

    return SeriesSummary(
        completed_runs=len(completed),
        programmatic_rate=prog_rate,
        llm_rate_stats=_compute_rate_stats(llm_rates),
        overall_rate_stats=_compute_rate_stats(overall_rates),
        mean_llm_cost_usd=mean_llm_cost,
        finding_summaries=finding_summaries,
    )


def _create_evaluation_dir(output_root: Path, model: str, now: datetime) -> Path:
    """Create a unique timestamped directory for one evaluation report."""
    output_root.mkdir(parents=True, exist_ok=True)
    slug = f"{now.strftime('%Y%m%d-%H%M%S')}-{model}"
    candidate = output_root / slug
    suffix = 1
    while candidate.exists():
        candidate = output_root / f"{slug}-{suffix:02d}"
        suffix += 1
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def _build_role_costs(
    budget: BudgetTracker,
    *,
    model: str,
    matcher_model: str,
) -> tuple[RoleCost, ...]:
    """Assemble per-role token and USD cost summaries from the shared budget tracker."""
    models_by_role = {
        EvaluationRole.PROGRAMMATIC_MATCHER: matcher_model,
        EvaluationRole.MODEL_UNDER_TEST: model,
        EvaluationRole.LLM_MATCHER: matcher_model,
    }
    costs: list[RoleCost] = []
    for role, label in _ROLE_LABELS:
        usage = budget.usage_for(role)
        costs.append(
            RoleCost(
                role=role,
                label=label,
                model=models_by_role[role],
                requests=budget.requests_for(role),
                input_tokens=usage["input_tokens"],
                cached_input_tokens=usage["cached_input_tokens"],
                cache_creation_input_tokens=usage["cache_creation_input_tokens"],
                output_tokens=usage["output_tokens"],
                estimated_cost_usd=budget.cost_for(role),
            )
        )
    return tuple(costs)


def _execute_single_run(
    *,
    run_number: int,
    model: str,
    model_client: LLMRequestClient,
    matcher: Matcher,
    budget: BudgetTracker,
    prepared_pages: Sequence[PreparedPage],
    audits_by_url: dict[str, HumanAudit],
    programmatic_decisions_by_url: dict[str, dict[str, MatchDecision]],
) -> tuple[EvaluationRun, bool]:
    """Execute one full model-under-test and LLM-matcher pass across all target pages."""
    llm_cost_before = budget.cost_for(EvaluationRole.MODEL_UNDER_TEST)
    matcher_cost_before = budget.cost_for(EvaluationRole.LLM_MATCHER)
    llm_decisions_by_url: dict[str, dict[str, MatchDecision]] = {}
    run_id = f"run-{run_number}"

    try:
        for page in prepared_pages:
            page_findings: list[ToolFinding] = []
            for prompt_name, prompt_text in page.prompts:
                result = budget.call_client(
                    role=EvaluationRole.MODEL_UNDER_TEST,
                    model=model,
                    client=model_client,
                    prompt=prompt_text,
                )
                if not result.get("success"):
                    raise RuntimeError(
                        f"Model request failed on {page.page_url} ({prompt_name}): "
                        f"{result.get('error') or 'unknown error'}"
                    )
                normalized = normalize_prompt_response(
                    prompt_name,
                    str(result.get("response") or ""),
                    run_id=run_id,
                    model=model,
                    page_url=page.page_url,
                )
                if normalized.parse_status == "malformed":
                    raise RuntimeError(
                        f"Unparseable model response on {page.page_url} ({prompt_name}): "
                        f"{normalized.error or 'malformed response'}"
                    )
                page_findings.extend(normalized.findings)

            llm_decisions_by_url[page.page_url] = matcher.match_page(
                role=EvaluationRole.LLM_MATCHER,
                source="llm",
                page_url=page.page_url,
                human_findings=audits_by_url[page.page_url].human_findings,
                candidate_findings=page_findings,
                page_evidence=page.page_evidence,
            )
    except (CostLimitReached, MatcherFailure, RuntimeError) as exc:
        return (
            EvaluationRun(
                run_number=run_number,
                complete=False,
                incomplete_reason=str(exc),
                score=None,
                findings=(),
                llm_cost_usd=budget.cost_for(EvaluationRole.MODEL_UNDER_TEST)
                - llm_cost_before,
                llm_matcher_cost_usd=budget.cost_for(EvaluationRole.LLM_MATCHER)
                - matcher_cost_before,
            ),
            isinstance(exc, CostLimitReached),
        )

    score, findings = score_run(
        page_urls=[page.page_url for page in prepared_pages],
        audits_by_url=audits_by_url,
        programmatic_decisions_by_url=programmatic_decisions_by_url,
        llm_decisions_by_url=llm_decisions_by_url,
    )
    return (
        EvaluationRun(
            run_number=run_number,
            complete=True,
            incomplete_reason=None,
            score=score,
            findings=findings,
            llm_cost_usd=budget.cost_for(EvaluationRole.MODEL_UNDER_TEST)
            - llm_cost_before,
            llm_matcher_cost_usd=budget.cost_for(EvaluationRole.LLM_MATCHER)
            - matcher_cost_before,
        ),
        False,
    )


def select_target_urls(
    available_urls: Sequence[str],
    requested_urls: Sequence[str] | None,
) -> tuple[str, ...]:
    """Validate and select target URLs, rejecting any unknown --url before spending."""
    if not requested_urls:
        return tuple(available_urls)
    available_set = set(available_urls)
    deduped = tuple(dict.fromkeys(url.strip() for url in requested_urls))
    unknown = [url for url in deduped if url not in available_set]
    if unknown:
        raise ValueError("Unknown --url value(s): " + ", ".join(unknown))
    return deduped


def run_evaluation(
    *,
    snapshots_path: Path,
    human_audit_path: Path,
    model: str = DEFAULT_MODEL,
    matcher_model: str = DEFAULT_MATCHER_MODEL,
    runs: int = 1,
    urls: Sequence[str] | None = None,
    max_cost_usd: Decimal,
    output_root: Path,
    schedule: PriceSchedule | None = None,
) -> tuple[EvaluationReport, Path]:
    """Execute an automated evaluation series and write ONLY report.html."""
    if runs < 1:
        raise ValueError("Run count must be an integer >= 1")
    if model not in MODEL_PRESETS:
        raise ValueError(f"Unsupported model preset: {model!r}")
    if matcher_model not in MODEL_PRESETS:
        raise ValueError(f"Unsupported matcher model preset: {matcher_model!r}")

    price_schedule = schedule or PriceSchedule.load(DEFAULT_SCHEDULE)
    # Validate pricing exists for both models before spending anything.
    price_schedule.model_rates(model)
    price_schedule.model_rates(matcher_model)

    all_page_html_by_url = load_snapshots(snapshots_path)
    selected_urls = select_target_urls(tuple(all_page_html_by_url.keys()), urls)
    page_html_by_url = {url: all_page_html_by_url[url] for url in selected_urls}
    snapshots_dir = snapshots_path if snapshots_path.is_dir() else snapshots_path.parent
    audits_by_url = import_all_human_findings(human_audit_path)

    missing_urls = [url for url in page_html_by_url if url not in audits_by_url]
    if missing_urls:
        raise ValueError(
            "Snapshot URLs not found in human audit: " + ", ".join(missing_urls)
        )

    model_api_key = api_key_for(model)
    matcher_api_key = api_key_for(matcher_model)

    budget = BudgetTracker(price_schedule, max_cost_usd)
    matcher = Matcher(model=matcher_model, api_key=matcher_api_key, budget=budget)
    model_client = LLMRequestClient(
        api_key=model_api_key,
        request_config=MODEL_PRESETS[model],
        max_retries=0,
    )

    reused_urls: list[str] = []
    built_urls: list[str] = []
    run_results: list[EvaluationRun] = []

    try:
        programmatic_decisions_by_url, reused_urls, built_urls = (
            resolve_programmatic_matches(
                snapshots_dir=snapshots_dir,
                page_html_by_url=page_html_by_url,
                audits_by_url=audits_by_url,
                matcher=matcher,
            )
        )
    except (CostLimitReached, MatcherFailure) as exc:
        run_results.append(
            EvaluationRun(
                run_number=1,
                complete=False,
                incomplete_reason=str(exc),
                score=None,
                findings=(),
                llm_cost_usd=Decimal(0),
                llm_matcher_cost_usd=Decimal(0),
            )
        )
    else:
        prepared_pages = tuple(
            prepare_page_inputs(url, html_path)
            for url, html_path in page_html_by_url.items()
        )
        for run_number in range(1, runs + 1):
            run_outcome, stopped_by_budget = _execute_single_run(
                run_number=run_number,
                model=model,
                model_client=model_client,
                matcher=matcher,
                budget=budget,
                prepared_pages=prepared_pages,
                audits_by_url=audits_by_url,
                programmatic_decisions_by_url=programmatic_decisions_by_url,
            )
            run_results.append(run_outcome)
            if stopped_by_budget:
                break

    now = datetime.now(UTC)
    eval_dir = _create_evaluation_dir(output_root, model, now)
    series_summary = summarize_series(run_results)
    report = EvaluationReport(
        generated_at=now.isoformat(timespec="seconds"),
        model=model,
        matcher_model=matcher_model,
        human_audit_filename=human_audit_path.name,
        snapshots_dir=str(snapshots_dir.resolve()),
        page_urls=tuple(page_html_by_url.keys()),
        requested_runs=runs,
        max_cost_usd=max_cost_usd,
        pricing_version=price_schedule.version,
        runs=tuple(run_results),
        role_costs=_build_role_costs(budget, model=model, matcher_model=matcher_model),
        total_cost_usd=budget.total_cost,
        programmatic_cache_reused_urls=tuple(reused_urls),
        programmatic_cache_built_urls=tuple(built_urls),
        series_summary=series_summary,
    )
    report_path = write_report(report, eval_dir)
    return report, report_path
