"""Turn raw LLM responses and programmatic checker output into matcher candidate dicts."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from entry_points.generate_report import NORMALIZERS, ReportRow, safe_parse_json
from processing_scripts.llm.registry import PROMPT_REGISTRY, PromptSpec

_PROMPTS = {item.name: item for item in PROMPT_REGISTRY if not item.is_summary}
_SCREEN_ONLY_ELEMENT_KEYS = ("field_id", "src", "legend", "placeholder")
_RAW_EXTRA_FIELDS = ("location_hint", "recommended_fix")


def _candidate(
    *,
    finding_id: str,
    prompt: str,
    problem: str,
    element: str,
    location: str,
    wcag_evidence: Sequence[str],
    raw_source: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "finding_id": finding_id,
        "prompt": prompt,
        "problem": problem,
        "element": element,
        "location": location,
        "wcag_evidence": list(wcag_evidence),
    }
    if isinstance(raw_source, dict):
        for key in _RAW_EXTRA_FIELDS:
            if raw_source.get(key):
                data[key] = raw_source[key]
    return data


def _issue_list(item: dict[str, Any], key: str) -> list[Any]:
    value = item.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise TypeError(f"Expected {key!r} to be a JSON array.")
    return list(value)


def _item_list(parsed: Any) -> list[dict[str, Any]]:
    if not isinstance(parsed, list) or not all(isinstance(i, dict) for i in parsed):
        raise ValueError("Expected a JSON array response.")
    for item in parsed:
        _issue_list(item, "issues")
    return parsed


def _tool_findings(
    normalizer: Callable[..., list[ReportRow]], parsed: Any, spec: PromptSpec
) -> list[tuple[Any, str, str, str]]:
    """Read findings with va-dat's report rule, pairing each row with its source."""
    wcag = ", ".join(spec.wcag_criteria)
    if spec.output_type == "object":
        if not isinstance(parsed, dict):
            raise ValueError("Expected a JSON object response.")
        issues = _issue_list(parsed, "issues") + _issue_list(parsed, "vague_headings")
        rows = normalizer(parsed, wcag=wcag)
        paired = zip(
            ({"response": parsed, "issue": issue} for issue in issues),
            rows,
            strict=False,
        )
    else:
        paired = [
            (item, row)
            for item in _item_list(parsed)
            for row in normalizer([item], wcag=wcag)
        ]
    return [
        (
            source,
            row.actual_result or row.issue_title,
            row.element_name,
            row.steps_to_reproduce,
        )
        for source, row in paired
    ]


def _screen_only_findings(
    prompt_name: str, parsed: Any
) -> list[tuple[Any, str, str, str]]:
    """Read a prompt that va-dat's CSV report skips: a finding needs a listed problem."""
    if prompt_name == "table_semantics" and isinstance(parsed, dict):
        parsed = [parsed]
    findings: list[tuple[Any, str, str, str]] = []
    for item in _item_list(parsed):
        issues = _issue_list(item, "issues")
        if prompt_name == "table_semantics":
            issues += _issue_list(item, "header_clarity_issues")
        if not issues and prompt_name != "placeholder_as_label":
            continue
        problem = "; ".join(str(issue) for issue in issues)
        element = next(
            (str(item[k]) for k in _SCREEN_ONLY_ELEMENT_KEYS if item.get(k)),
            "",
        )
        findings.append(
            (
                item,
                problem or str(item.get("reason") or "") or prompt_name,
                element,
                str(item.get("location_hint") or ""),
            )
        )
    return findings


def normalize_prompt_response(
    prompt_name: str, raw_response: str
) -> tuple[dict[str, Any], ...]:
    """Normalize one LLM response into candidate dicts, raising ValueError if malformed."""
    spec = _PROMPTS.get(prompt_name)
    if spec is None:
        raise ValueError(f"No evaluation normalizer exists for {prompt_name!r}.")
    try:
        parsed = safe_parse_json(raw_response)
    except (json.JSONDecodeError, ValueError) as error:
        raise ValueError(str(error)) from error

    normalizer = NORMALIZERS.get(prompt_name)
    try:
        sources = (
            _screen_only_findings(prompt_name, parsed)
            if normalizer is None
            else _tool_findings(normalizer, parsed, spec)
        )
    except Exception as error:
        raise ValueError(str(error) or type(error).__name__) from error

    return tuple(
        _candidate(
            finding_id=f"llm-{prompt_name}-{index}",
            prompt=prompt_name,
            problem=problem,
            element=element,
            location=location,
            wcag_evidence=spec.wcag_criteria,
            raw_source=source,
        )
        for index, (source, problem, element, location) in enumerate(sources, start=1)
    )


def normalize_programmatic_findings(
    raw_findings: Sequence[dict[str, Any]],
) -> tuple[dict[str, Any], ...]:
    """Turn raw programmatic checker output into candidate dicts."""
    return tuple(
        _candidate(
            finding_id=f"programmatic-{rule}-{index}",
            prompt=rule,
            problem=str(item.get("description") or item.get("rule_name") or rule),
            element=str(item.get("element") or ""),
            location=str(item.get("location") or ""),
            wcag_evidence=(),
            raw_source=item,
        )
        for index, item in enumerate(raw_findings, start=1)
        for rule in (str(item.get("rule_id") or "programmatic"),)
    )
