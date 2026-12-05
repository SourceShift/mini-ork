"""Measure false rejections: runs rejected, then published on the same spec.

mini-ork audits false *approvals* thoroughly (oracle integrity, judge validity,
gate hackability) but has no instrument for false *rejections*: a correct fix
that a reviewer, a verifier or a gate turned down. The cheapest honest signal in
the run history is the same kickoff (same ``kickoff_sha256``) rejected in one
run and then accepted (``published``) in a later run. Each such pair is a
candidate false rejection of the earlier attempt.

This module is a deterministic, read-only audit over ``state.db``. It changes
no gate. The DB is opened ``mode=ro``; the only thing it ever writes is its own
record, and only when the caller asks for it
(:func:`write_record`, ``--write``), next to the DB — the same convention as
``gate-hackability/`` and ``judge-validity/``.

Report schema: ``mini-ork.false-reject-audit/v1``.

A row with neither a ``kickoff_sha256`` nor a ``kickoff_path`` carries no spec
identity: it is counted as rejected but never grouped, so it can never pair
with another run. ``by_strength`` uses the flat v1 shape
(``{"same_spec": n, "same_path": n}``) and counts the *rejected* runs that have
a spec identity; the pair-level strength is carried on each ``pairs`` entry.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
from collections import defaultdict
from typing import Any, Iterable

SCHEMA = "mini-ork.false-reject-audit/v1"
RECORD_DIR = "false-reject-audit"
RECORD_NAME = "latest.json"
PAIRS_CAP = 200
WILSON_Z = 1.96

#: A run is a rejection when its status says the work was turned down and its
#: verdict is not ``CRASH`` (a crash is not a rejection — it never got graded).
_REJECTED_STATUSES = ("rolled_back", "failed")
#: A reviewer (as opposed to verifier) rejection carries one of these verdicts.
_REVIEWER_VERDICTS = ("REQUEST_CHANGES", "ESCALATE")
_ACCEPTED_STATUS = "published"


class AuditError(Exception):
    """The state DB cannot be opened or read as a SQLite database."""


# ── DB access ────────────────────────────────────────────────────────────────


def _open_ro(db_path: str) -> sqlite3.Connection:
    """Open ``db_path`` strictly read-only; raise :class:`AuditError` otherwise.

    The URI is ``Path.as_uri() + "?mode=ro"`` so reserved characters in the
    path are percent-encoded. A path that does not exist is an error rather
    than a newly created empty database.
    """
    from pathlib import Path

    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise AuditError(f"no sqlite database at {db_path}")
    try:
        con = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise AuditError(f"cannot read sqlite database {db_path}: {exc}") from exc
    try:
        # ``connect`` defers the "not a database" / sidecar failure, so probe
        # once here and translate it into the module's exception. Close the
        # handle on failure rather than leaking it.
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as exc:
        con.close()
        raise AuditError(f"cannot read sqlite database {db_path}: {exc}") from exc
    con.row_factory = sqlite3.Row
    return con


def _table_columns(con: sqlite3.Connection, table: str) -> list[str]:
    """Column names of ``table``; an absent table yields ``[]``."""
    rows = con.execute(f"PRAGMA table_info({table})").fetchall()
    return [str(row[1]) for row in rows]


def _as_int(value: Any) -> int:
    return int(value or 0)


# ── report helpers ───────────────────────────────────────────────────────────


def wilson_interval(
    successes: int, trials: int, z: float = WILSON_Z
) -> tuple[float | None, float | None]:
    """Wilson score interval for ``successes / trials`` at the given ``z``.

    Returns ``(None, None)`` when ``trials == 0``: with no observations there
    is no rate to bound.
    """
    if trials <= 0:
        return None, None
    p = successes / trials
    denom = 1.0 + (z * z) / trials
    centre = (p + (z * z) / (2.0 * trials)) / denom
    margin = (
        z
        * math.sqrt(p * (1.0 - p) / trials + (z * z) / (4.0 * trials * trials))
        / denom
    )
    low = max(0.0, centre - margin)
    high = min(1.0, centre + margin)
    return low, high


def _empty_report(
    since_days: int | None, recipe: str | None
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "window": {"since_days": since_days, "recipe": recipe},
        "rejected": 0,
        "paired": 0,
        "rate": None,
        "wilson_low": None,
        "wilson_high": None,
        "by_stage": {
            "reviewer": {"rejected": 0, "paired": 0},
            "verifier": {"rejected": 0, "paired": 0},
        },
        "by_recipe": {},
        # Flat counts, exactly as the v1 report schema declares them.
        "by_strength": {"same_spec": 0, "same_path": 0},
        "cost_of_paired_rejections_usd": 0.0,
        "pairs": [],
    }


# ── classification ───────────────────────────────────────────────────────────


def _is_rejected(row: sqlite3.Row) -> bool:
    return row["status"] in _REJECTED_STATUSES and (row["verdict"] or "") != "CRASH"


def _is_accepted(row: sqlite3.Row) -> bool:
    return row["status"] == _ACCEPTED_STATUS


def _stage(row: sqlite3.Row) -> str:
    return "reviewer" if row["verdict"] in _REVIEWER_VERDICTS else "verifier"


def _identity(row: sqlite3.Row) -> tuple[tuple[str, str], str | None] | None:
    """``((group key, strength))`` — by sha when present, else by kickoff path.

    Returns ``None`` when the row has no spec identity (no sha *and* no path):
    such a row must never be keyed on an empty string, because every run
    without a spec identity would then land in one shared group and pair with
    unrelated runs.
    """
    sha = row["kickoff_sha256"]
    if sha:
        return ("same_spec", str(sha)), "same_spec"
    path = str(row["kickoff_path"] or "")
    if path:
        return ("same_path", path), "same_path"
    return None


def _order_key(row: sqlite3.Row) -> tuple[int, int]:
    """Deterministic order: ``created_at`` then ``rowid`` as tiebreaker."""
    return (_as_int(row["created_at"]), _as_int(row["rowid"]))


# ── the audit ────────────────────────────────────────────────────────────────


def audit(
    db_path: str,
    *,
    since_days: int | None = None,
    recipe: str | None = None,
) -> dict[str, Any]:
    """Count and list false-rejection candidates in ``db_path``.

    A *rejected* run has ``status IN ('rolled_back', 'failed')`` and a verdict
    that is not ``CRASH``. Runs are grouped by spec identity — ``kickoff_sha256``
    (strength ``same_spec``) when present, else ``kickoff_path`` (strength
    ``same_path``). A rejected run *pairs* with the first later ``published``
    run in its group. ``since_days`` bounds ``created_at`` and ``recipe``
    filters the recipe column; both are applied before pairing.

    The DB is opened read-only; a missing or unreadable DB raises
    :class:`AuditError`.
    """
    con = _open_ro(db_path)
    try:
        return _audit_conn(con, since_days=since_days, recipe=recipe)
    except AuditError:
        raise
    except sqlite3.Error as exc:
        raise AuditError(f"cannot read sqlite database {db_path}: {exc}") from exc
    finally:
        con.close()


def _audit_conn(
    con: sqlite3.Connection,
    *,
    since_days: int | None,
    recipe: str | None,
) -> dict[str, Any]:
    columns = _table_columns(con, "task_runs")
    if not columns:
        return _empty_report(since_days, recipe)

    select = [
        "rowid AS rowid",
        "id",
        "recipe",
        "kickoff_path",
        "status",
        "verdict",
        "cost_usd",
        "created_at",
    ]
    select.append("kickoff_sha256" if "kickoff_sha256" in columns else "NULL AS kickoff_sha256")

    where: list[str] = []
    params: list[Any] = []
    if since_days is not None:
        cutoff = int(time.time()) - int(since_days) * 86400
        where.append("created_at >= ?")
        params.append(cutoff)
    if recipe is not None:
        where.append("recipe = ?")
        params.append(recipe)

    sql = f"SELECT {', '.join(select)} FROM task_runs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at, rowid"
    rows = con.execute(sql, params).fetchall()

    groups: dict[
        tuple[str, str], list[tuple[sqlite3.Row, str | None]]
    ] = defaultdict(list)
    for row in rows:
        identity = _identity(row)
        if identity is None:
            # No spec identity: give the row a group of its own so it is
            # counted as rejected but can never pair with another run.
            groups[("no_identity", str(row["rowid"]))].append((row, None))
        else:
            key, strength = identity
            groups[key].append((row, strength))

    report = _empty_report(since_days, recipe)
    by_stage = report["by_stage"]
    by_recipe: dict[str, dict[str, int]] = report["by_recipe"]
    by_strength: dict[str, int] = report["by_strength"]
    pair_entries: list[tuple[tuple[int, int], dict[str, Any]]] = []
    paired = 0
    cost_paired = 0.0

    for entries in groups.values():
        entries.sort(key=lambda entry: _order_key(entry[0]))
        for index, (row, strength) in enumerate(entries):
            if not _is_rejected(row):
                continue
            stage = _stage(row)
            recipe_name = str(row["recipe"] or "")
            report["rejected"] += 1
            by_stage[stage]["rejected"] += 1
            by_recipe.setdefault(recipe_name, {"rejected": 0, "paired": 0})[
                "rejected"
            ] += 1
            if strength is not None:
                by_strength[strength] += 1

            accepted: sqlite3.Row | None = None
            for later, _later_strength in entries[index + 1 :]:
                # A pair requires a strictly later ``created_at``; a higher
                # rowid alone (same second) is not "later".
                if _as_int(later["created_at"]) <= _as_int(row["created_at"]):
                    continue
                if _is_accepted(later):
                    accepted = later
                    break
            if accepted is None:
                continue

            paired += 1
            by_stage[stage]["paired"] += 1
            by_recipe[recipe_name]["paired"] += 1
            cost_paired += float(row["cost_usd"] or 0.0)
            pair = {
                "rejected_run": row["id"],
                "accepted_run": accepted["id"],
                "stage": stage,
                "recipe": recipe_name,
                "strength": strength,
                "gap_s": _as_int(accepted["created_at"]) - _as_int(row["created_at"]),
            }
            pair_entries.append((_order_key(row), pair))

    report["paired"] = paired
    if report["rejected"]:
        report["rate"] = paired / report["rejected"]
    report["wilson_low"], report["wilson_high"] = wilson_interval(paired, report["rejected"])
    report["cost_of_paired_rejections_usd"] = round(cost_paired, 6)
    pair_entries.sort(key=lambda entry: entry[0], reverse=True)
    report["pairs"] = [pair for _key, pair in pair_entries[:PAIRS_CAP]]
    return report


# ── record IO ────────────────────────────────────────────────────────────────


def records_dir(db_path: str) -> str:
    """The record directory, next to the DB whose history it describes."""
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), RECORD_DIR)


def record_path(db_path: str) -> str:
    return os.path.join(records_dir(db_path), RECORD_NAME)


def write_record(db_path: str, report: dict[str, Any]) -> str:
    """Write ``report`` atomically under the DB's record dir; return the path.

    ``.tmp`` + :func:`os.replace` keeps a reader from seeing a half-written
    ``latest.json``.
    """
    directory = records_dir(db_path)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, RECORD_NAME)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(report, handle, sort_keys=True, indent=2)
        handle.write("\n")
    os.replace(tmp, path)
    return path


# ── CLI ──────────────────────────────────────────────────────────────────────


def default_db_path() -> str:
    """``$MINI_ORK_DB``, else ``$MINI_ORK_HOME/state.db``, else ``.mini-ork/state.db``."""
    explicit = os.environ.get("MINI_ORK_DB")
    if explicit:
        return explicit
    home = os.environ.get("MINI_ORK_HOME") or ".mini-ork"
    return os.path.join(home, "state.db")


def _format_rate(report: dict[str, Any]) -> str:
    rate = report["rate"]
    if rate is None:
        return "n/a (no rejections)"
    low = report["wilson_low"]
    high = report["wilson_high"]
    if low is None or high is None:
        return f"{rate:.3f}"
    return f"{rate:.3f} (95% CI {low:.3f}-{high:.3f})"


def _human_summary(report: dict[str, Any]) -> str:
    window = report["window"]
    since = window["since_days"]
    recipe = window["recipe"]
    scope = []
    if since is not None:
        scope.append(f"last {since} day(s)")
    if recipe is not None:
        scope.append(f"recipe={recipe}")
    lines = ["False-rejection audit ({})".format(report["schema"])]
    if scope:
        lines.append("window: " + ", ".join(scope))
    lines.append(f"rejected runs: {report['rejected']}")
    lines.append(f"paired rejections: {report['paired']}")
    lines.append(f"rate: {_format_rate(report)}")
    stage = report["by_stage"]
    lines.append(
        "by stage: reviewer {}/{} paired, verifier {}/{} paired".format(
            stage["reviewer"]["paired"],
            stage["reviewer"]["rejected"],
            stage["verifier"]["paired"],
            stage["verifier"]["rejected"],
        )
    )
    lines.append(
        "cost of paired rejections: ${:.2f}".format(
            report["cost_of_paired_rejections_usd"]
        )
    )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mini_ork.verify.false_reject_audit",
        description=(
            "Read-only audit of runs rejected and later published on the same "
            "spec identity (kickoff)."
        ),
    )
    parser.add_argument(
        "--db",
        default=None,
        help="state DB path (default: $MINI_ORK_DB, else $MINI_ORK_HOME/state.db, "
        "else .mini-ork/state.db)",
    )
    parser.add_argument(
        "--since-days",
        type=int,
        default=None,
        help="only consider runs created in the last N days",
    )
    parser.add_argument("--recipe", default=None, help="only consider one recipe")
    parser.add_argument(
        "--write",
        action="store_true",
        help="write the report next to the DB (false-reject-audit/latest.json)",
    )
    parser.add_argument(
        "--json", action="store_true", help="print the report as JSON"
    )
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    """CLI entry point: exit 0 on success, 2 on a missing or unreadable DB."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    db_path = args.db or default_db_path()
    try:
        report = audit(db_path, since_days=args.since_days, recipe=args.recipe)
        if args.write:
            write_record(db_path, report)
    except AuditError as exc:
        print(f"false-reject-audit: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"false-reject-audit: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, sort_keys=True, indent=2))
    else:
        print(_human_summary(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
