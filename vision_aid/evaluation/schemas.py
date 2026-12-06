"""Data records for human audit findings."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class HumanFinding:
    """One accessibility finding imported from the human audit workbook."""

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

    def to_dict(self) -> dict[str, Any]:
        """Return the audit as a JSON-compatible dictionary."""
        return asdict(self)
