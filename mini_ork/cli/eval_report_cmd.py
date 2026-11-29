"""``mini-ork eval-report <recipe>`` — a release-readiness report per recipe.

Read-only over ``state.db``, with no model call, no network and no server. The
command computes delivery / verification / cost metrics over a window of a
recipe's terminal runs, applies YAML release gates, and prints Markdown or
JSON with a verdict and a CI-gateable exit code.

Exit codes::

    0  READY
    1  NOT_READY
    3  INSUFFICIENT_DATA
    2  usage error, missing state.db, ValueError, ReportConfigError

``--verify FILE`` checks a JSON report's digest (and signature, in the secure
tier) and exits 0 when valid, 1 when not.

Registered as ``python -m mini_ork.cli.eval_report_cmd`` by the subcommand
registry, so the ``__main__`` guard below is load-bearing: without it the module
imports and exits 0 having printed nothing.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from mini_ork import eval_report as report_lib
from mini_ork import version
from mini_ork.context import RunContext

_EXIT_BY_VERDICT = {"READY": 0, "NOT_READY": 1, "INSUFFICIENT_DATA": 3}


def _home() -> Path:
    home = RunContext.from_env().home
    return Path(home) if home else Path(".mini-ork")


def _db_path(home: Path) -> Path:
    db = RunContext.from_env().db
    return Path(db) if db else Path(home) / "state.db"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini-ork eval-report",
        description="Release-readiness report for a recipe, read-only over "
                    "state.db.",
    )
    parser.add_argument("recipe", nargs="?", metavar="RECIPE",
                        help="the recipe to report on")
    parser.add_argument("--since", type=int, default=30, metavar="DAYS",
                        help="window size in days (default: 30)")
    parser.add_argument("--last", type=int, default=None, metavar="N",
                        help="only the N newest runs in the window")
    parser.add_argument("--format", choices=("md", "json"), default="md",
                        help="output format (default: md)")
    parser.add_argument("--out", default=None, metavar="FILE",
                        help="write the report to FILE instead of stdout")
    parser.add_argument("--gates", default=None, metavar="FILE",
                        help="release-gates YAML (default: <home>/config/"
                             "release-gates.yaml)")
    parser.add_argument("--verify", default=None, metavar="FILE",
                        help="verify a JSON report and exit 0 valid / 1 not")
    return parser


def _verify(home: Path, path: str) -> int:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(f"mini-ork eval-report: cannot read {path}: {exc}\n")
        return 2
    try:
        report = json.loads(text)
    except json.JSONDecodeError as exc:
        sys.stderr.write(f"mini-ork eval-report: {path} is not JSON: {exc}\n")
        return 1
    valid = report_lib.verify_report(home, report)
    sys.stdout.write("valid\n" if valid else "invalid\n")
    return 0 if valid else 1


def _generate(home: Path, ns: argparse.Namespace) -> int:
    tier = report_lib.load_tier(home)
    gates = report_lib.load_gates(home, ns.gates)
    db_path = _db_path(home)

    collected = report_lib.collect(
        db_path, ns.recipe, since_days=ns.since, last=ns.last,
        now=time.time())
    report = report_lib.compute(collected, gates)
    report["engine_version"] = version.__version__
    report["tier"] = tier
    report["generated_at"] = (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    report["db"] = str(Path(db_path).resolve())

    signing_key = None
    if tier == "secure":
        # Resolve the key (and refuse an unprotected chain) BEFORE any output
        # can exist, then redact everything so the signed payload is safe to
        # hand off the machine.
        signing_key = report_lib._signing_key()
        report = report_lib.redact_report(report, home)
        report["db"] = "<home>/state.db"

    report["digest"] = report_lib.compute_digest(report)
    if signing_key is not None:
        report["signature"] = report_lib.sign_report(report, signing_key)

    if ns.format == "json":
        payload = json.dumps(report, indent=2, sort_keys=True) + "\n"
    else:
        payload = report_lib.render_markdown(report)

    if ns.out:
        out_path = Path(ns.out)
        out_path.write_text(payload, encoding="utf-8")
        os.chmod(out_path, 0o644)
        sys.stderr.write(str(out_path) + "\n")
    else:
        sys.stdout.write(payload)

    return _EXIT_BY_VERDICT.get(report["verdict"], 1)


def main(argv=None) -> int:
    parser = _build_parser()
    try:
        ns = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse already printed its message; hand the code back so an
        # in-process caller sees an int rather than a raised SystemExit.
        return exc.code if isinstance(exc.code, int) else 2

    home = _home()
    try:
        if ns.verify:
            return _verify(home, ns.verify)
        if not ns.recipe:
            parser.print_usage(sys.stderr)
            sys.stderr.write(
                "mini-ork eval-report: a recipe is required "
                "(or use --verify FILE)\n")
            return 2
        return _generate(home, ns)
    except FileNotFoundError as exc:
        sys.stderr.write(f"mini-ork eval-report: {exc}\n")
        return 2
    except (ValueError, report_lib.ReportConfigError) as exc:
        sys.stderr.write(f"mini-ork eval-report: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
