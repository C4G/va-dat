"""Unified automated matcher for both programmatic and LLM accessibility findings."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from vision_aid.evaluation.inputs import HumanFinding
from vision_aid.evaluation.pricing import BudgetTracker

DEFAULT_MATCHER_MODEL = "gpt-6-luna"
PROMPT_PATH = Path(__file__).parent / "prompts" / "matcher.txt"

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


@dataclass(frozen=True)
class MatchDecision:
    """One matcher decision linking a HumanFinding to zero or more candidate finding IDs."""

    human_finding_id: str
    finding_ids: tuple[str, ...]
    match_reason: str
    review_notes: str = ""
    page_url: str = ""

    @property
    def matched(self) -> bool:
        """Return True if at least one candidate finding matched."""
        return bool(self.finding_ids)


@lru_cache(maxsize=1)
def _instructions() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").rstrip()


def validate_matcher_response(
    response: Any,
    human_ids: Sequence[str],
    known_finding_ids: set[str],
) -> dict[str, MatchDecision]:
    """Validate one matcher JSON response and return decisions keyed by human_finding_id."""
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


def match_page(
    *,
    budget: BudgetTracker,
    model: str,
    role: str,
    source: Literal["programmatic", "llm"],
    page_url: str,
    human_findings: Sequence[HumanFinding],
    candidate_findings: Sequence[dict[str, Any]],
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
            )
            for hf in human_findings
        }

    payload: dict[str, Any] = {
        "source": source,
        "source_url": page_url,
        "human_findings": [
            {
                "human_finding_id": hf.human_finding_id,
                "page_scope": hf.page_scope,
                "source_element": hf.source_element,
                "problem": hf.problem,
                "wcag_evidence": list(hf.wcag_evidence),
                "human_audit": hf.raw_evidence,
            }
            for hf in human_findings
        ],
        "candidate_findings": list(candidate_findings),
    }
    if page_evidence is not None:
        payload["page_evidence"] = page_evidence

    base_prompt = (
        f"{_instructions()}\n\nData: "
        f"{json.dumps(payload, indent=2, ensure_ascii=False)}"
    )
    human_ids = [hf.human_finding_id for hf in human_findings]
    known_ids = {cf["finding_id"] for cf in candidate_findings}

    last_error: str | None = None
    for _ in (1, 2):
        prompt = (
            base_prompt
            if last_error is None
            else (
                f"{base_prompt}\n\nYour previous answer was rejected: {last_error}\n"
                "Answer again, correcting that problem."
            )
        )
        result = budget.call(
            role=role,
            model=model,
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
