"""Command-line interface for optic-link-triage."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .engine import analyze_file, evaluate_queue
from .isolation import IsolationCaseError, evaluate_isolation_case
from .profiles import ProfileValidationError, load_profiles
from .report import (
    format_isolation_verdict,
    format_queue,
    format_transcript_report,
    format_verdict,
)
from .transcript import TranscriptError, triage_switch_transcript

EXIT_CONFIG_ERROR = 2


def default_demo_dir() -> Path:
    """Resolve the bundled fixtures/rack directory."""
    return Path(__file__).resolve().parents[2] / "fixtures" / "rack"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="optic-link-triage",
        description="Deterministic triage for 400G/800G optical DOM and KP4 RS-FEC telemetry.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate-profiles", help="Validate profiles.toml and print SHA-256.")
    p_val.add_argument("--profiles", type=Path, default=None, help="Path to profiles.toml.")

    p_ana = sub.add_parser("analyze", help="Analyze a single port telemetry capture.")
    p_ana.add_argument("path", type=Path, help="Telemetry capture file.")
    p_ana.add_argument("--profiles", type=Path, default=None, help="Path to profiles.toml.")
    p_ana.add_argument("--profile", default=None, help="Override transceiver profile name.")
    p_ana.add_argument(
        "--parser",
        choices=("auto", "ethtool", "eos", "mlxlink", "switch_ber"),
        default="auto",
        help="Input telemetry format.",
    )
    p_ana.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Optional baseline counters file (EOS text or JSON) for delta calculation.",
    )
    p_ana.add_argument(
        "--format",
        choices=("table", "json", "csv"),
        default="table",
        help="Output format.",
    )

    p_q = sub.add_parser("queue", help="Triage and priority-sort a rack directory of captures.")
    p_q.add_argument("dir", type=Path, help="Directory containing port capture files.")
    p_q.add_argument("--profiles", type=Path, default=None, help="Path to profiles.toml.")
    p_q.add_argument(
        "--parser",
        choices=("auto", "ethtool", "eos", "mlxlink", "switch_ber"),
        default="auto",
        help="Input telemetry format.",
    )
    p_q.add_argument(
        "--format",
        choices=("table", "json", "csv"),
        default="table",
        help="Output format.",
    )

    p_demo = sub.add_parser("demo", help="Run rack queue triage on the bundled sample rack.")
    p_demo.add_argument("--profiles", type=Path, default=None, help="Path to profiles.toml.")
    p_demo.add_argument(
        "--format",
        choices=("table", "json", "csv"),
        default="table",
        help="Output format.",
    )

    p_iso = sub.add_parser(
        "isolate",
        help="Evaluate a physical A/B swap-isolation case JSON for RMA gating.",
    )
    p_iso.add_argument("case", type=Path, help="Path to isolation case JSON file.")
    p_iso.add_argument("--profiles", type=Path, default=None, help="Path to profiles.toml.")
    p_iso.add_argument(
        "--format",
        choices=("table", "json"),
        default="table",
        help="Output format.",
    )

    p_ext = sub.add_parser(
        "extract",
        help="Extract and triage ports from a multi-port switch console transcript.",
    )
    p_ext.add_argument("transcript", type=Path, help="Path to raw switch transcript file.")
    ext_sel = p_ext.add_mutually_exclusive_group()
    ext_sel.add_argument("--port", type=int, default=None, help="Target front-panel port number.")
    ext_sel.add_argument("--serial", default=None, help="Target module serial number.")
    ext_sel.add_argument(
        "--all-failing",
        action="store_true",
        help="Extract and triage all failing or marginal ports.",
    )
    p_ext.add_argument(
        "--neighbor-context",
        action="store_true",
        help="Include P-1, P, P+1 EEPROM neighbor context for each extracted port.",
    )
    p_ext.add_argument(
        "--unit",
        default=None,
        help="Optional switch unit identifier (e.g., U04) for output indexing.",
    )
    p_ext.add_argument("--profiles", type=Path, default=None, help="Path to profiles.toml.")
    p_ext.add_argument(
        "--format",
        choices=("table", "json"),
        default="table",
        help="Output format.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        bundle = load_profiles(args.profiles)
    except ProfileValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    if args.command == "validate-profiles":
        print(
            f"OK schema_version={bundle.schema_version} "
            f"profiles={len(bundle.profiles)} sha256={bundle.sha256}"
        )
        return 0

    if args.command == "analyze":
        if not args.path.is_file():
            print(f"error: telemetry file not found: {args.path}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        if args.profile is not None and args.profile not in bundle.profiles:
            print(f"error: unknown profile {args.profile!r}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        if args.baseline is not None and not args.baseline.is_file():
            print(f"error: baseline file not found: {args.baseline}", file=sys.stderr)
            return EXIT_CONFIG_ERROR

        verdict = analyze_file(
            args.path,
            bundle,
            parser_format=args.parser,
            profile_name=args.profile,
            baseline_path=args.baseline,
        )
        print(format_verdict(verdict, args.format))
        return verdict.exit_code

    if args.command == "queue":
        if not args.dir.is_dir():
            print(f"error: rack directory not found: {args.dir}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        try:
            report = evaluate_queue(args.dir, bundle, parser_format=args.parser)
        except FileNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        print(format_queue(report, args.format))
        return report.max_exit_code

    if args.command == "demo":
        demo_dir = default_demo_dir()
        if not demo_dir.is_dir():
            print(f"error: demo fixtures directory not found: {demo_dir}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        try:
            report = evaluate_queue(demo_dir, bundle)
        except FileNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        print(format_queue(report, args.format))
        return report.max_exit_code

    if args.command == "isolate":
        if not args.case.is_file():
            print(f"error: isolation case file not found: {args.case}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        try:
            verdict = evaluate_isolation_case(args.case, bundle)
        except IsolationCaseError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        print(format_isolation_verdict(verdict, args.format))
        return verdict.exit_code

    if args.command == "extract":
        if not args.transcript.is_file():
            print(f"error: transcript file not found: {args.transcript}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        try:
            report = triage_switch_transcript(
                args.transcript,
                bundle,
                unit_id=args.unit,
                port=args.port,
                serial=args.serial,
                neighbor_context=args.neighbor_context,
                all_failing=args.all_failing,
            )
        except TranscriptError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        print(format_transcript_report(report, args.format))
        return report.exit_code

    return EXIT_CONFIG_ERROR
