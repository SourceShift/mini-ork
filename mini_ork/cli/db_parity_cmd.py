"""``mini-ork db-parity`` — prove the Postgres mirror matches SQLite.

For the ``N`` newest runs in a home's SQLite ``state.db``, every
:class:`mini_ork.stores.run_history.RunHistory` method is run on both the
SQLite adapter and the Postgres adapter over ``mo_<table>``, and the rows are
compared after :func:`normalise_row`. A run whose SQLite ``updated_at`` key is
newer than the mirror's ``task_runs`` watermark is reported as *pending* (not
yet mirrored) and is never a divergence.

The DSN is never passed on the command line: ``--dsn-env`` names a vault/env
key (default ``MO_STORE_PG_DSN_ENV`` or ``MINI_ORK_PG_DSN``) resolved through
the same code ``mini-ork db-mirror`` uses, so the secure-tier ``sslmode`` rule
and DSN scrubbing apply unchanged.

Exit codes::

    0  no divergence
    1  divergence found
    2  configuration or connection error
    3  the mirror holds no rows for this home id (run ``mini-ork db-mirror``)

The ``__main__`` guard below is load-bearing: the subcommand registry
dispatches this as ``python -m mini_ork.cli.db_parity_cmd``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from mini_ork.context import RunContext
from mini_ork.sqlite_read import connect_readonly
from mini_ork.stores import pg_mirror
from mini_ork.stores.policy_store import DEFAULT_PG_DSN_ENV
from mini_ork.stores.run_history import (
    PostgresRunHistory,
    SqliteRunHistory,
    compare_stores,
)

EXIT_OK = 0
EXIT_DIVERGED = 1
EXIT_USAGE = 2
EXIT_EMPTY_MIRROR = 3

EMPTY_MIRROR_HINT = (
    "the postgres mirror holds no rows for this home id; "
    "run `mini-ork db-mirror` first"
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini-ork db-parity",
        description="Compare a home's SQLite run history with its Postgres "
                    "mirror and report divergence.",
    )
    parser.add_argument("--home", default=None, metavar="DIR",
                        help="home directory holding state.db and "
                             "pg-mirror-state.json (default: $MINI_ORK_HOME)")
    parser.add_argument("--dsn-env", default=None, metavar="NAME",
                        help="vault/env key holding the Postgres DSN "
                             f"(default: ${DEFAULT_PG_DSN_ENV})")
    parser.add_argument("--runs", type=int, default=50, metavar="N",
                        help="compare the N newest runs (default: 50)")
    parser.add_argument("--json", action="store_true", help="emit one JSON object")
    return parser


def _connect(dsn):
    """Open the Postgres connection through the shared ``pg_mirror`` seam."""
    return pg_mirror._connect(dsn)


def _sqlite_db_path(home: Path) -> str:
    """The SQLite file to compare, resolved like ``db-mirror``/``run_history_store``.

    ``MO_STORE_DB`` wins, then ``MINI_ORK_DB``, then ``<home>/state.db`` — so an
    explicit ``--home`` selects the home for the mirror state and the DSN while
    still deferring to an environment override for the database file.
    """
    return (
        os.environ.get("MO_STORE_DB")
        or os.environ.get("MINI_ORK_DB")
        or str(home / "state.db")
    )


def _err(message: str) -> None:
    sys.stderr.write(f"mini-ork db-parity: {message}\n")


def _print_json(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _task_runs_state(state: dict, target: str) -> dict:
    """The mirrored ``task_runs`` state entry for ``target``, when well-shaped."""
    targets = state.get("targets")
    if not isinstance(targets, dict):
        return {}
    entry = targets.get(target)
    if not isinstance(entry, dict):
        return {}
    tables = entry.get("tables")
    if not isinstance(tables, dict):
        return {}
    run_table = tables.get("task_runs")
    return run_table if isinstance(run_table, dict) else {}


def _raw_watermark(state: dict, target: str):
    """The mirrored ``task_runs`` watermark for ``target``, if recorded."""
    return _task_runs_state(state, target).get("watermark")


def _sent_at_watermark(state: dict, target: str) -> dict:
    """The ``task_runs`` ``sent_at_watermark`` token map for ``target``.

    The mirror records the primary-key token of every row it sent *at* the
    watermark; a same-second row whose token is absent has not been mirrored.
    """
    sent = _task_runs_state(state, target).get("sent_at_watermark")
    return sent if isinstance(sent, dict) else {}


def _pending_context(db_path: str, state: dict, target: str, runs: list[dict]):
    """Normalize the stored watermark, each run's key, and the sent-token map.

    Both key conversions reuse
    :func:`mini_ork.stores.pg_mirror._normalize_watermark` — the same
    normalization the mirror's query uses — so a legacy text watermark and a
    text ``updated_at`` are compared as the same integer key the mirror
    advanced to. The sent-token map is read verbatim; it is already JSON-safe.
    """
    raw = _raw_watermark(state, target)
    if raw is None:
        return None, {}, {}
    try:
        conn = connect_readonly(db_path)
    except Exception:  # noqa: BLE001 - a missing db leaves nothing to make pending
        return None, {}, _sent_at_watermark(state, target)
    try:
        watermark = pg_mirror._normalize_watermark(conn, raw)
        keys = {}
        for run in runs:
            run_id = run.get("id")
            if run_id is None:
                continue
            keys[str(run_id)] = pg_mirror._normalize_watermark(
                conn, run.get("updated_at"))
    finally:
        conn.close()
    return watermark, keys, _sent_at_watermark(state, target)


def _print_report(report: dict) -> None:
    sys.stdout.write(
        f"home id {report['home_id']} -> {report['target']}: "
        f"{report['runs_checked']} run(s) checked, "
        f"{len(report['pending'])} pending\n"
    )
    for item in report["pending"]:
        sys.stdout.write(
            f"  pending (not yet mirrored): {item['run_id']} "
            f"(updated_at key {item['updated_at_key']})\n"
        )
    for line in report["divergences"]:
        sys.stdout.write(f"  divergence: {line}\n")
    if not report["divergences"]:
        sys.stdout.write("  no divergence\n")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    home = Path(args.home) if args.home else Path(
        RunContext.from_env().home or ".mini-ork")
    db_path = _sqlite_db_path(home)
    dsn_env = args.dsn_env or os.environ.get(
        "MO_STORE_PG_DSN_ENV") or DEFAULT_PG_DSN_ENV
    runs = max(0, args.runs)

    try:
        dsn, _tier = pg_mirror._resolve_dsn(dsn_env, home)
    except pg_mirror.MirrorConfigError as exc:
        _err(str(exc))
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - never print a DSN-bearing message
        _err(f"unexpected configuration error ({type(exc).__name__}); "
             "the connection string is never printed")
        return EXIT_USAGE

    target = pg_mirror.describe_dsn(dsn)
    state = pg_mirror._load_raw_state(home)
    home_id = state.get("home_id")
    if not isinstance(home_id, str):
        home_id = None

    sqlite_store = SqliteRunHistory(db_path)
    try:
        sqlite_runs = sqlite_store.list_runs(limit=runs)
    except Exception as exc:  # noqa: BLE001 - a missing/corrupt db is a config error
        _err(f"cannot read SQLite run history: {type(exc).__name__}")
        return EXIT_USAGE

    watermark, keys, sent = _pending_context(
        db_path, state, target, sqlite_runs)

    try:
        conn = _connect(dsn)
    except pg_mirror.MirrorConfigError as exc:
        _err(str(exc))
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - type only: never echo the DSN
        _err(f"cannot connect ({type(exc).__name__}); "
             "the connection string is never printed")
        return EXIT_USAGE

    postgres_store = None
    try:
        postgres_store = PostgresRunHistory(conn, home_id)
        report = compare_stores(
            sqlite_store,
            postgres_store,
            sqlite_runs,
            home_id=home_id,
            target=target,
            keys=keys,
            watermark=watermark,
            sent=sent,
        )
    except Exception as exc:  # noqa: BLE001 - type only: never echo the DSN
        _err(f"parity check failed ({type(exc).__name__}); "
             "the connection string is never printed")
        return EXIT_USAGE
    finally:
        # Close through the adapter (its ``close()`` closes the connection) and
        # then the connection itself, so the handle is released on every path.
        # Both closes are guarded: a raising close on a dead handle must not
        # escape this ``finally`` and mask the report (or its exit code).
        close = getattr(postgres_store, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001  fallback-guard: allow: closing an already-dead handle is harmless and must not mask the report
                pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001  fallback-guard: allow: closing an already-dead handle is harmless and must not mask the report
            pass

    empty_mirror = report.pop("empty_mirror", False)
    if empty_mirror:
        if args.json:
            _print_json({**report, "hint": EMPTY_MIRROR_HINT})
        else:
            _err(EMPTY_MIRROR_HINT)
        return EXIT_EMPTY_MIRROR

    if args.json:
        _print_json(report)
    else:
        _print_report(report)
    return EXIT_DIVERGED if report["divergences"] else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
