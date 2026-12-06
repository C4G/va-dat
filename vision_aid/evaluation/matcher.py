"""Unified automated matcher for both programmatic and LLM accessibility findings."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from processing_scripts.llm_client.presets import MODEL_PRESETS
from processing_scripts.llm_client.request import LLMRequestClient
from vision_aid.evaluation.pricing import BudgetTracker
from vision_aid.evaluation.schemas import (
    EvaluationRole,
    HumanFinding,
    MatchDecision,
    ToolFinding,
)

DEFAULT_MATCHER_MODEL = "gpt-6-luna"
PROMPT_PATH = Path(__file__).parent / "prompts" / "matcher.txt"

_RAW_EXTRA_FIELDS = ("location_hint", "recommended_fix")

MATCHER_DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "human_finding_id": {"type": "string"},
                    "finding_ids": {"type": "array", "items": {"type": "string"}},
                    "match_reason": {"type": "string"},
                    "review_notes": {"type": "string"},
                },
                "required": [
                    "human_finding_id",
                    "finding_ids",
                    "match_reason",
                    "review_notes",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["decisions"],
    "additionalProperties": False,
}


class MatcherFailure(Exception):
    """Raised when the matcher cannot produce valid decisions after retrying."""


def _serialize_human_finding(finding: HumanFinding) -> dict[str, Any]:
    """Serialize one human finding into the matcher payload shape."""
    return {
        "human_finding_id": finding.human_finding_id,
        "page_scope": finding.page_scope,
        "source_element": finding.source_element,
        "problem": finding.problem,
        "wcag_evidence": list(finding.wcag_evidence),
        "human_audit": finding.raw_evidence,
    }


def _serialize_candidate_finding(finding: ToolFinding) -> dict[str, Any]:
    """Serialize one candidate finding into the matcher payload shape."""
    data: dict[str, Any] = {
        "finding_id": finding.finding_id,
        "prompt": finding.prompt,
        "problem": finding.problem,
        "element": finding.element,
        "location": finding.location,
        "wcag_evidence": list(finding.wcag_evidence),
    }
    if isinstance(finding.raw_source, dict):
        for key in _RAW_EXTRA_FIELDS:
            if finding.raw_source.get(key):
                data[key] = finding.raw_source[key]
    return data


def validate_matcher_response(
    response: Any,
    human_ids: Sequence[str],
    known_finding_ids: set[str],
) -> dict[str, MatchDecision]:
    """Validate one matcher JSON response and return decisions keyed by human_finding_id.

    Raises ValueError or TypeError naming the first validation error (used on retry).
    """
    if not isinstance(response, dict) or not isinstance(
        response.get("decisions"), list
    ):
        raise TypeError("response must be a JSON object with a 'decisions' list")

    human_id_set = set(human_ids)
    decided: dict[str, MatchDecision] = {}
    used_finding_ids: dict[str, str] = {}

    for entry in response["decisions"]:
        if not isinstance(entry, dict):
            raise TypeError("each decision must be a JSON object")
        human_id = entry.get("human_finding_id")
        if not isinstance(human_id, str) or human_id not in human_id_set:
            raise ValueError(f"unknown human_finding_id: {human_id!r}")
        if human_id in decided:
            raise ValueError(f"human_finding_id {human_id!r} is decided more than once")

        raw_ids = entry.get("finding_ids")
        if not isinstance(raw_ids, list):
            raise TypeError(f"finding_ids for {human_id!r} must be a list")
        ids = [str(item).strip() for item in raw_ids if str(item).strip()]

        unknown = sorted(set(ids) - known_finding_ids)
        if unknown:
            raise ValueError(
                f"unknown finding_id(s) for {human_id!r}: {', '.join(unknown)}"
            )
        if len(ids) != len(set(ids)):
            raise ValueError(f"duplicate finding_id listed for {human_id!r}")
        for fid in ids:
            if fid in used_finding_ids:
                raise ValueError(
                    f"finding_id {fid!r} is reused for both {used_finding_ids[fid]!r} and {human_id!r}"
                )
            used_finding_ids[fid] = human_id

        match_reason = str(entry.get("match_reason") or "").strip()
        review_notes = str(entry.get("review_notes") or "").strip()
        if ids and not match_reason:
            raise ValueError(
                f"match_reason must be non-empty when finding_ids is non-empty for {human_id!r}"
            )

        decided[human_id] = MatchDecision(
            human_finding_id=human_id,
            finding_ids=tuple(ids),
            match_reason=match_reason if ids else "",
            review_notes=review_notes,
        )

    missing = [hid for hid in human_ids if hid not in decided]
    if missing:
        raise ValueError(
            f"missing decision for human_finding_id(s): {', '.join(missing)}"
        )

    return decided


class Matcher:
    """Unified structured-output matcher shared by programmatic and LLM evaluation."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        budget: BudgetTracker,
    ) -> None:
        if model not in MODEL_PRESETS:
            raise ValueError(f"No request preset exists for matcher model {model!r}")
        self.model = model
        self.request_config = MODEL_PRESETS[model]
        self.budget = budget
        self.instructions = PROMPT_PATH.read_text(encoding="utf-8").rstrip()
        self._client = LLMRequestClient(
            api_key=api_key,
            request_config=self.request_config,
            max_retries=0,
        )

    def match_page(
        self,
        *,
        role: EvaluationRole,
        source: Literal["programmatic", "llm"],
        page_url: str,
        human_findings: Sequence[HumanFinding],
        candidate_findings: Sequence[ToolFinding],
        page_evidence: dict[str, Any] | None = None,
    ) -> dict[str, MatchDecision]:
        """Grade all *human_findings* on one page against *candidate_findings*."""
        if not human_findings:
            return {}
        if not candidate_findings:
            return {
                hf.human_finding_id: MatchDecision(
                    human_finding_id=hf.human_finding_id,
                    finding_ids=(),
                    match_reason="",
                    review_notes="",
                )
                for hf in human_findings
            }

        payload: dict[str, Any] = {
            "source": source,
            "source_url": page_url,
            "human_findings": [_serialize_human_finding(hf) for hf in human_findings],
            "candidate_findings": [
                _serialize_candidate_finding(cf) for cf in candidate_findings
            ],
        }
        if page_evidence is not None:
            payload["page_evidence"] = page_evidence

        base_prompt = (
            f"{self.instructions}\n\nData: "
            f"{json.dumps(payload, indent=2, ensure_ascii=False)}"
        )
        human_ids = [hf.human_finding_id for hf in human_findings]
        known_ids = {cf.finding_id for cf in candidate_findings}

        last_error: str | None = None
        for attempt in (1, 2):
            prompt = (
                base_prompt
                if last_error is None
                else (
                    f"{base_prompt}\n\nYour previous answer was rejected: {last_error}\n"
                    "Answer again, correcting that problem."
                )
            )
            result = self.budget.call_client(
                role=role,
                model=self.model,
                client=self._client,
                prompt=prompt,
                json_schema=MATCHER_DECISION_SCHEMA,
            )
            try:
                if not result.get("success"):
                    raise ValueError(f"request failed: {result.get('error')}")
                parsed = json.loads(str(result.get("response") or ""))
                return validate_matcher_response(parsed, human_ids, known_ids)
            except (ValueError, TypeError) as err:
                last_error = str(err)

        raise MatcherFailure(f"{role} failed for {page_url}: {last_error}")
