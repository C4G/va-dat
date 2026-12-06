"""Command-line entry point for visionaid-evaluate."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import requests

from vision_aid.evaluation.snapshots import capture_snapshots

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HUMAN_AUDIT = PROJECT_ROOT / "Pristine Accessibility Defect Report.xlsx"


def _add_capture_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Register the `capture` subcommand."""
    capture = subparsers.add_parser(
        "capture",
        help="download each page listed in the human audit workbook",
    )
    capture.add_argument(
        "--human-audit",
        type=Path,
        default=DEFAULT_HUMAN_AUDIT,
        help="path to the human audit Excel workbook",
    )
    capture.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="fresh directory where page-NNN.html and snapshots.json will be written",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the visionaid-evaluate argument parser."""
    parser = argparse.ArgumentParser(prog="visionaid-evaluate")
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_capture_subcommand(subparsers)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the requested visionaid-evaluate command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            manifest_path = capture_snapshots(args.human_audit, args.output_dir)
            print(f"Snapshot manifest: {manifest_path}")
            return 0
        parser.error(f"Unsupported command: {args.command}")
    except (OSError, ValueError, KeyError, requests.RequestException) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
