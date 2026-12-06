"""Data records for automated model evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal


class EvaluationRole(StrEnum):
    """Logical roles tracked for token usage and cost attribution."""

    PROGRAMMATIC_MATCHER = "programmatic_matcher"
    MODEL_UNDER_TEST = "model_under_test"
    LLM_MATCHER = "llm_matcher"


@dataclass(frozen=True)
class HumanFinding:
    """One accessibility finding imported from the human audit."""

    human_finding_id: str
    source_sheet: str
    source_row: int
    page_scope: Literal["home", "global", "page"]
    source_element: str
    problem: str
    raw_evidence: dict[str, str]
    wcag_evidence: tuple[str, ...]


@dataclass(frozen=True)
class HumanAudit:
    """Human audit findings assigned to a single target page."""

    human_audit_filename: str
    page_url: str
    human_findings: tuple[HumanFinding, ...]


@dataclass(frozen=True)
class ToolFinding:
    """One normalized accessibility finding from programmatic checks or an LLM prompt."""

    finding_id: str
    source: Literal["programmatic", "llm"]
    run_id: str
    model: str | None
    prompt: str
    checklist: str
    page_url: str
    problem_family: str
    problem: str
    element: str
    location: str
    wcag_evidence: tuple[str, ...]
    raw_source: Any
    parse_status: str
    screen_only: bool = False


@dataclass(frozen=True)
class MatchDecision:
    """One matcher decision linking a HumanFinding to zero or more candidate finding IDs."""

    human_finding_id: str
    finding_ids: tuple[str, ...]
    match_reason: str
    review_notes: str = ""

    @property
    def matched(self) -> bool:
        """Return True if at least one candidate finding matched."""
        return bool(self.finding_ids)


@dataclass(frozen=True)
class RoleCost:
    """Aggregated token usage and estimated USD cost for one evaluation role."""

    role: str
    label: str
    model: str
    requests: int
    input_tokens: int
    cached_input_tokens: int
    cache_creation_input_tokens: int
    output_tokens: int
    estimated_cost_usd: Decimal


@dataclass(frozen=True)
class FindingPageMatch:
    """A match decision for one human finding on a specific page."""

    page_url: str
    finding_ids: tuple[str, ...]
    match_reason: str
    review_notes: str


@dataclass(frozen=True)
class FindingEvaluation:
    """Per-human-finding aggregated result across all evaluated pages in a run."""

    finding: HumanFinding
    programmatic_caught: bool
    llm_caught: bool
    overall_caught: bool
    programmatic_matches: tuple[FindingPageMatch, ...]
    llm_matches: tuple[FindingPageMatch, ...]


@dataclass(frozen=True)
class RunScore:
    """Catch-rate metrics for a single completed evaluation run."""

    total_findings: int
    programmatic_catches: int
    programmatic_rate: float
    non_programmatic_findings: int
    llm_catches_on_non_programmatic: int
    llm_rate: float | None
    llm_total_catches: int
    overall_catches: int
    overall_rate: float


@dataclass(frozen=True)
class EvaluationRun:
    """Outcome of a single evaluation run across all target pages."""

    run_number: int
    complete: bool
    incomplete_reason: str | None
    score: RunScore | None
    findings: tuple[FindingEvaluation, ...]
    llm_cost_usd: Decimal
    llm_matcher_cost_usd: Decimal


@dataclass(frozen=True)
class RateStats:
    """Summary statistics for a catch-rate metric across completed runs."""

    mean: float
    min: float
    max: float
    stdev: float | None
    sample_size: int


@dataclass(frozen=True)
class FindingSeriesSummary:
    """Per-human-finding catch frequency and matches aggregated across completed runs."""

    finding: HumanFinding
    programmatic_caught: bool
    programmatic_matches: tuple[FindingPageMatch, ...]
    completed_runs: int
    llm_catch_count: int
    overall_catch_count: int
    llm_matches_by_run: tuple[tuple[int, tuple[FindingPageMatch, ...]], ...]

    @property
    def llm_catch_rate(self) -> float:
        """Fraction of completed runs where the LLM caught this finding."""
        return (
            (self.llm_catch_count / self.completed_runs) if self.completed_runs else 0.0
        )

    @property
    def overall_catch_rate(self) -> float:
        """Fraction of completed runs where either source caught this finding."""
        return (
            (self.overall_catch_count / self.completed_runs)
            if self.completed_runs
            else 0.0
        )


@dataclass(frozen=True)
class SeriesSummary:
    """Aggregated multi-run metrics across all completed runs."""

    completed_runs: int
    programmatic_rate: float | None
    llm_rate_stats: RateStats | None
    overall_rate_stats: RateStats | None
    mean_llm_cost_usd: Decimal
    finding_summaries: tuple[FindingSeriesSummary, ...]


@dataclass(frozen=True)
class EvaluationReport:
    """Complete data model passed to the HTML report renderer."""

    generated_at: str
    model: str
    matcher_model: str
    human_audit_filename: str
    snapshots_dir: str
    page_urls: tuple[str, ...]
    requested_runs: int
    max_cost_usd: Decimal
    pricing_version: str
    runs: tuple[EvaluationRun, ...]
    role_costs: tuple[RoleCost, ...]
    total_cost_usd: Decimal
    programmatic_cache_reused_urls: tuple[str, ...]
    programmatic_cache_built_urls: tuple[str, ...]
    series_summary: SeriesSummary
