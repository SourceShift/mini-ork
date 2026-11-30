"""One read port over run history, with a SQLite and a Postgres adapter.

Phase 1 of the Postgres move (``docs/plans/2026-11-29-postgres-run-store.md``):
callers ask a :class:`RunHistory` for a run and its child rows and never learn
which store answers. SQLite (``<home>/state.db``) stays the source of truth;
the Postgres adapter reads the ``mo_<table>`` copies written by
``mini-ork db-mirror`` for one home id.

The port returns plain ``dict`` rows keyed by column name. Ordering is part of
the contract because two stores must agree: ``list_runs`` is newest first by
the *normalized* ``updated_at`` key (the same ``CASE typeof(...)`` expression
:mod:`mini_ork.stores.pg_mirror` uses — reused, not forked), ties broken by
``id``, and a row whose key is NULL sorts last. Child collections each have a
documented ``(order column, primary key)`` ordering.

SQLite does not enforce column types, so ``llm_calls.run_id`` is declared
INTEGER but holds text ids; both adapters compare the link column as text
(``CAST(run_id AS TEXT)`` / ``run_id::text``) instead of relying on type
affinity.

:func:`normalise_row` is the comparison currency: an int, the same value held
as ``bigint``, and the same value held as numeric text all collapse to one
decimal string, a float collapses to ``format(x, ".9g")``, bytes become hex.
``None`` stays distinct from ``""``.
"""
from __future__ import annotations

import os
import re
import sqlite3
from typing import Protocol

from mini_ork.sqlite_read import connect_readonly
from mini_ork.stores import pg_mirror

__all__ = [
    "PostgresRunHistory",
    "RunHistory",
    "SqliteRunHistory",
    "compare_stores",
    "normalise_row",
]

#: The five run-state tables, in the order the mirror copies them.
TABLES = (
    "task_runs",
    "node_attempts",
    "verifier_results",
    "llm_calls",
    "execution_traces",
)

#: Primary-key column per table.
PK_COLUMN = {
    "task_runs": "id",
    "node_attempts": "id",
    "verifier_results": "result_id",
    "llm_calls": "id",
    "execution_traces": "trace_id",
}

#: Columns the Postgres adapter adds for partitioning; never returned.
_INTERNAL_COLUMNS = frozenset({"_home_id", "_rowid"})

#: Postgres type families the ordering rules reason about.
_NUMERIC_TYPES = frozenset({
    "bigint", "integer", "smallint",
    "double precision", "real", "numeric", "decimal",
})

#: A text value shaped like an ISO-8601 timestamp (a timestamp worth casting).
#: Field ranges are bounded so ``2026-13-45 99:99:99`` sorts as NULL instead of
#: raising a cast error mid-query. A day past its month's end (Feb 30) still
#: matches this pattern; :func:`_pg_text_timestamp_expr` validates the day
#: against the month (leap years included) before the cast, so that shape sorts
#: as NULL too. The zone offset is bounded to exactly what SQLite's
#: ``strftime('%s', value)`` reads: ``Z`` or ``±HH:MM`` with ``HH`` in ``00``..
#: ``14`` and the ``:MM`` part mandatory (SQLite answers NULL for ``+05`` and
#: ``+15:00``). Accepting an offset SQLite cannot read would let the backends
#: order the same rows differently.
_TS_RE = (
    r"^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
    r"([ T]([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9]([.][0-9]+)?)?)?"
    r"(Z|[+-](0[0-9]|1[0-4]):[0-5][0-9])?$"
)
#: A text value shaped like a decimal number.
_NUM_RE = r"^[+-]?[0-9]+([.][0-9]+)?$"

_SIGNED_DIGITS = re.compile(r"[+-]?[0-9]+\Z")


