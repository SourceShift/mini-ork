"""``mini-ork ledger`` — sync, inspect and verify the verdict ledger.

The engine lives in :mod:`mini_ork.verify.ledger`; this is the shell surface
over it. ``ledger sync`` pulls terminal runs from ``state.db`` into
``<home>/ledger/verdicts.jsonl``; ``show`` reads one record; ``verify``
re-checks the hash chain (and optionally re-hashes the evidence); ``stats``
summarises admissions and the reasons behind them.

Exit codes::

    0  ok
    1  a problem was found (``verify``), or no such record (``show``)
    2  usage or configuration error

The ``__main__`` guard below is load-bearing: the subcommand registry dispatches
this as ``python -m mini_ork.cli.ledger_cmd``.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from mini_ork.context import RunContext
from mini_ork.verify import ledger

EXIT_OK = 0
EXIT_PROBLEM = 1
EXIT_USAGE = 2


def _context() -> tuple[Path, str | None]:
    """``(home, db_path)`` from the run-context environment.

    ``MINI_ORK_HOME`` names the home (``.mini-ork`` when unset) and
    ``MINI_ORK_DB``, when set, overrides ``<home>/state.db``.
    """
    context = RunContext.from_env()
    home = Path(context.home) if context.home else Path(".mini-ork")
    return home, (context.db or None)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini-ork ledger",
        description="A tamper-evident, append-only ledger of run decisions.",
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    syn = sub.add_parser("sync", help="append records for new terminal runs")
    syn.add_argument("--limit", type=int, default=None, metavar="N",
                     help="append at most N new records")
    syn.add_argument("--json", action="store_true", help="emit JSON")

    show = sub.add_parser("show", help="print one run's ledger record")
    show.add_argument("run_id", metavar="RUN_ID")
    show.add_argument("--json", action="store_true", help="emit JSON")

    ver = sub.add_parser("verify", help="check the hash chain")
    ver.add_argument("--evidence", action="store_true",
                     help="also re-hash every evidence file")
    ver.add_argument("--json", action="store_true", help="emit JSON")

    sta = sub.add_parser("stats", help="count admissions and top reasons")
    sta.add_argument("--json", action="store_true", help="emit JSON")
    return parser


def _print_json(payload) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _cmd_sync(args, home: Path, db_path: str | None) -> int:
    appended = ledger.sync(home, db_path=db_path, limit=args.limit)
    if args.json:
        _print_json({"appended": appended})
        return EXIT_OK
    if not appended:
        sys.stdout.write("Ledger is up to date; nothing appended.\n")
        return EXIT_OK
    for run_id in appended:
        sys.stdout.write(f"appended {run_id}\n")
    return EXIT_OK


def _cmd_show(args, home: Path) -> int:
    record = next(
        (item for item in ledger.read_records(home)
         if isinstance(item, dict) and item.get("run_id") == args.run_id),
        None,
    )
    if record is None:
        sys.stderr.write(f"mini-ork ledger: no record for {args.run_id}\n")
        return EXIT_PROBLEM
    if args.json:
        _print_json(record)
        return EXIT_OK
    sys.stdout.write(f"run_id:         {record.get('run_id')}\n")
    sys.stdout.write(f"seq:            {record.get('seq')}\n")
    sys.stdout.write(f"recipe:         {record.get('recipe')}\n")
    sys.stdout.write(f"task_status:    {record.get('task_status')}\n")
    sys.stdout.write(f"verdict:        {record.get('verdict')}\n")
    sys.stdout.write(f"levels_decision:{record.get('levels_decision')}\n")
    sys.stdout.write(f"admission:      {record.get('admission')}\n")
    for reason in record.get("admission_reasons") or []:
        sys.stdout.write(f"  reason: {reason}\n")
    sys.stdout.write(f"proof_ref:      {record.get('proof_ref')}\n")
    sys.stdout.write(f"record_hash:    {record.get('record_hash')}\n")
    sys.stdout.write(f"recorded_at:    {record.get('recorded_at')}\n")
    return EXIT_OK


def _cmd_verify(args, home: Path) -> int:
    result = ledger.verify(home, check_evidence=args.evidence)
    if args.json:
        _print_json(result)
    elif result["ok"]:
        count = len(result["records"])
        sys.stdout.write(f"OK: {count} record(s) verified\n")
    else:
        sys.stdout.write(
            f"FAIL: first bad record at seq {result['first_bad_seq']}\n")
        for problem in result["problems"]:
            sys.stdout.write(f"  {problem}\n")
    return EXIT_OK if result["ok"] else EXIT_PROBLEM


def _stats_payload(records) -> dict:
    counts = {ledger.ADMIT: 0, ledger.DENY: 0}
    reasons: dict[str, int] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        decision = record.get("admission")
        if decision in counts:
            counts[decision] += 1
        for reason in record.get("admission_reasons") or []:
            key = str(reason)
            reasons[key] = reasons.get(key, 0) + 1
    ordered = sorted(reasons.items(), key=lambda item: (-item[1], item[0]))
    return {
        "total": len(records),
        "admission": counts,
        "top_reasons": [{"reason": reason, "count": count}
                        for reason, count in ordered],
    }


def _cmd_stats(args, home: Path) -> int:
    payload = _stats_payload(ledger.read_records(home))
    if args.json:
        _print_json(payload)
        return EXIT_OK
    counts = payload["admission"]
    sys.stdout.write(f"records: {payload['total']}\n")
    sys.stdout.write(f"ADMIT:   {counts[ledger.ADMIT]}\n")
    sys.stdout.write(f"DENY:    {counts[ledger.DENY]}\n")
    if payload["top_reasons"]:
        sys.stdout.write("top admission reasons:\n")
    for entry in payload["top_reasons"]:
        sys.stdout.write(f"  {entry['count']:>4}  {entry['reason']}\n")
    return EXIT_OK


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    home, db_path = _context()
    try:
        if args.verb == "sync":
            return _cmd_sync(args, home, db_path)
        if args.verb == "show":
            return _cmd_show(args, home)
        if args.verb == "verify":
            return _cmd_verify(args, home)
        if args.verb == "stats":
            return _cmd_stats(args, home)
    except ledger.LedgerConfigError as exc:
        sys.stderr.write(f"mini-ork ledger: {exc}\n")
        return EXIT_USAGE
    except FileNotFoundError as exc:
        sys.stderr.write(f"mini-ork ledger: {exc}\n")
        return EXIT_USAGE
    except sqlite3.Error as exc:
        sys.stderr.write(f"mini-ork ledger: state.db is unreadable: {exc}\n")
        return EXIT_USAGE
    sys.stderr.write(f"mini-ork ledger: unknown verb {args.verb!r}\n")
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
