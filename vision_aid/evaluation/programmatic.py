"""Programmatic accessibility checks and lazy per-URL match cache."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from processing_scripts.programmatic.forms_checklist_02 import audit_forms
from processing_scripts.programmatic.nontext_checklist_03 import audit_nontext
from processing_scripts.programmatic.semantic_checklist_01 import audit_html_file
from vision_aid.evaluation.matcher import Matcher
from vision_aid.evaluation.normalization import normalize_programmatic_findings
from vision_aid.evaluation.schemas import (
    EvaluationRole,
    HumanAudit,
    MatchDecision,
    ToolFinding,
)

PROGRAMMATIC_CACHE_FILENAME = "programmatic-matches.json"


def run_programmatic_checks(
    html_path: Path,
    *,
    page_url: str,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    tuple[ToolFinding, ...],
]:
    """Run va-dat's three programmatic checkers in memory and normalize findings."""
    html_str = str(html_path)
    sem_findings = audit_html_file(html_str)
    form_findings = audit_forms(html_str)
    ntext_findings = audit_nontext(html_str)
    raw_all = sem_findings + form_findings + ntext_findings
    normalized = normalize_programmatic_findings(
        raw_all,
        run_id="programmatic",
        page_url=page_url,
    )
    return sem_findings, form_findings, ntext_findings, normalized


def _load_cache(cache_path: Path) -> dict[str, Any]:
    """Load the per-URL programmatic match cache or return an empty cache object."""
    if not cache_path.is_file():
        return {"pages": {}}
    data = json.loads(cache_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("pages"), dict):
        raise TypeError(f"Invalid programmatic match cache format: {cache_path}")
    return data


def _save_cache(cache_path: Path, data: dict[str, Any]) -> None:
    """Persist the programmatic match cache JSON to disk."""
    cache_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _decisions_from_cache_entry(entry: dict[str, Any]) -> dict[str, MatchDecision]:
    """Deserialize cached programmatic match decisions for one page URL."""
    raw_decisions = entry.get("decisions")
    if not isinstance(raw_decisions, dict):
        raise TypeError("Cached programmatic page entry is missing 'decisions'")
    result: dict[str, MatchDecision] = {}
    for human_id, item in raw_decisions.items():
        result[human_id] = MatchDecision(
            human_finding_id=human_id,
            finding_ids=tuple(item.get("finding_ids") or ()),
            match_reason=str(item.get("match_reason") or ""),
            review_notes=str(item.get("review_notes") or ""),
        )
    return result


def resolve_programmatic_matches(
    *,
    snapshots_dir: Path,
    page_html_by_url: dict[str, Path],
    audits_by_url: dict[str, HumanAudit],
    matcher: Matcher,
) -> tuple[dict[str, dict[str, MatchDecision]], list[str], list[str]]:
    """Load cached programmatic matches per URL and populate any missing URLs lazily.

    Returns ``(decisions_by_url, reused_urls, built_urls)``.
    """
    cache_path = snapshots_dir / PROGRAMMATIC_CACHE_FILENAME
    cache = _load_cache(cache_path)
    pages_cache: dict[str, Any] = cache["pages"]

    decisions_by_url: dict[str, dict[str, MatchDecision]] = {}
    reused_urls: list[str] = []
    built_urls: list[str] = []

    for page_url, html_path in page_html_by_url.items():
        if page_url in pages_cache:
            decisions_by_url[page_url] = _decisions_from_cache_entry(
                pages_cache[page_url]
            )
            reused_urls.append(page_url)
            continue

        _, _, _, normalized = run_programmatic_checks(html_path, page_url=page_url)
        human_findings = audits_by_url[page_url].human_findings
        decisions = matcher.match_page(
            role=EvaluationRole.PROGRAMMATIC_MATCHER,
            source="programmatic",
            page_url=page_url,
            human_findings=human_findings,
            candidate_findings=normalized,
            page_evidence=None,
        )
        pages_cache[page_url] = {
            "matcher_model": matcher.model,
            "programmatic_findings": [asdict(f) for f in normalized],
            "decisions": {
                hid: {
                    "finding_ids": list(dec.finding_ids),
                    "match_reason": dec.match_reason,
                    "review_notes": dec.review_notes,
                }
                for hid, dec in decisions.items()
            },
        }
        decisions_by_url[page_url] = decisions
        built_urls.append(page_url)
        # Persist after each newly built URL so partial progress is preserved if budget stops later.
        _save_cache(cache_path, cache)

    return decisions_by_url, reused_urls, built_urls
