"""``mini-ork db-mirror`` — mirror a home's run state into Postgres.

Thin shell over :mod:`mini_ork.stores.pg_mirror`. SQLite stays authoritative;
this copies the selected tables into ``mo_``-prefixed Postgres tables tagged
with a home id. The DSN is never passed on the command line: ``--dsn-env``
names a vault/env key (default ``MINI_ORK_PG_DSN``).

Exit codes::

    0  ok
    1  at least one table failed (the others still mirrored)
    2  usage, configuration, driver-missing or connection error

The ``__main__`` guard below is load-bearing: the subcommand registry
dispatches this as ``python -m mini_ork.cli.db_mirror_cmd``.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

from mini_ork.context import RunContext
from mini_ork.stores import pg_mirror
from mini_ork.stores.policy_store import sqlite_db_path

EXIT_OK = 0
EXIT_TABLE_FAILED = 1
EXIT_USAGE = 2

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini-ork db-mirror",
        description="Incrementally mirror a home's SQLite run state into Postgres.",
        # No prefix matching: `--home` (a db-parity option) must not silently
        # become `--home-id` and write a path into every row's _home_id.
        allow_abbrev=False,
    )
    parser.add_argument("--dsn-env", default="MINI_ORK_PG_DSN", metavar="NAME",
                        help="vault/env key holding the Postgres DSN "
                             "(default: MINI_ORK_PG_DSN)")
    parser.add_argument("--tables", default=None, metavar="a,b",
                        help="comma-separated tables to mirror "
                             "(default: the five run-state tables)")
    parser.add_argument("--home-id", default=None, metavar="X",
                        help="home id written to _home_id (default: the random "
                             "16-hex id persisted in pg-mirror-state.json)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the planned DDL and row counts; connect to nothing")
    parser.add_argument("--watch", type=float, default=None, metavar="SECONDS",
                        help="repeat the mirror every SECONDS until interrupted")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    return parser


def _parse_tables(raw: str | None) -> list[str]:
    if raw is None:
        return list(pg_mirror.DEFAULT_TABLES)
    tables = [item.strip() for item in raw.split(",") if item.strip()]
    if not tables:
        raise ValueError("--tables listed no table names")
    for table in tables:
        if not _IDENT_RE.match(table):
            raise ValueError(f"invalid table name: {table!r}")
    return tables


def _context_home() -> tuple[Path, str]:
    context = RunContext.from_env()
    home = Path(context.home) if context.home else Path(".mini-ork")
    return home, sqlite_db_path(home)


def _print_json(payload) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _print_plan(plan: list[dict], as_json: bool) -> None:
    if as_json:
        _print_json({"tables": plan})
        return
    for item in plan:
        if item["status"] == "missing":
            sys.stdout.write(
                f"-- {item['table']}: not present in SQLite; skipped\n"
            )
            continue
        sys.stdout.write(f"-- {item['table']}: {item['rows']} row(s) to mirror\n")
        sys.stdout.write(item["ddl"] + "\n")


def _print_report(report: dict, as_json: bool) -> None:
    if as_json:
        _print_json(report)
        return
    sys.stdout.write(
        f"home id {report['home_id']} -> {report['postgres']} "
        f"(tier {report['tier']})\n"
    )
    for item in report["tables"]:
        if item["status"] == "missing":
            sys.stdout.write(
                f"  {item['table']}: skipped (not in SQLite)\n"
            )
        elif item["status"] == "failed":
            sys.stdout.write(
                f"  {item['table']}: FAILED: {item.get('error', 'unknown error')}\n"
            )
        else:
            sys.stdout.write(
                f"  {item['table']} -> mo_{item['table']}: {item['rows']} row(s)\n"
            )


def _failed(report: dict) -> bool:
    return any(item["status"] == "failed" for item in report["tables"])


def _watch(args, home: Path, db_path: str, tables: list[str], home_id: str) -> int:
    """Mirror on a loop until interrupted.

    A *connection* failure is transient — the database may be restarting — so
    it is logged and retried on the next tick. A configuration error (missing
    DSN, missing driver, unprotected secure tier) will not fix itself, so it
    ends the watch with exit 2. Any other exception is logged by type only
    (never a message that might carry the DSN) and retried.
    """
    while True:
        try:
            report = pg_mirror.mirror(db_path, tables, home_id, args.dsn_env, home)
        except pg_mirror.MirrorConnectionError as exc:
            sys.stderr.write(f"mini-ork db-mirror: retrying after {exc}\n")
        except pg_mirror.MirrorConfigError as exc:
            sys.stderr.write(f"mini-ork db-mirror: {exc}\n")
            return EXIT_USAGE
        except KeyboardInterrupt:
            return EXIT_OK
        except Exception as exc:  # noqa: BLE001 - logged by type, then retried
            sys.stderr.write(
                f"mini-ork db-mirror: retrying after unexpected "
                f"{type(exc).__name__}\n")
        else:
            _print_report(report, args.json)
        try:
            time.sleep(args.watch)
        except KeyboardInterrupt:
            return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        tables = _parse_tables(args.tables)
    except ValueError as exc:
        sys.stderr.write(f"mini-ork db-mirror: {exc}\n")
        return EXIT_USAGE

    home, db_path = _context_home()
    home_id = args.home_id or pg_mirror.default_home_id(home)

    if args.dry_run:
        try:
            planned = pg_mirror.plan(db_path, tables)
        except pg_mirror.MirrorConfigError as exc:
            sys.stderr.write(f"mini-ork db-mirror: {exc}\n")
            return EXIT_USAGE
        _print_plan(planned, args.json)
        return EXIT_OK

    if args.watch is not None:
        return _watch(args, home, db_path, tables, home_id)

    try:
        report = pg_mirror.mirror(db_path, tables, home_id, args.dsn_env, home)
    except pg_mirror.MirrorConfigError as exc:
        sys.stderr.write(f"mini-ork db-mirror: {exc}\n")
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - never print a message that may carry the DSN
        # The mirror scrubs the DSN out of the errors it raises. Anything else
        # escaping here is not a configured failure, so report only its type;
        # an unscrubbed message could otherwise echo the connection string.
        sys.stderr.write(
            f"mini-ork db-mirror: unexpected error ({type(exc).__name__}); "
            "the connection string is never printed\n")
        return EXIT_USAGE

    _print_report(report, args.json)
    return EXIT_TABLE_FAILED if _failed(report) else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
