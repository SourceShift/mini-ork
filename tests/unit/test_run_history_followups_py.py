"""Follow-up tests for the Postgres RunHistory port and ``mini-ork db-parity``.

These cover the eight merge-review faults fixed after the phase-1 merge
(kickoff 2026-11-30): the SQLite file ``db-parity`` reads, the ``list_runs``
order comparison, the same-second pending rule, whole-second Postgres
ordering, the impossible-date guard, schema differences reported once per
table, ``home`` honoured by ``run_history_store``, and the adapter close
lifecycle.

Everything here is hermetic: temp SQLite files and fake connections. The live
Postgres checks are ``skipif``-gated on ``MINI_ORK_TEST_PG_DSN``.
"""
from __future__ import annotations

import contextlib
import os
import re
import sqlite3

import pytest

from mini_ork.cli import db_parity_cmd
from mini_ork.stores import pg_mirror, policy_store
from mini_ork.stores.run_history import (
    PostgresRunHistory,
    SqliteRunHistory,
    compare_stores,
)

#: A DSN that is never dialled: ``pg_mirror._connect``/``_resolve_dsn`` are faked.
FAKE_DSN = "postgresql://fakehost/fakedb"


# ── fakes ───────────────────────────────────────────────────────────────────


class _FakeCursor:
    """A cursor that answers nothing; used only to read SQL off the wire."""

    def __init__(self, conn):
        self._conn = conn
        self.description = None

    def execute(self, sql, params=None):
        # psycopg parses ``%`` as a placeholder marker in any parameterised
        # query, so a bare ``%`` raises "incomplete placeholder" on a real
        # server. Fail here too: the hermetic suite must not bless SQL that
        # cannot run against Postgres.
        if params is not None and "%" in re.sub(r"%s", "", sql):
            raise AssertionError(
                "bare % in a parameterised query; psycopg would reject it: "
                f"{sql}"
            )
        self._conn.statements.append(sql)

    def fetchall(self):
        return []

    def fetchone(self):
        return None

    def close(self):
        return None


class _RecordingConnection:
    """A Postgres connection that records statements and tracks ``close()``."""

    def __init__(self):
        self.statements: list[str] = []
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    @contextlib.contextmanager
    def transaction(self):
        yield self

    def close(self):
        self.closed = True


class _FakeStore:
    """A minimal ``RunHistory`` built from a list of ``task_runs`` rows."""

    def __init__(self, runs):
        self._runs = [dict(row) for row in runs]

    def _find(self, run_id):
        for row in self._runs:
            if str(row.get("id")) == str(run_id):
                return row
        return None

    def get_run(self, run_id):
        row = self._find(run_id)
        return dict(row) if row is not None else None

    def list_runs(self, limit=50, *, status=None, recipe=None):
        return [dict(row) for row in self._runs[: max(0, int(limit))]]

    def node_attempts(self, run_id):
        return []

    def verifier_results(self, run_id):
        return []

    def llm_calls(self, run_id):
        return []

    def execution_traces(self, run_id):
        return []

    def run_cost(self, run_id):
        return {
            "llm_calls": 0,
            "cost_usd": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
        }


def _run(run_id, updated_at, status="ok", recipe="code-fix", duration_ms=10, **extra):
    row = {
        "id": run_id,
        "updated_at": updated_at,
        "status": status,
        "recipe": recipe,
        "duration_ms": duration_ms,
    }
    row.update(extra)
    return row


# ── Done When 1: which SQLite file db-parity reads ──────────────────────────


