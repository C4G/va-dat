"""Command-line entry point for visionaid-evaluate."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import requests

from processing_scripts.llm_client.presets import MODEL_PRESETS
from vision_aid.evaluation.human_audit import import_all_human_findings
from vision_aid.evaluation.matcher import DEFAULT_MATCHER_MODEL
from vision_aid.evaluation.pricing import (
    DEFAULT_SCHEDULE,
    PriceSchedule,
    format_usd,
    positive_cost,
)
from vision_aid.evaluation.runner import (
    DEFAULT_MODEL,
    run_evaluation,
    select_target_urls,
)
from vision_aid.evaluation.snapshots import capture_snapshots, load_snapshots

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HUMAN_AUDIT = PROJECT_ROOT / "Pristine Accessibility Defect Report.xlsx"
DEFAULT_EVALUATION_ROOT = Path(".model-evaluation")


def _positive_int(value: str) -> int:
    """Parse a CLI integer argument that must be >= 1."""
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Run count must be an integer >= 1") from error
    if parsed < 1:
        raise argparse.ArgumentTypeError("Run count must be an integer >= 1")
    return parsed


def _add_capture_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Register the `capture` subcommand."""
    capture = subparsers.add_parser(
        "capture",
        help="download each page listed in the human audit",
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


def _add_run_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Register the `run` subcommand."""
    available_models = sorted(MODEL_PRESETS)
    run = subparsers.add_parser(
        "run",
        help="run automated model evaluation against captured snapshots",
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
        help="number of evaluation runs to execute against the snapshots (default: %(default)s)",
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


def build_parser() -> argparse.ArgumentParser:
    """Build the visionaid-evaluate argument parser."""
    parser = argparse.ArgumentParser(prog="visionaid-evaluate")
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_capture_subcommand(subparsers)
    _add_run_subcommand(subparsers)
    return parser


def _print_pre_spend_summary(
    *,
    model: str,
    matcher_model: str,
    run_count: int,
    page_count: int,
    schedule: PriceSchedule,
    max_cost_usd,
) -> None:
    """Print the pre-spend evaluation plan summary before requesting confirmation."""
    print("Evaluation Plan:")
    print(f"  Model under test: {model} ({schedule.rate_summary(model)})")
    print(
        f"  Matcher model:    {matcher_model} ({schedule.rate_summary(matcher_model)})"
    )
    print(f"  Runs:             {run_count}")
    print(f"  Pages:            {page_count}")
    print(f"  Pricing schedule: {schedule.version} ({schedule.price_description})")
    print(f"  Cost guardrail:   ${format_usd(max_cost_usd)}")


def _handle_run(args: argparse.Namespace) -> int:
    """Validate arguments, confirm spend, and execute the `run` subcommand."""
    if args.capture:
        output_dir: Path | None = args.output_dir
        if output_dir is None:
            raise ValueError("--capture requires --output-dir")
        if output_dir.exists():
            raise FileExistsError(f"Output directory already exists: {output_dir}")
        snapshots_path_arg: Path | None = None
    else:
        if args.output_dir is not None:
            raise ValueError("--output-dir cannot be used with --snapshots")
        output_dir = None
        snapshots_path_arg = args.snapshots
        if snapshots_path_arg is None:
            raise ValueError("--snapshots is required unless --capture is set")

    schedule = PriceSchedule.load(DEFAULT_SCHEDULE)
    if args.capture:
        available_urls = tuple(import_all_human_findings(args.human_audit).keys())
    else:
        assert snapshots_path_arg is not None
        available_urls = tuple(load_snapshots(snapshots_path_arg).keys())
    selected_urls = select_target_urls(available_urls, args.urls)

    _print_pre_spend_summary(
        model=args.model,
        matcher_model=args.matcher_model,
        run_count=args.runs,
        page_count=len(selected_urls),
        schedule=schedule,
        max_cost_usd=args.max_cost_usd,
    )
    if not args.yes:
        try:
            answer = input("Type 'yes' to proceed with live API calls: ")
        except EOFError:
            answer = ""
        if answer.strip().casefold() != "yes":
            print("Aborted before making any API requests.")
            return 1

    if args.capture:
        assert output_dir is not None
        capture_snapshots(args.human_audit, output_dir)
        snapshots_path = output_dir
    else:
        assert snapshots_path_arg is not None
        snapshots_path = snapshots_path_arg

    report, report_path = run_evaluation(
        snapshots_path=snapshots_path,
        human_audit_path=args.human_audit,
        model=args.model,
        matcher_model=args.matcher_model,
        runs=args.runs,
        urls=selected_urls,
        max_cost_usd=args.max_cost_usd,
        output_root=DEFAULT_EVALUATION_ROOT,
        schedule=schedule,
    )
    print(f"Evaluation report: {report_path}")
    completed = sum(1 for run in report.runs if run.complete)
    return 0 if completed == report.requested_runs else 1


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