class RunHistory(Protocol):
    """The read surface every run-history backend answers."""

    def get_run(self, run_id: str) -> dict | None:
        """The ``task_runs`` row for ``run_id``, or ``None``."""

    def list_runs(
        self,
        limit: int = 50,
        *,
        status: str | None = None,
        recipe: str | None = None,
    ) -> list[dict]:
        """Runs newest first, optionally filtered; at most ``limit`` rows."""

    def node_attempts(self, run_id: str) -> list[dict]:
        """Attempts ordered by ``(started_at, id)``."""

    def verifier_results(self, run_id: str) -> list[dict]:
        """Verifier results ordered by ``(created_at, result_id)``."""

    def llm_calls(self, run_id: str) -> list[dict]:
        """Model calls ordered by ``id``."""

    def execution_traces(self, run_id: str) -> list[dict]:
        """Traces ordered by ``(created_at, trace_id)``."""

    def run_cost(self, run_id: str) -> dict:
        """Call count, spend and token totals for the run (zeros when empty)."""


# ── normalization ───────────────────────────────────────────────────────────


def _normalise_value(value):
    """One column value in its comparison form."""
    if value is None:
        return None
    if isinstance(value, bool):          # before int: bool is an int subclass
        return int(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return format(value, ".9g")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, str) and _SIGNED_DIGITS.match(value):
        return str(int(value))
    return value


def normalise_row(row) -> dict:
    """Return ``row`` with every value in its comparison form.

    ``{"a": 5}`` and ``{"a": "5"}`` compare equal; ``0.1`` and
    ``0.1000000000001`` compare equal at nine significant digits; ``None``
    stays distinct from the empty string.
    """
    return {key: _normalise_value(value) for key, value in row.items()}


def _as_float(value) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _as_int(value) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0