def _run_db_parity(
    monkeypatch,
    tmp_path,
    argv_home=None,
    *,
    adapter_close_raises=False,
    conn_close_raises=False,
):
    """Drive ``main`` far enough to capture the SQLite path it resolved."""
    captured = {}

    class _Store:
        def __init__(self, path):
            captured["db_path"] = path

        def list_runs(self, limit=50, *, status=None, recipe=None):
            return []

        def close(self):
            pass

    class _Adapter:
        def __init__(self, _conn, _home_id):
            pass

        def close(self):
            if adapter_close_raises:
                raise RuntimeError("adapter close failed")

    class _Conn(_RecordingConnection):
        def close(self):
            if conn_close_raises and not self.closed:
                self.closed = True
                raise RuntimeError("connection close failed")
            super().close()

    conn = _Conn()
    home = (argv_home or (tmp_path / "home"))
    home.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(db_parity_cmd, "SqliteRunHistory", _Store)
    monkeypatch.setattr(db_parity_cmd, "PostgresRunHistory", _Adapter)
    monkeypatch.setattr(db_parity_cmd, "_connect", lambda _dsn: conn)
    monkeypatch.setattr(
        pg_mirror, "_resolve_dsn",
        lambda _dsn_env, _home: (FAKE_DSN, "simple"),
    )
    monkeypatch.setattr(
        db_parity_cmd, "compare_stores",
        lambda *_args, **_kwargs: {
            "home_id": None,
            "target": "fakehost/fakedb",
            "runs_checked": 0,
            "pending": [],
            "divergences": [],
            "empty_mirror": False,
        },
    )

    rc = db_parity_cmd.main(["--home", str(home), "--json"])
    assert rc == 0
    return captured["db_path"], home, conn


def test_db_parity_env_database_overrides_the_home(monkeypatch, tmp_path):
    other = tmp_path / "other.db"
    monkeypatch.setenv("MINI_ORK_DB", str(other))
    monkeypatch.delenv("MO_STORE_DB", raising=False)

    db_path, _home, _conn = _run_db_parity(monkeypatch, tmp_path)

    assert db_path == str(other)


def test_db_parity_mo_store_db_wins_over_mini_ork_db(monkeypatch, tmp_path):
    store_db = tmp_path / "store.db"
    mini_db = tmp_path / "mini.db"
    monkeypatch.setenv("MO_STORE_DB", str(store_db))
    monkeypatch.setenv("MINI_ORK_DB", str(mini_db))

    db_path, _home, _conn = _run_db_parity(monkeypatch, tmp_path)

    assert db_path == str(store_db)


def test_db_parity_defaults_to_the_home_state_db(monkeypatch, tmp_path):
    monkeypatch.delenv("MO_STORE_DB", raising=False)
    monkeypatch.delenv("MINI_ORK_DB", raising=False)

    db_path, home, _conn = _run_db_parity(monkeypatch, tmp_path)

    assert db_path == str(home / "state.db")


def test_db_parity_closes_the_connection(monkeypatch, tmp_path):
    monkeypatch.delenv("MO_STORE_DB", raising=False)
    monkeypatch.delenv("MINI_ORK_DB", raising=False)

    _db_path, _home, conn = _run_db_parity(monkeypatch, tmp_path)

    assert conn.closed is True


