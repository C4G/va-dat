"""Command-line entry point for visionaid-evaluate."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import requests

from processing_scripts.llm_client.presets import MODEL_PRESETS
from vision_aid.evaluation.inputs import capture_snapshots
from vision_aid.evaluation.matcher import DEFAULT_MATCHER_MODEL
from vision_aid.evaluation.pricing import positive_cost
from vision_aid.evaluation.runner import DEFAULT_MODEL, run_evaluation

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HUMAN_AUDIT = PROJECT_ROOT / "Pristine Accessibility Defect Report.xlsx"
DEFAULT_EVALUATION_ROOT = Path(".model-evaluation")


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Run count must be an integer >= 1") from error
    if parsed < 1:
        raise argparse.ArgumentTypeError("Run count must be an integer >= 1")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Build the visionaid-evaluate argument parser."""
    available_models = sorted(MODEL_PRESETS)
    parser = argparse.ArgumentParser(prog="visionaid-evaluate")
    subparsers = parser.add_subparsers(dest="command", required=True)

    capture = subparsers.add_parser(
        "capture", help="download each page listed in the human audit"
    )
    capture.add_argument(
        "--human-audit",
        type=Path,
        default=DEFAULT_HUMAN_AUDIT,
        help="path to the human audit Excel file",
    )
    capture.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="fresh directory where page-NNN.html and snapshots.json will be written",
    )

    run = subparsers.add_parser(
        "run", help="run automated model evaluation against captured snapshots"
    )
    source_group = run.add_mutually_exclusive_group(required=True)
    source_group.add_argument(
        "--snapshots",
        type=Path,
        help="path to a snapshots directory or snapshots.json manifest",
    )
    source_group.add_argument(
        "--capture",
        action="store_true",
        help="capture fresh HTML snapshots before running evaluation (requires --output-dir)",
    )
    run.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="fresh directory where captured snapshots will be written (required with --capture)",
    )
    run.add_argument(
        "--human-audit",
        type=Path,
        default=DEFAULT_HUMAN_AUDIT,
        help="path to the human audit Excel file",
    )
    run.add_argument(
        "--model",
        choices=available_models,
        default=DEFAULT_MODEL,
        help="model under test (default: %(default)s)",
    )
    run.add_argument(
        "--matcher-model",
        choices=available_models,
        default=DEFAULT_MATCHER_MODEL,
        help="model used for unified matching (default: %(default)s)",
    )
    run.add_argument(
        "-n",
        "--runs",
        type=_positive_int,
        default=1,
        help="number of evaluation runs to execute (default: %(default)s)",
    )
    run.add_argument(
        "--url",
        action="append",
        dest="urls",
        default=None,
        help="restrict evaluation to a listed URL (repeatable)",
    )
    run.add_argument(
        "--max-cost-usd",
        type=positive_cost,
        required=True,
        help="positive USD cost guardrail shared across all roles",
    )
    run.add_argument(
        "--yes",
        "--approve-live",
        action="store_true",
        dest="yes",
        help="skip the interactive pre-spend confirmation prompt",
    )
    return parser


def _handle_run(args: argparse.Namespace) -> int:
    if args.capture and args.output_dir is None:
        raise ValueError("--capture requires --output-dir")
    if not args.capture and args.output_dir is not None:
        raise ValueError("--output-dir cannot be used with --snapshots")

    def confirm(plan: str) -> bool:
        print(plan)
        if args.yes:
            return True
        try:
            answer = input("Type 'yes' to proceed with live API calls: ")
        except EOFError:
            answer = ""
        if answer.strip().casefold() != "yes":
            print("Aborted before making any API requests.")
            return False
        return True

    outcome = run_evaluation(
        snapshots_path=None if args.capture else args.snapshots,
        capture_dir=args.output_dir if args.capture else None,
        human_audit_path=args.human_audit,
        model=args.model,
        matcher_model=args.matcher_model,
        runs=args.runs,
        urls=args.urls,
        max_cost_usd=args.max_cost_usd,
        output_root=DEFAULT_EVALUATION_ROOT,
        confirm=confirm,
    )
    if outcome is None:
        return 1
    completed_all, report_path = outcome
    print(f"Evaluation report: {report_path}")
    return 0 if completed_all else 1


def main(argv: Sequence[str] | None = None) -> int:
    """Run the requested visionaid-evaluate command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            manifest_path = capture_snapshots(args.human_audit, args.output_dir)
            print(f"Snapshot manifest: {manifest_path}")
            return 0
        if args.command == "run":
            return _handle_run(args)
        parser.error(f"Unsupported command: {args.command}")
    except (
        OSError,
        TypeError,
        ValueError,
        KeyError,
        requests.RequestException,
    ) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
