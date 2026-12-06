"""Capture and load frozen HTML snapshots for evaluation."""

from __future__ import annotations

import json
from pathlib import Path

import requests

from vision_aid.evaluation.human_audit import import_all_human_findings

DEFAULT_TIMEOUT_SECONDS = 30
SNAPSHOTS_FILENAME = "snapshots.json"


def capture_snapshots(
    human_audit: Path,
    output_dir: Path,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> Path:
    """Download each page listed in the audit into a fresh snapshot directory."""
    if output_dir.exists():
        raise FileExistsError(f"Output directory already exists: {output_dir}")
    audits = import_all_human_findings(human_audit)
    output_dir.mkdir(parents=True, exist_ok=False)
    snapshots = []
    for number, source_url in enumerate(audits, start=1):
        response = requests.get(source_url, allow_redirects=True, timeout=timeout)
        response.raise_for_status()
        html_filename = f"page-{number:03d}.html"
        (output_dir / html_filename).write_bytes(response.content)
        snapshots.append({"source_url": source_url, "html": html_filename})
    manifest_path = output_dir / SNAPSHOTS_FILENAME
    manifest_path.write_text(
        json.dumps(
            {
                "human_audit_filename": human_audit.name,
                "snapshots": snapshots,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest_path


def load_snapshots(snapshots_path: Path) -> dict[str, Path]:
    """Load a snapshots folder or snapshots.json file into a URL -> HTML path map."""
    manifest_path = (
        snapshots_path / SNAPSHOTS_FILENAME
        if snapshots_path.is_dir()
        else snapshots_path
    )
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("snapshots"), list):
        raise TypeError("Snapshot manifest must contain a 'snapshots' list")
    directory = manifest_path.parent.resolve()
    result: dict[str, Path] = {}
    for entry in data["snapshots"]:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("source_url"), str)
            or not isinstance(entry.get("html"), str)
        ):
            raise TypeError(
                "Each snapshot entry must contain string 'source_url' and 'html' fields"
            )
        source_url = entry["source_url"]
        if source_url in result:
            raise ValueError(f"Snapshot manifest contains duplicate URL: {source_url}")
        rel_html = Path(entry["html"])
        html_path = (directory / rel_html).resolve()
        if rel_html.is_absolute() or not html_path.is_relative_to(directory):
            raise ValueError(
                f"Snapshot HTML path escapes snapshot directory: {entry['html']}"
            )
        if not html_path.is_file():
            raise ValueError(f"Snapshot HTML file does not exist: {html_path}")
        result[source_url] = html_path
    if not result:
        raise ValueError("Snapshot manifest contains no snapshots")
    return result