def test_db_parity_a_raising_adapter_close_does_not_mask_the_report(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("MO_STORE_DB", raising=False)
    monkeypatch.delenv("MINI_ORK_DB", raising=False)

    # ``_run_db_parity`` asserts rc == 0: an unguarded close() escaping the
    # ``finally`` would raise instead and skip the connection cleanup below.
    _db_path, _home, conn = _run_db_parity(
        monkeypatch, tmp_path, adapter_close_raises=True)

    assert conn.closed is True


def test_db_parity_a_raising_connection_close_does_not_mask_the_report(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("MO_STORE_DB", raising=False)
    monkeypatch.delenv("MINI_ORK_DB", raising=False)

    _db_path, _home, conn = _run_db_parity(
        monkeypatch, tmp_path, conn_close_raises=True)

    assert conn.closed is True


# ── Done When 2: the list_runs order is compared ────────────────────────────


def _compare(rows, postgres_rows, **kwargs):
    sqlite_store = _FakeStore(rows)
    postgres_store = _FakeStore(postgres_rows)
    return compare_stores(
        sqlite_store, postgres_store, [dict(row) for row in rows],
        home_id="home-1", target="fakehost/fakedb", **kwargs,
    )


def test_identical_list_runs_order_is_not_a_divergence():
    rows = [
        _run("run-new", "2026-02-01T00:00:00Z"),
        _run("run-old", "2026-01-01T00:00:00Z"),
    ]
    report = _compare(rows, list(rows))

    assert report["divergences"] == [], report


def test_a_different_list_runs_order_is_a_divergence():
    rows = [
        _run("run-new", "2026-02-01T00:00:00Z"),
        _run("run-old", "2026-01-01T00:00:00Z"),
    ]
    report = _compare(rows, list(reversed(rows)))

    order_lines = [
        line for line in report["divergences"] if "list_runs" in line
    ]
    assert len(order_lines) == 1, report
    match = re.search(
        r"list_runs: order differs at position (\d+): "
        r"sqlite=(\S+) postgres=(\S+)",
        order_lines[0],
    )
    assert match is not None, order_lines[0]
    assert match.group(2) == "run-new", order_lines[0]
    assert match.group(3) == "run-old", order_lines[0]


def test_a_run_missing_from_the_mirror_is_reported_once():
    rows = [
        _run("run-new", "2026-02-01T00:00:00Z"),
        _run("run-old", "2026-01-01T00:00:00Z"),
    ]
    # run-old is not mirrored: report it as missing, not also as reordered.
    report = _compare(rows, [dict(rows[0])])

    missing = [
        line for line in report["divergences"]
        if "missing from the postgres mirror" in line
    ]
    assert missing == ["run run-old: missing from the postgres mirror"], report
    assert not any(
        line.startswith("list_runs: order differs")
        for line in report["divergences"]
    ), report


# ── Done When 3: same-second pending rule ───────────────────────────────────


def test_same_second_row_is_pending_only_when_its_token_is_unsent():
    updated_at = "2026-01-01T00:00:00Z"
    row_a = _run("run-a", updated_at)
    row_b = _run("run-b", updated_at)
    watermark = 1767225600
    keys = {"run-a": watermark, "run-b": watermark}
    # run-b's token was recorded with its current fingerprint, so the mirror
    # already sent this content; run-a's token is absent (unsent).
    sent = {
        pg_mirror._key_token(("run-b",)): pg_mirror._fingerprint(
            list(row_b.values())),
    }

    # run-a mirrors exactly; run-b differs in one cell, so a divergence naming
    # it proves it was compared rather than skipped as pending.
    report = _compare(
        [row_a, row_b],
        [dict(row_a), dict(row_b, status="failed")],
        keys=keys,
        watermark=watermark,
        sent=sent,
    )

    pending_ids = [item["run_id"] for item in report["pending"]]
    assert pending_ids == ["run-a"], report
    assert any("run-b" in line for line in report["divergences"]), report
    assert not any(
        line.startswith("list_runs: order differs")
        for line in report["divergences"]
    ), report


# ── Done When 4: whole seconds and the impossible-date guard ────────────────


def _order_sql(monkeypatch):
    monkeypatch.setattr(
        pg_mirror, "_pg_column_types",
        lambda _conn, _table: {"id": "text", "updated_at": "text"},
    )
    conn = _RecordingConnection()
    PostgresRunHistory(conn, "home-1").list_runs(limit=5)
    ordered = [sql for sql in conn.statements if "order by" in sql.lower()]
    assert ordered, conn.statements
    return ordered[0]


def test_postgres_ordering_truncates_to_whole_seconds(monkeypatch):
    sql = _order_sql(monkeypatch)
    low = sql.lower()

    assert "floor(" in low, sql
    assert "epoch" in low or "date_trunc" in low, sql
    order_by = low.split("order by", 1)[1]
    assert re.search(r"\bid\b", order_by), sql


def test_postgres_ordering_guards_a_day_past_the_months_end(monkeypatch):
    sql = _order_sql(monkeypatch)
    low = sql.lower()

    # The cast is date-guarded: the day is compared against the month (leap
    # years included) before the timestamp is built, and a rejected value is
    # NULL so it sorts last.
    assert "nulls last" in low, sql
    assert "::timestamptz" in low, sql
    assert "substr" in low, sql
    assert "mod(" in low, sql


def test_postgres_ordering_sql_has_no_bare_percent(monkeypatch):
    # The query runs through psycopg with ``%s`` params; ``%`` is its
    # placeholder marker, so a bare ``%`` (e.g. the SQL modulo operator) makes
    # every live list_runs raise. CI has no DSN, so assert it hermetically.
    sql = _order_sql(monkeypatch)
    assert "%" not in re.sub(r"%s", "", sql), sql


def test_postgres_ordering_tiebreaks_text_ids_in_binary_collation(monkeypatch):
    # SQLite orders ``cast(id as text)`` by bytes; Postgres must force the
    # same ("C") collation or a whole-second tie diverges by database locale.
    sql = _order_sql(monkeypatch)
    order_by = sql.lower().split("order by", 1)[1]
    assert re.search(r'\bid\b\s+collate\s+"c"', order_by), sql


def test_the_timestamp_pattern_rejects_an_out_of_range_zone_offset():
    from mini_ork.stores.run_history import _TS_RE

    assert re.fullmatch(_TS_RE, "2026-01-01T00:00:00Z"), _TS_RE
    # SQLite reads a ±14:59 offset, so the guard must accept it; it answers
    # NULL for a 15-hour displacement and for a colon-less hour, so those are
    # rejected to keep both backends agreeing on which timestamps are readable.
    assert re.fullmatch(_TS_RE, "2026-01-01T00:00:00+14:59"), _TS_RE
    for rejected in (
        "2026-01-01T00:00:00+15:00",
        "2026-01-01T00:00:00+15:59",
        "2026-01-01T00:00:00+05",
        "2026-01-01T00:00:00+16",
        "2026-01-01T00:00:00-16:00",
        "2026-01-01T00:00:00+05:60",
    ):
        assert re.fullmatch(_TS_RE, rejected) is None, rejected


def test_sqlite_whole_second_ties_fall_to_the_id_tiebreak(tmp_path):
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "create table task_runs (id text primary key, updated_at text, "
            "status text, recipe text, duration_ms integer)"
        )
        conn.executemany(
            "insert into task_runs (id, updated_at, status, recipe, duration_ms)"
            " values (?, ?, ?, ?, ?)",
            [
                ("b", "2026-01-01T00:00:59.100Z", "ok", "code-fix", 10),
                ("a", "2026-01-01T00:00:59.900Z", "ok", "code-fix", 10),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    rows = SqliteRunHistory(str(db_path)).list_runs()
    assert [row["id"] for row in rows] == ["a", "b"], rows


# ── Done When 5: schema once per table, cell cap unchanged ──────────────────


def test_a_one_sided_column_is_reported_once_per_table():
    rows = [
        _run(f"run-{index:02d}", f"2026-01-{10 - index:02d}T00:00:00Z")
        for index in range(10)
    ]
    report = _compare(
        rows, [dict(row, extra_column="only-on-postgres") for row in rows]
    )

    assert len(report["divergences"]) == 1, report
    assert "extra_column" in report["divergences"][0], report


def test_cell_differences_are_still_capped_at_five():
    rows = [
        _run(f"run-{index:02d}", f"2026-01-{10 - index:02d}T00:00:00Z")
        for index in range(10)
    ]
    report = _compare(rows, [dict(row, status="failed") for row in rows])

    cell_diffs = [
        line for line in report["divergences"]
        if "sqlite=" in line and "postgres=" in line
    ]
    assert len(cell_diffs) == 5, report


# ── Done When 6: run_history_store(home=...) ────────────────────────────────


def _sqlite_backend(monkeypatch):
    monkeypatch.delenv("MO_STORE_BACKEND", raising=False)
    for name in ("MO_STORE_DB", "MINI_ORK_DB", "MINI_ORK_HOME"):
        monkeypatch.delenv(name, raising=False)


def test_run_history_store_honours_an_explicit_home(monkeypatch, tmp_path):
    _sqlite_backend(monkeypatch)

    store = policy_store.run_history_store(home=str(tmp_path))
    assert os.path.realpath(store.db_path) == os.path.realpath(
        tmp_path / "state.db")

    other_db = tmp_path / "other.db"
    monkeypatch.setenv("MINI_ORK_DB", str(other_db))
    store = policy_store.run_history_store(home=str(tmp_path))
    assert os.path.realpath(store.db_path) == os.path.realpath(other_db)

    monkeypatch.setenv("MO_STORE_DB", str(other_db))
    store = policy_store.run_history_store(home=str(tmp_path))
    assert os.path.realpath(store.db_path) == os.path.realpath(other_db)

    monkeypatch.delenv("MO_STORE_DB", raising=False)
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    store = policy_store.run_history_store()
    assert os.path.realpath(store.db_path) == os.path.realpath(
        policy_store.db_path())


# ── Done When 7: close lifecycle on both adapters ───────────────────────────


def test_postgres_run_history_closes_its_connection(monkeypatch):
    monkeypatch.setattr(pg_mirror, "_pg_column_types", lambda _conn, _table: None)

    conn = _RecordingConnection()
    PostgresRunHistory(conn, "home-1").close()
    assert conn.closed is True

    other = _RecordingConnection()
    with PostgresRunHistory(other, "home-1") as store:
        assert store is not None
    assert other.closed is True


def test_sqlite_run_history_has_a_no_op_close(tmp_path):
    db_path = tmp_path / "state.db"
    sqlite3.connect(db_path).close()

    store = SqliteRunHistory(str(db_path))
    store.close()

    with SqliteRunHistory(str(db_path)) as opened:
        assert opened is not None


# ── Done When 4 (live, skipped without MINI_ORK_TEST_PG_DSN) ────────────────

_LIVE_DSN_ENV = "MINI_ORK_TEST_PG_DSN"
_LIVE = pytest.mark.skipif(
    not os.environ.get(_LIVE_DSN_ENV),
    reason=f"{_LIVE_DSN_ENV} is not set; live Postgres checks are skipped",
)


def _seed_task_runs(db_path, rows):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "create table task_runs (id text primary key, updated_at text, "
            "status text, recipe text, duration_ms integer)"
        )
        conn.executemany(
            "insert into task_runs (id, updated_at, status, recipe, duration_ms)"
            " values (?, ?, ?, ?, ?)",
            [
                (row["id"], row["updated_at"], row["status"],
                 row["recipe"], row["duration_ms"])
                for row in rows
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _mirror_task_runs(tmp_path, monkeypatch, rows, home_id):
    home = tmp_path / "live-home"
    home.mkdir()
    db_path = home / "state.db"
    _seed_task_runs(db_path, rows)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    for name in ("MO_STORE_DB", "MINI_ORK_DB"):
        monkeypatch.delenv(name, raising=False)
    report = pg_mirror.mirror(
        db_path, ["task_runs"], home_id, _LIVE_DSN_ENV, home)
    assert [table["status"] for table in report["tables"]] == ["ok"], report
    return db_path


@_LIVE
def test_live_postgres_orders_same_second_text_timestamps_like_sqlite(
    tmp_path, monkeypatch
):
    db_path = _mirror_task_runs(
        tmp_path,
        monkeypatch,
        [
            _run("b", "2026-01-01T00:00:59.100Z"),
            _run("a", "2026-01-01T00:00:59.900Z"),
        ],
        "live-followups-order",
    )
    conn = pg_mirror._connect(os.environ[_LIVE_DSN_ENV])
    try:
        postgres_ids = [
            row["id"]
            for row in PostgresRunHistory(conn, "live-followups-order").list_runs()
        ]
    finally:
        conn.close()
    sqlite_ids = [row["id"] for row in SqliteRunHistory(str(db_path)).list_runs()]

    assert postgres_ids == sqlite_ids == ["a", "b"], (postgres_ids, sqlite_ids)


@_LIVE
def test_live_postgres_does_not_raise_on_an_impossible_date(
    tmp_path, monkeypatch
):
    # SQLite normalises the day (Feb 30 -> Mar 1); Postgres carries the raw
    # text, so the guard must reject it and sort it last without raising.
    _mirror_task_runs(
        tmp_path,
        monkeypatch,
        [
            _run("bad", "2024-02-30T00:00:00Z"),
            _run("good", "2024-03-01T00:00:00Z"),
        ],
        "live-followups-impossible-date",
    )
    conn = pg_mirror._connect(os.environ[_LIVE_DSN_ENV])
    try:
        ids = [
            row["id"]
            for row in PostgresRunHistory(
                conn, "live-followups-impossible-date").list_runs()
        ]
    finally:
        conn.close()

    assert ids[-1] == "bad", ids
