"""In-memory automated evaluation runner, programmatic cache, and scoring."""

from __future__ import annotations

import copy
import json
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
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
from processing_scripts.llm_preprocessing.forms_checklist_02 import (
    extract as cl02_extract,
)
from processing_scripts.llm_preprocessing.nontext_checklist_03 import (
    extract as cl03_extract,
)
from processing_scripts.llm_preprocessing.semantic_checklist_01 import (
    extract as cl01_extract,
)
from processing_scripts.programmatic.forms_checklist_02 import audit_forms
from processing_scripts.programmatic.nontext_checklist_03 import audit_nontext
from processing_scripts.programmatic.semantic_checklist_01 import audit_html_file
from vision_aid.evaluation.inputs import (
    HumanFinding,
    capture_snapshots,
    load_human_findings,
    load_snapshots,
)
from vision_aid.evaluation.matcher import (
    DEFAULT_MATCHER_MODEL,
    MatchDecision,
    MatcherFailure,
    match_page,
)
from vision_aid.evaluation.normalization import (
    normalize_programmatic_findings,
    normalize_prompt_response,
)
from vision_aid.evaluation.pricing import BudgetTracker, CostLimitReached, format_usd
from vision_aid.evaluation.report import write_report

DEFAULT_MODEL = "claude-haiku-5-5"
PROGRAMMATIC_CACHE_FILENAME = "programmatic-matches.json"


@dataclass(frozen=True)
class PreparedPage:
    """In-memory prompts, page evidence, and programmatic findings for one snapshot."""

    page_url: str
    prompts: tuple[tuple[str, str], ...]
    page_evidence: dict[str, Any]
    programmatic_findings: tuple[dict[str, Any], ...]


def prepare_page_inputs(page_url: str, html_path: Path) -> PreparedPage:
    """Run programmatic checks, va-dat extraction, filtering, and prompt building once."""
    html_str = str(html_path)
    sem_findings = audit_html_file(html_str)
    form_findings = audit_forms(html_str)
    ntext_findings = audit_nontext(html_str)
    programmatic_findings = normalize_programmatic_findings(
        sem_findings + form_findings + ntext_findings
    )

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
        if spec.is_summary or spec.name in filter_flags["skip_prompts"]:
            continue
        payload_json = get_slicer(spec.payload_slicer)(payloads[spec.checklist])
        if spec.skip_if_empty and is_empty_slice(payload_json):
            continue
        prompts.append((spec.name, fill_template(spec, payload_json)))

    return PreparedPage(
        page_url=page_url,
        prompts=tuple(prompts),
        page_evidence=page_evidence,
        programmatic_findings=programmatic_findings,
    )