def _cost_from_rows(rows: list[dict]) -> dict:
    """The documented ``run_cost`` shape, summed from ``llm_calls`` rows."""
    cost = 0.0
    input_tokens = 0
    output_tokens = 0
    for row in rows:
        cost += _as_float(row.get("cost_usd"))
        input_tokens += _as_int(row.get("input_tokens"))
        output_tokens += _as_int(row.get("output_tokens"))
    return {
        "llm_calls": len(rows),
        "cost_usd": cost,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


def _clamp_limit(limit) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return 50
    return value if value > 0 else 0


# ── SQLite adapter ──────────────────────────────────────────────────────────


def _sqlite_has_table(conn, table: str) -> bool:
    row = conn.execute(
        "select 1 from sqlite_master where type = 'table' and name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _sqlite_columns(conn, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"pragma table_info({pg_mirror._q(table)})")]


class SqliteRunHistory:
    """Read-only run history from a SQLite ``state.db``.

    Every method opens its own :func:`connect_readonly` handle and closes it,
    so an idle WAL database is handled the same way the rest of the runtime
    handles it. A missing table answers empty rather than raising.
    """

    def __init__(self, db_path) -> None:
        self._db_path = os.fspath(db_path)

    @property
    def db_path(self) -> str:
        return self._db_path

    def close(self) -> None:
        """No-op: each read opens and closes its own handle."""

    def __enter__(self) -> "SqliteRunHistory":
        return self

    def __exit__(self, *_exc) -> bool:
        self.close()
        return False

    def _read(self, fn):
        conn = connect_readonly(self._db_path)
        try:
            conn.row_factory = sqlite3.Row
            return fn(conn)
        finally:
            conn.close()

    def get_run(self, run_id: str) -> dict | None:
        def go(conn):
            if not _sqlite_has_table(conn, "task_runs"):
                return None
            if "id" not in _sqlite_columns(conn, "task_runs"):
                return None
            row = conn.execute(
                "select * from task_runs where cast(id as text) = ? limit 1",
                (str(run_id),),
            ).fetchone()
            return dict(row) if row is not None else None

        return self._read(go)

    def list_runs(
        self,
        limit: int = 50,
        *,
        status: str | None = None,
        recipe: str | None = None,
    ) -> list[dict]:
        limit = _clamp_limit(limit)
        if limit == 0:
            return []

        def go(conn):
            if not _sqlite_has_table(conn, "task_runs"):
                return []
            columns = _sqlite_columns(conn, "task_runs")
            where: list[str] = []
            params: list = []
            if status is not None:
                where.append("status = ?")
                params.append(status)
            if recipe is not None:
                where.append("recipe = ?")
                params.append(recipe)
            clause = (" where " + " and ".join(where)) if where else ""

            order: list[str] = []
            if "updated_at" in columns:
                key = pg_mirror._updated_at_key_sql()
                order.append(f"({key}) desc nulls last")
            if "id" in columns:
                order.append("cast(id as text) asc nulls first")
            order_sql = (" order by " + ", ".join(order)) if order else ""

            sql = f"select * from task_runs{clause}{order_sql} limit ?"
            params.append(limit)
            return [dict(row) for row in conn.execute(sql, params)]

        return self._read(go)

    def _children(
        self,
        table: str,
        run_id: str,
        order_columns: tuple[tuple[str, str, str], ...],
    ) -> list[dict]:
        def go(conn):
            if not _sqlite_has_table(conn, table):
                return []
            columns = _sqlite_columns(conn, table)
            if "run_id" not in columns:
                return []
            order = [
                f"{pg_mirror._q(name)} {direction} nulls {nulls}"
                for name, direction, nulls in order_columns
                if name in columns
            ]
            order_sql = (" order by " + ", ".join(order)) if order else ""
            sql = (
                f"select * from {pg_mirror._q(table)} "
                f"where cast(run_id as text) = ?{order_sql}"
            )
            return [dict(row) for row in conn.execute(sql, (str(run_id),))]

        return self._read(go)

    def node_attempts(self, run_id: str) -> list[dict]:
        return self._children(
            "node_attempts", run_id,
            (("started_at", "asc", "first"), ("id", "asc", "first")),
        )

    def verifier_results(self, run_id: str) -> list[dict]:
        return self._children(
            "verifier_results", run_id,
            (("created_at", "asc", "first"), ("result_id", "asc", "first")),
        )

    def llm_calls(self, run_id: str) -> list[dict]:
        return self._children(
            "llm_calls", run_id, (("id", "asc", "first"),),
        )

    def execution_traces(self, run_id: str) -> list[dict]:
        return self._children(
            "execution_traces", run_id,
            (("created_at", "asc", "first"), ("trace_id", "asc", "first")),
        )

    def run_cost(self, run_id: str) -> dict:
        return _cost_from_rows(self.llm_calls(run_id))


# ── Postgres adapter ────────────────────────────────────────────────────────


def _pg_text_timestamp_expr(ident: str) -> str:
    """A text timestamp as whole epoch seconds, or NULL when it is not a date.

    Two properties are load-bearing:

    * **Whole seconds.** ``floor(extract(epoch …))`` truncates the fractional
      part exactly as SQLite's ``strftime('%s', text)`` does, so a tie inside
      one second falls to the ``id`` tiebreak on both backends instead of
      being decided by a value SQLite already discarded.
    * **Never raises.** The regex admits a day in ``01``..``31`` even when the
      month is shorter, so ``2024-02-30T00:00:00Z`` would make a bare
      ``::timestamptz`` cast raise mid-query. The day is therefore validated
      against the month (leap years included) and the year against ``>= 1``
      *before* the cast; a value that fails is NULL and sorts last. Every
      ``substr``/``::int`` is inside a branch only reached once the regex has
      already matched, so malformed text never reaches an integer cast (an
      ``AND`` in a single ``CASE WHEN`` could be evaluated out of order).
    """
    year = f"(substr({ident}, 1, 4))::int"
    month = f"(substr({ident}, 6, 2))::int"
    day = f"(substr({ident}, 9, 2))::int"
    days_in_month = (
        f"(case"
        f" when {month} in (1, 3, 5, 7, 8, 10, 12) then 31"
        f" when {month} in (4, 6, 9, 11) then 30"
        # ``mod()``, never the ``%`` operator: this SQL is executed with
        # ``%s`` placeholders, and psycopg parses a bare ``%`` as the start of
        # a placeholder ("incomplete placeholder").
        f" when mod({year}, 400) = 0"
        f" or (mod({year}, 4) = 0 and mod({year}, 100) <> 0) then 29"
        f" else 28 end)"
    )
    valid = f"({year} >= 1 and {day} <= {days_in_month})"
    return (
        f"(case when {ident} ~ '{_TS_RE}' then"
        f" (case when {valid} then"
        f" floor(extract(epoch from ({ident})::timestamptz))"
        f" else null end)"
        f" when {ident} ~ '{_NUM_RE}' then ({ident})::numeric"
        f" else null end)"
    )


def _pg_order_expr(column: str, pg_type: str | None, *, temporal: bool) -> str | None:
    """An ordering expression that cannot raise on a value of the wrong shape.

    A numeric column is ordered directly. A *temporal* column Postgres holds as
    text is ordered through a regex-guarded expression: an ISO timestamp becomes
    whole epoch seconds, a decimal string becomes a number, and anything else
    becomes NULL (which sorts last under the explicit ``NULLS FIRST/LAST`` in
    every query) instead of raising a cast error. Identity columns (a text
    primary key used as a tiebreak) are ordered as text under ``collate "C"``:
    SQLite's ``cast(id as text)`` uses byte order, while a Postgres column
    without an explicit collation follows the *database* collation (under
    ``en_US.UTF-8`` that sorts ``run_a, run-b, Run-c`` where SQLite gives
    ``Run-c, run-b, run_a``), which would turn a whole-second tie into a
    spurious parity divergence.
    """
    if pg_type is None:
        return None
    ident = pg_mirror._ident(column)
    if pg_type in _NUMERIC_TYPES:
        return ident
    if temporal and pg_type in pg_mirror._TEXT_TYPES:
        return _pg_text_timestamp_expr(ident)
    if pg_type in pg_mirror._TEXT_TYPES:
        return f'{ident} collate "C"'
    return ident


class PostgresRunHistory:
    """Read-only run history from the ``mo_<table>`` mirror in Postgres.

    Every query is filtered by ``_home_id`` inside a read-only transaction and
    returns plain dicts with the internal ``_home_id`` / ``_rowid`` columns
    stripped. Column types (for ordering) come from
    ``information_schema.columns`` via :mod:`mini_ork.stores.pg_mirror`.
    """

    def __init__(self, conn, home_id) -> None:
        self._conn = conn
        self._home_id = home_id

    def close(self) -> None:
        """Close the Postgres connection (closing twice is harmless)."""
        self._conn.close()

    def __enter__(self) -> "PostgresRunHistory":
        return self

    def __exit__(self, *_exc) -> bool:
        self.close()
        return False

    def _readonly(self, fn):
        conn = self._conn
        try:
            conn.read_only = True
        except Exception:  # noqa: BLE001  fallback-guard: allow: a driver without a read_only attribute still answers the query read-only by role
            pass
        with conn.transaction():
            # SQLite's strftime('%s', text) reads a zone-less timestamp as UTC;
            # without this, ::timestamptz would use the server's zone and order
            # text timestamps hours away from the SQLite adapter.
            cursor = conn.cursor()
            try:
                cursor.execute("set local time zone 'UTC'")
            finally:
                cursor.close()
            return fn()

    def _types(self, table: str) -> dict[str, str] | None:
        return pg_mirror._pg_column_types(self._conn, "mo_" + table)

    def _select(
        self, sql: str, params: tuple, *, one: bool
    ):
        cursor = self._conn.cursor()
        try:
            cursor.execute(sql, params)
            rows = [cursor.fetchone()] if one else cursor.fetchall()
            columns = [desc[0] for desc in (cursor.description or ())]
        finally:
            cursor.close()
        stripped = [
            {k: v for k, v in dict(zip(columns, row)).items()
             if k not in _INTERNAL_COLUMNS}
            for row in rows
            if row is not None
        ]
        if one:
            return stripped[0] if stripped else None
        return stripped

    def get_run(self, run_id: str) -> dict | None:
        def go():
            types = self._types("task_runs")
            if types is None or "id" not in types:
                return None
            return self._select(
                "select * from mo_task_runs "
                "where _home_id = %s and cast(id as text) = %s limit 1",
                (self._home_id, str(run_id)),
                one=True,
            )

        return self._readonly(go)

    def list_runs(
        self,
        limit: int = 50,
        *,
        status: str | None = None,
        recipe: str | None = None,
    ) -> list[dict]:
        limit = _clamp_limit(limit)
        if limit == 0:
            return []

        def go():
            types = self._types("task_runs")
            if types is None:
                return []
            where = ["_home_id = %s"]
            params: list = [self._home_id]
            if status is not None and "status" in types:
                where.append("status = %s")
                params.append(status)
            if recipe is not None and "recipe" in types:
                where.append("recipe = %s")
                params.append(recipe)

            order: list[str] = []
            updated = _pg_order_expr(
                "updated_at", types.get("updated_at"), temporal=True)
            if updated is not None:
                order.append(f"{updated} desc nulls last")
            ident = _pg_order_expr("id", types.get("id"), temporal=False)
            if ident is not None:
                order.append(f"{ident} asc nulls first")
            order_sql = (" order by " + ", ".join(order)) if order else ""

            params.append(limit)
            return self._select(
                f"select * from mo_task_runs where {' and '.join(where)}"
                f"{order_sql} limit %s",
                tuple(params),
                one=False,
            )

        return self._readonly(go)

    def _children(
        self,
        table: str,
        run_id: str,
        order_columns: tuple[tuple[str, str, str, bool], ...],
    ) -> list[dict]:
        def go():
            types = self._types(table)
            if types is None or "run_id" not in types:
                return []
            order: list[str] = []
            for name, direction, nulls, temporal in order_columns:
                expr = _pg_order_expr(name, types.get(name), temporal=temporal)
                if expr is not None:
                    order.append(f"{expr} {direction} nulls {nulls}")
            order_sql = (" order by " + ", ".join(order)) if order else ""
            return self._select(
                f"select * from mo_{table} where _home_id = %s "
                f"and cast(run_id as text) = %s{order_sql}",
                (self._home_id, str(run_id)),
                one=False,
            )

        return self._readonly(go)

    def node_attempts(self, run_id: str) -> list[dict]:
        return self._children(
            "node_attempts", run_id,
            (("started_at", "asc", "first", True),
             ("id", "asc", "first", False)),
        )

    def verifier_results(self, run_id: str) -> list[dict]:
        return self._children(
            "verifier_results", run_id,
            (("created_at", "asc", "first", True),
             ("result_id", "asc", "first", False)),
        )

    def llm_calls(self, run_id: str) -> list[dict]:
        return self._children(
            "llm_calls", run_id,
            (("id", "asc", "first", True),),
        )

    def execution_traces(self, run_id: str) -> list[dict]:
        return self._children(
            "execution_traces", run_id,
            (("created_at", "asc", "first", True),
             ("trace_id", "asc", "first", False)),
        )

    def run_cost(self, run_id: str) -> dict:
        return _cost_from_rows(self.llm_calls(run_id))


# ── parity comparison ───────────────────────────────────────────────────────


_CHILD_COLLECTIONS = (
    ("node_attempts", "node_attempts", "id"),
    ("verifier_results", "verifier_results", "result_id"),
    ("llm_calls", "llm_calls", "id"),
    ("execution_traces", "execution_traces", "trace_id"),
)

#: Cell-difference messages emitted per comparison before the rest are dropped.
MAX_CELL_DIFFS = 5


def _format_value(value) -> str:
    return repr(value)


def _by_pk(rows: list[dict], pk_column: str) -> dict:
    keyed: dict = {}
    for row in rows:
        if isinstance(row, dict) and pk_column in row:
            keyed[_normalise_value(row[pk_column])] = row
    return keyed


def _report_schema_difference(
    table: str, column: str, side: str, seen: set, divergences: list,
) -> None:
    """Record a one-sided column once per table per invocation.

    A column missing on one side is a property of the *table*, not of each
    row, so reporting it per row turns one schema drift into N lines and buries
    any cell difference. ``seen`` carries the ``(table, column, side)`` keys
    across every run compared in one invocation.
    """
    key = (table, column, side)
    if key in seen:
        return
    seen.add(key)
    divergences.append(
        f"{table}: schema difference - column {column} present "
        f"in {side} only"
    )


def _compare_pair(
    table: str, pk, left: dict | None, right: dict | None,
    divergences: list, budget: list[int], schema_seen: set,
) -> None:
    left = left or {}
    right = right or {}
    for column, value in left.items():
        if column in _INTERNAL_COLUMNS:
            continue
        if column not in right:
            _report_schema_difference(
                table, column, "sqlite", schema_seen, divergences)
        elif _normalise_value(value) != _normalise_value(right[column]):
            if budget[0] > 0:
                budget[0] -= 1
                divergences.append(
                    f"{table}.{pk}.{column}: "
                    f"sqlite={_format_value(value)} "
                    f"postgres={_format_value(right[column])}"
                )
    for column in right:
        if column in _INTERNAL_COLUMNS or column in left:
            continue
        _report_schema_difference(
            table, column, "postgres", schema_seen, divergences)


def _compare_collection(
    table: str, pk_column: str, run_id: str,
    left_rows: list[dict], right_rows: list[dict],
    divergences: list, budget: list[int], schema_seen: set,
) -> None:
    if len(left_rows) != len(right_rows):
        divergences.append(
            f"{table}: row count differs for run {run_id}: "
            f"sqlite={len(left_rows)} postgres={len(right_rows)}"
        )
    left = _by_pk(left_rows, pk_column)
    right = _by_pk(right_rows, pk_column)
    for key, row in left.items():
        if key not in right:
            divergences.append(f"{table}: row {key} missing from postgres (run {run_id})")
    for key in right:
        if key not in left:
            divergences.append(f"{table}: row {key} extra in postgres (run {run_id})")
    for key, row in left.items():
        if key in right:
            _compare_pair(
                table, key, row, right[key], divergences, budget, schema_seen)


def _compare_run(
    sqlite_store, postgres_store, run_id: str,
    divergences: list, budget: list[int], schema_seen: set,
) -> bool:
    """Compare one run; return ``True`` when Postgres lacks the run row itself.

    The caller excludes a missing run from the ordered id lists, so one absent
    row is reported once (``missing from the postgres mirror``) instead of
    again as an order difference at its position.
    """
    sqlite_run = sqlite_store.get_run(run_id)
    postgres_run = postgres_store.get_run(run_id)
    missing = postgres_run is None
    if missing:
        divergences.append(f"run {run_id}: missing from the postgres mirror")
    else:
        _compare_pair(
            "task_runs", run_id, sqlite_run, postgres_run,
            divergences, budget, schema_seen)

    for table, method, pk_column in _CHILD_COLLECTIONS:
        left_rows = getattr(sqlite_store, method)(run_id)
        right_rows = getattr(postgres_store, method)(run_id)
        _compare_collection(
            table, pk_column, run_id, left_rows, right_rows,
            divergences, budget, schema_seen)

    left_cost = sqlite_store.run_cost(run_id)
    right_cost = postgres_store.run_cost(run_id)
    if isinstance(left_cost, dict) and isinstance(right_cost, dict):
        for column, value in left_cost.items():
            if column in right_cost and _normalise_value(value) != _normalise_value(
                right_cost[column]
            ):
                if budget[0] > 0:
                    budget[0] -= 1
                    divergences.append(
                        f"run_cost.{run_id}.{column}: "
                        f"sqlite={_format_value(value)} "
                        f"postgres={_format_value(right_cost[column])}"
                    )
    elif left_cost != right_cost:
        divergences.append(
            f"run_cost.{run_id}: sqlite={_format_value(left_cost)} "
            f"postgres={_format_value(right_cost)}"
        )
    return missing


def _is_pending(
    run: dict, key, watermark, sent_tokens: dict,
) -> bool:
    """The mirror's own pending rule for one SQLite run.

    A run is pending when its normalized ``updated_at`` key is strictly newer
    than the ``task_runs`` watermark, **or** equal to it and the run has not
    been mirrored *with its current content*. The second clause is the
    mirror's rule verbatim: ``sent_at_watermark[token] == fingerprint``. A
    token that is absent, or that is recorded with a different fingerprint
    because the row changed inside the watermark second, is still pending; a
    token recorded with the row's current fingerprint was already sent.

    The fingerprint is :func:`mini_ork.stores.pg_mirror._fingerprint` over the
    run's column values in the table's declared order (the order ``select *``
    yields and the mirror selects), so the comparison and the mirror cannot
    drift apart.
    """
    if watermark is None or key is None:
        return False
    if key > watermark:
        return True
    if key < watermark:
        return False
    token = pg_mirror._key_token((run.get("id"),))
    recorded = sent_tokens.get(token)
    if recorded is None:
        return True
    return pg_mirror._fingerprint(list(run.values())) != recorded


def _run_order(rows: list, pending_ids: set) -> list[str]:
    """The run ids in adapter order, pending runs removed."""
    order: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        run_id = row.get("id")
        if run_id is None:
            continue
        text = str(run_id)
        if text not in pending_ids:
            order.append(text)
    return order


def compare_stores(
    sqlite_store,
    postgres_store,
    sqlite_runs: list[dict],
    *,
    home_id,
    target: str,
    keys: dict | None = None,
    watermark=None,
    sent: dict | None = None,
) -> dict:
    """Compare every port method for ``sqlite_runs`` on both adapters.

    ``keys`` maps a run id to its normalized ``updated_at`` key; ``sent`` is the
    ``task_runs`` ``sent_at_watermark`` token map of the mirror state. A run
    whose key is strictly newer than ``watermark`` — or equal to it with an
    unsent primary-key token — is *pending* (not yet mirrored) and is excluded
    from both the per-run comparison and the ordered id lists. ``list_runs`` is
    itself compared: the two ordered id lists must agree, and the first
    position that differs is a divergence. The returned ``empty_mirror`` flag is
    internal to the CLI's exit-code choice and is popped before printing.
    """
    keys = keys or {}
    sent_tokens = sent or {}
    divergences: list[str] = []
    pending: list[dict] = []
    budget = [MAX_CELL_DIFFS]
    schema_seen: set = set()
    missing_ids: set[str] = set()

    for run in sqlite_runs:
        run_id = run.get("id")
        if run_id is None:
            continue
        key = keys.get(str(run_id))
        if _is_pending(run, key, watermark, sent_tokens):
            pending.append({"run_id": run_id, "updated_at_key": key})
            continue
        if _compare_run(
            sqlite_store, postgres_store, run_id, divergences, budget, schema_seen
        ):
            missing_ids.add(str(run_id))

    pending_ids = {str(item["run_id"]) for item in pending}
    # A run absent from the mirror is already reported as missing, and it is
    # absent from the Postgres order by definition; dropping it from both lists
    # keeps that one fault from also surfacing as an order difference.
    absent_ids = pending_ids | missing_ids
    postgres_runs = postgres_store.list_runs(limit=len(sqlite_runs))
    sqlite_order = _run_order(sqlite_runs, absent_ids)
    postgres_order = _run_order(postgres_runs, absent_ids)
    for index, (left_id, right_id) in enumerate(
        zip(sqlite_order, postgres_order)
    ):
        if left_id != right_id:
            divergences.append(
                f"list_runs: order differs at position {index}: "
                f"sqlite={left_id} postgres={right_id}"
            )
            break

    empty_mirror = not postgres_runs and bool(sqlite_runs)

    return {
        "home_id": home_id,
        "target": target,
        "runs_checked": len(sqlite_runs),
        "pending": pending,
        "divergences": divergences,
        "empty_mirror": empty_mirror,
    }
