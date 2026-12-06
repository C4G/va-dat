"""In-memory automated evaluation runner and scoring."""

from __future__ import annotations

import copy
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
from processing_scripts.llm_preprocessing.forms_checklist_02 import extract as cl02_extract
from processing_scripts.llm_preprocessing.nontext_checklist_03 import extract as cl03_extract
from processing_scripts.llm_preprocessing.semantic_checklist_01 import extract as cl01_extract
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
from vision_aid.evaluation.report import write_report
from vision_aid.evaluation.schemas import (
    EvaluationReport,
    EvaluationRun,
    FindingEvaluation,
    FindingPageMatch,
    HumanAudit,
    HumanFinding,
    MatchDecision,
    RoleCost,
    RunScore,
    ToolFinding,
)
from vision_aid.evaluation.snapshots import load_snapshots

DEFAULT_MODEL = "claude-haiku-5-5"

_ROLE_LABELS = (
    ("programmatic_matcher", "Programmatic Matcher"),
    ("model_under_test", "Model Under Test"),
    ("llm_matcher", "LLM Matcher"),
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
            prog_dec = prog_decisions.get(hid)
            if prog_dec is not None and (prog_dec.matched or prog_dec.review_notes):
                prog_matches_by_id.setdefault(hid, []).append(
                    FindingPageMatch(
                        page_url=url,
                        finding_ids=prog_dec.finding_ids,
                        match_reason=prog_dec.match_reason,
                        review_notes=prog_dec.review_notes,
                    )
                )
            llm_dec = llm_decisions.get(hid)
            if llm_dec is not None and (llm_dec.matched or llm_dec.review_notes):
                llm_matches_by_id.setdefault(hid, []).append(
                    FindingPageMatch(
                        page_url=url,
                        finding_ids=llm_dec.finding_ids,
                        match_reason=llm_dec.match_reason,
                        review_notes=llm_dec.review_notes,
                    )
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


def _create_evaluation_dir(output_root: Path, model: str, now: datetime) -> Path:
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
    models_by_role = {
        "programmatic_matcher": matcher_model,
        "model_under_test": model,
        "llm_matcher": matcher_model,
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
) -> EvaluationRun:
    llm_cost_before = budget.cost_for("model_under_test")
    matcher_cost_before = budget.cost_for("llm_matcher")
    llm_decisions_by_url: dict[str, dict[str, MatchDecision]] = {}
    run_id = f"run-{run_number}"

    try:
        for page in prepared_pages:
            page_findings: list[ToolFinding] = []
            for prompt_name, prompt_text in page.prompts:
                budget.check_before_request("model_under_test")
                try:
                    result = model_client.call(prompt_text)
                except Exception as exc:
                    result = {
                        "success": False,
                        "response": None,
                        "usage": {},
                        "error": str(exc),
                    }
                budget.record("model_under_test", model, result.get("usage"))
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
                page_findings.extend(normalized.findings)

            llm_decisions_by_url[page.page_url] = matcher.match_page(
                role="llm_matcher",
                source="llm",
                page_url=page.page_url,
                human_findings=audits_by_url[page.page_url].human_findings,
                candidate_findings=page_findings,
                page_evidence=page.page_evidence,
            )
    except (CostLimitReached, MatcherFailure, RuntimeError) as exc:
        return EvaluationRun(
            run_number=run_number,
            complete=False,
            incomplete_reason=str(exc),
            score=None,
            findings=(),
            llm_cost_usd=budget.cost_for("model_under_test") - llm_cost_before,
            llm_matcher_cost_usd=budget.cost_for("llm_matcher") - matcher_cost_before,
        )

    score, findings = score_run(
        page_urls=[page.page_url for page in prepared_pages],
        audits_by_url=audits_by_url,
        programmatic_decisions_by_url=programmatic_decisions_by_url,
        llm_decisions_by_url=llm_decisions_by_url,
    )
    return EvaluationRun(
        run_number=run_number,
        complete=True,
        incomplete_reason=None,
        score=score,
        findings=findings,
        llm_cost_usd=budget.cost_for("model_under_test") - llm_cost_before,
        llm_matcher_cost_usd=budget.cost_for("llm_matcher") - matcher_cost_before,
    )


def run_evaluation(
    *,
    snapshots_path: Path,
    human_audit_path: Path,
    model: str = DEFAULT_MODEL,
    matcher_model: str = DEFAULT_MATCHER_MODEL,
    max_cost_usd: Decimal,
    output_root: Path,
    schedule: PriceSchedule | None = None,
) -> tuple[EvaluationReport, Path]:
    """Execute an automated evaluation run and write ONLY report.html."""
    if model not in MODEL_PRESETS:
        raise ValueError(f"Unsupported model preset: {model!r}")
    if matcher_model not in MODEL_PRESETS:
        raise ValueError(f"Unsupported matcher model preset: {matcher_model!r}")

    price_schedule = schedule or PriceSchedule.load(DEFAULT_SCHEDULE)
    # Validate pricing exists for both models before spending anything.
    price_schedule.model_rates(model)
    price_schedule.model_rates(matcher_model)

    page_html_by_url = load_snapshots(snapshots_path)
    snapshots_dir = snapshots_path if snapshots_path.is_dir() else snapshots_path.parent
    audits_by_url = import_all_human_findings(human_audit_path)

    missing_urls = [url for url in page_html_by_url if url not in audits_by_url]
    if missing_urls:
        raise ValueError(
            "Snapshot URLs not found in human audit workbook: " + ", ".join(missing_urls)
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
    runs: list[EvaluationRun] = []

    try:
        programmatic_decisions_by_url, reused_urls, built_urls = resolve_programmatic_matches(
            snapshots_dir=snapshots_dir,
            page_html_by_url=page_html_by_url,
            audits_by_url=audits_by_url,
            matcher=matcher,
        )
    except (CostLimitReached, MatcherFailure) as exc:
        runs.append(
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
        runs.append(
            _execute_single_run(
                run_number=1,
                model=model,
                model_client=model_client,
                matcher=matcher,
                budget=budget,
                prepared_pages=prepared_pages,
                audits_by_url=audits_by_url,
                programmatic_decisions_by_url=programmatic_decisions_by_url,
            )
        )

    now = datetime.now(UTC)
    eval_dir = _create_evaluation_dir(output_root, model, now)
    report = EvaluationReport(
        generated_at=now.isoformat(timespec="seconds"),
        model=model,
        matcher_model=matcher_model,
        human_audit_filename=human_audit_path.name,
        snapshots_dir=str(snapshots_dir.resolve()),
        page_urls=tuple(page_html_by_url.keys()),
        requested_runs=1,
        max_cost_usd=max_cost_usd,
        pricing_version=price_schedule.version,
        runs=tuple(runs),
        role_costs=_build_role_costs(budget, model=model, matcher_model=matcher_model),
        total_cost_usd=budget.total_cost,
        programmatic_cache_reused_urls=tuple(reused_urls),
        programmatic_cache_built_urls=tuple(built_urls),
    )
    report_path = write_report(report, eval_dir)
    return report, report_path