def _resolve_programmatic_matches(
    *,
    snapshots_dir: Path,
    prepared_pages: Sequence[PreparedPage],
    audits_by_url: dict[str, tuple[HumanFinding, ...]],
    budget: BudgetTracker,
    matcher_model: str,
) -> dict[str, dict[str, MatchDecision]]:
    """Load cached programmatic matches per URL and populate missing URLs lazily."""
    cache_path = snapshots_dir / PROGRAMMATIC_CACHE_FILENAME
    if cache_path.is_file():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cache, dict) or not isinstance(cache.get("pages"), dict):
            raise TypeError(f"Invalid programmatic match cache format: {cache_path}")
    else:
        cache = {"pages": {}}

    pages_cache: dict[str, Any] = cache["pages"]
    decisions_by_url: dict[str, dict[str, MatchDecision]] = {}

    for page in prepared_pages:
        if page.page_url in pages_cache:
            raw_decisions = pages_cache[page.page_url].get("decisions")
            if not isinstance(raw_decisions, dict):
                raise TypeError("Cached programmatic page entry is missing 'decisions'")
            decisions_by_url[page.page_url] = {
                hid: MatchDecision(
                    human_finding_id=hid,
                    finding_ids=tuple(item.get("finding_ids") or ()),
                    match_reason=str(item.get("match_reason") or ""),
                    review_notes=str(item.get("review_notes") or ""),
                )
                for hid, item in raw_decisions.items()
            }
            continue

        decisions = match_page(
            budget=budget,
            model=matcher_model,
            role="programmatic_matcher",
            source="programmatic",
            page_url=page.page_url,
            human_findings=audits_by_url[page.page_url],
            candidate_findings=page.programmatic_findings,
        )
        pages_cache[page.page_url] = {
            "matcher_model": matcher_model,
            "decisions": {
                hid: {
                    "finding_ids": list(dec.finding_ids),
                    "match_reason": dec.match_reason,
                    "review_notes": dec.review_notes,
                }
                for hid, dec in decisions.items()
            },
        }
        decisions_by_url[page.page_url] = decisions
        cache_path.write_text(
            json.dumps(cache, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    return decisions_by_url


def _collect_matches_by_id(
    page_urls: Sequence[str],
    audits_by_url: dict[str, tuple[HumanFinding, ...]],
    decisions_by_url: dict[str, dict[str, MatchDecision]],
) -> dict[str, tuple[MatchDecision, ...]]:
    """Collect matched or annotated decisions per human_finding_id with page_url attached."""
    grouped: dict[str, list[MatchDecision]] = {}
    for url in page_urls:
        decisions = decisions_by_url.get(url, {})
        for hf in audits_by_url[url]:
            dec = decisions.get(hf.human_finding_id)
            if dec is not None and (dec.matched or dec.review_notes):
                grouped.setdefault(hf.human_finding_id, []).append(
                    replace(dec, page_url=url)
                )
    return {hid: tuple(items) for hid, items in grouped.items()}


def _score_run(
    unique_findings: dict[str, HumanFinding],
    prog_caught_ids: set[str],
    llm_matches_by_id: dict[str, tuple[MatchDecision, ...]],
) -> dict[str, Any]:
    """Compute Programmatic, LLM, and Overall catch rates for one completed run."""
    total = len(unique_findings)
    prog_catches = len(prog_caught_ids)
    non_prog = total - prog_catches
    llm_on_non_prog = 0
    overall_catches = 0

    for hid in unique_findings:
        prog_caught = hid in prog_caught_ids
        llm_caught = any(m.matched for m in llm_matches_by_id.get(hid, ()))
        if not prog_caught and llm_caught:
            llm_on_non_prog += 1
        if prog_caught or llm_caught:
            overall_catches += 1

    return {
        "total_findings": total,
        "programmatic_catches": prog_catches,
        "non_programmatic_findings": non_prog,
        "llm_catches_on_non_programmatic": llm_on_non_prog,
        "llm_rate": (llm_on_non_prog / non_prog) if non_prog else None,
        "overall_catches": overall_catches,
        "overall_rate": (overall_catches / total) if total else 0.0,
    }


def _rate_stats(values: Sequence[float]) -> dict[str, Any] | None:
    if not values:
        return None
    return {
        "mean": statistics.mean(values),
        "min": min(values),
        "max": max(values),
        "stdev": statistics.stdev(values) if len(values) >= 2 else None,
        "sample_size": len(values),
    }


def _summarize_series(
    runs: Sequence[dict[str, Any]],
    unique_findings: dict[str, HumanFinding],
    prog_matches_by_id: dict[str, tuple[MatchDecision, ...]],
    llm_matches_per_run: Sequence[tuple[int, dict[str, tuple[MatchDecision, ...]]]],
) -> dict[str, Any]:
    """Aggregate multi-run statistics and per-finding catch frequencies."""
    completed = [r for r in runs if r["complete"] and r["score"] is not None]
    if not completed:
        return {
            "completed_runs": 0,
            "llm_rate_stats": None,
            "overall_rate_stats": None,
            "mean_llm_cost_usd": Decimal(0),
            "finding_summaries": (),
        }

    llm_rates = [
        r["score"]["llm_rate"]
        for r in completed
        if r["score"]["llm_rate"] is not None
    ]
    overall_rates = [r["score"]["overall_rate"] for r in completed]
    mean_llm_cost = sum((r["llm_cost_usd"] for r in completed), Decimal(0)) / Decimal(
        len(completed)
    )

    finding_summaries = []
    for hid, hf in unique_findings.items():
        prog_matches = prog_matches_by_id.get(hid, ())
        prog_caught = any(m.matched for m in prog_matches)
        llm_count = 0
        overall_count = 0
        by_run: list[tuple[int, tuple[MatchDecision, ...]]] = []
        for run_num, run_matches in llm_matches_per_run:
            matches = run_matches.get(hid, ())
            llm_caught = any(m.matched for m in matches)
            if llm_caught:
                llm_count += 1
            if prog_caught or llm_caught:
                overall_count += 1
            if matches:
                by_run.append((run_num, matches))
        finding_summaries.append(
            {
                "finding": hf,
                "programmatic_caught": prog_caught,
                "programmatic_matches": prog_matches,
                "llm_catch_count": llm_count,
                "overall_catch_count": overall_count,
                "llm_matches_by_run": tuple(by_run),
            }
        )

    return {
        "completed_runs": len(completed),
        "llm_rate_stats": _rate_stats(llm_rates),
        "overall_rate_stats": _rate_stats(overall_rates),
        "mean_llm_cost_usd": mean_llm_cost,
        "finding_summaries": tuple(finding_summaries),
    }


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


def _execute_single_run(
    *,
    run_number: int,
    model: str,
    matcher_model: str,
    budget: BudgetTracker,
    prepared_pages: Sequence[PreparedPage],
    audits_by_url: dict[str, tuple[HumanFinding, ...]],
    unique_findings: dict[str, HumanFinding],
    prog_caught_ids: set[str],
) -> tuple[dict[str, Any], dict[str, tuple[MatchDecision, ...]] | None, bool]:
    """Execute one full model-under-test and LLM-matcher pass across all target pages."""
    llm_cost_before = budget.cost_for("model_under_test")
    llm_decisions_by_url: dict[str, dict[str, MatchDecision]] = {}

    try:
        for page in prepared_pages:
            page_findings: list[dict[str, Any]] = []
            for prompt_name, prompt_text in page.prompts:
                result = budget.call(
                    role="model_under_test",
                    model=model,
                    prompt=prompt_text,
                )
                if not result.get("success"):
                    raise RuntimeError(
                        f"Model request failed on {page.page_url} ({prompt_name}): "
                        f"{result.get('error') or 'unknown error'}"
                    )
                try:
                    page_findings.extend(
                        normalize_prompt_response(
                            prompt_name, str(result.get("response") or "")
                        )
                    )
                except ValueError as err:
                    raise RuntimeError(
                        f"Unparseable model response on {page.page_url} ({prompt_name}): {err}"
                    ) from err

            llm_decisions_by_url[page.page_url] = match_page(
                budget=budget,
                model=matcher_model,
                role="llm_matcher",
                source="llm",
                page_url=page.page_url,
                human_findings=audits_by_url[page.page_url],
                candidate_findings=page_findings,
                page_evidence=page.page_evidence,
            )
    except (CostLimitReached, MatcherFailure, RuntimeError) as exc:
        return (
            {
                "run_number": run_number,
                "complete": False,
                "incomplete_reason": str(exc),
                "score": None,
                "llm_cost_usd": budget.cost_for("model_under_test") - llm_cost_before,
            },
            None,
            isinstance(exc, CostLimitReached),
        )

    page_urls = [page.page_url for page in prepared_pages]
    llm_matches_by_id = _collect_matches_by_id(
        page_urls, audits_by_url, llm_decisions_by_url
    )
    score = _score_run(unique_findings, prog_caught_ids, llm_matches_by_id)
    return (
        {
            "run_number": run_number,
            "complete": True,
            "incomplete_reason": None,
            "score": score,
            "llm_cost_usd": budget.cost_for("model_under_test") - llm_cost_before,
        },
        llm_matches_by_id,
        False,
    )


def _select_target_urls(
    available_urls: Sequence[str],
    requested_urls: Sequence[str] | None,
) -> tuple[str, ...]:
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
    snapshots_path: Path | None = None,
    capture_dir: Path | None = None,
    human_audit_path: Path,
    model: str = DEFAULT_MODEL,
    matcher_model: str = DEFAULT_MATCHER_MODEL,
    runs: int = 1,
    urls: Sequence[str] | None = None,
    max_cost_usd: Decimal,
    output_root: Path,
    confirm: Callable[[str], bool] | None = None,
) -> tuple[bool, Path] | None:
    """Validate, optionally capture, execute an evaluation series, and write report.html."""
    if runs < 1:
        raise ValueError("Run count must be an integer >= 1")
    if (snapshots_path is None) == (capture_dir is None):
        raise ValueError("Provide exactly one of --snapshots or --capture/--output-dir")
    if model not in MODEL_PRESETS:
        raise ValueError(f"Unsupported model preset: {model!r}")
    if matcher_model not in MODEL_PRESETS:
        raise ValueError(f"Unsupported matcher model preset: {matcher_model!r}")

    budget = BudgetTracker(max_cost_usd)
    model_rates = budget.rate_summary(model)
    matcher_rates = budget.rate_summary(matcher_model)

    audits_by_url = load_human_findings(human_audit_path)
    all_snapshots: dict[str, Path] | None = None
    if capture_dir is not None:
        if capture_dir.exists():
            raise FileExistsError(f"Output directory already exists: {capture_dir}")
        available_urls = tuple(audits_by_url)
    else:
        assert snapshots_path is not None
        all_snapshots = load_snapshots(snapshots_path)
        available_urls = tuple(all_snapshots)

    selected_urls = _select_target_urls(available_urls, urls)
    missing_urls = [url for url in selected_urls if url not in audits_by_url]
    if missing_urls:
        raise ValueError(
            "Snapshot URLs not found in human audit: " + ", ".join(missing_urls)
        )

    plan = "\n".join(
        (
            "Evaluation Plan:",
            f"  Model under test: {model} ({model_rates})",
            f"  Matcher model:    {matcher_model} ({matcher_rates})",
            f"  Runs:             {runs}",
            f"  Pages:            {len(selected_urls)}",
            f"  Pricing schedule: {budget.pricing_version} ({budget.price_description})",
            f"  Cost guardrail:   ${format_usd(max_cost_usd)}",
        )
    )
    if confirm is not None and not confirm(plan):
        return None

    if capture_dir is not None:
        capture_snapshots(human_audit_path, capture_dir, urls=available_urls)
        all_snapshots = load_snapshots(capture_dir)
        snapshots_dir = capture_dir
    else:
        assert snapshots_path is not None and all_snapshots is not None
        snapshots_dir = (
            snapshots_path if snapshots_path.is_dir() else snapshots_path.parent
        )

    budget.ensure_client(matcher_model)
    budget.ensure_client(model)

    unique_findings: dict[str, HumanFinding] = {}
    for url in selected_urls:
        for hf in audits_by_url[url]:
            unique_findings.setdefault(hf.human_finding_id, hf)

    prepared_pages = tuple(
        prepare_page_inputs(url, all_snapshots[url]) for url in selected_urls
    )

    run_results: list[dict[str, Any]] = []
    prog_matches_by_id: dict[str, tuple[MatchDecision, ...]] = {}
    llm_matches_per_run: list[tuple[int, dict[str, tuple[MatchDecision, ...]]]] = []

    try:
        prog_decisions_by_url = _resolve_programmatic_matches(
            snapshots_dir=snapshots_dir,
            prepared_pages=prepared_pages,
            audits_by_url=audits_by_url,
            budget=budget,
            matcher_model=matcher_model,
        )
    except (CostLimitReached, MatcherFailure) as exc:
        run_results.append(
            {
                "run_number": 1,
                "complete": False,
                "incomplete_reason": str(exc),
                "score": None,
                "llm_cost_usd": Decimal(0),
            }
        )
    else:
        prog_matches_by_id = _collect_matches_by_id(
            selected_urls, audits_by_url, prog_decisions_by_url
        )
        prog_caught_ids = {
            hid
            for hid, matches in prog_matches_by_id.items()
            if any(m.matched for m in matches)
        }
        for run_number in range(1, runs + 1):
            run_outcome, llm_matches, stopped_by_budget = _execute_single_run(
                run_number=run_number,
                model=model,
                matcher_model=matcher_model,
                budget=budget,
                prepared_pages=prepared_pages,
                audits_by_url=audits_by_url,
                unique_findings=unique_findings,
                prog_caught_ids=prog_caught_ids,
            )
            run_results.append(run_outcome)
            if llm_matches is not None:
                llm_matches_per_run.append((run_number, llm_matches))
            if stopped_by_budget:
                break

    now = datetime.now(UTC)
    eval_dir = _create_evaluation_dir(output_root, model, now)
    series_summary = _summarize_series(
        run_results, unique_findings, prog_matches_by_id, llm_matches_per_run
    )
    report: dict[str, Any] = {
        "generated_at": now.isoformat(timespec="seconds"),
        "model": model,
        "matcher_model": matcher_model,
        "human_audit_filename": human_audit_path.name,
        "page_urls": selected_urls,
        "requested_runs": runs,
        "max_cost_usd": max_cost_usd,
        "pricing_version": budget.pricing_version,
        "runs": tuple(run_results),
        "role_costs": budget.role_costs(
            (
                ("programmatic_matcher", "Programmatic Matcher", matcher_model),
                ("model_under_test", "Model Under Test", model),
                ("llm_matcher", "LLM Matcher", matcher_model),
            )
        ),
        "total_cost_usd": budget.total_cost,
        "series_summary": series_summary,
    }
    report_path = write_report(report, eval_dir)
    return series_summary["completed_runs"] == runs, report_path
