"""Regression tests for the pg-run-history-3 follow-ups.

Three faults are covered together:

1. ``db-mirror`` and ``db-parity`` resolved two different SQLite files when
   ``MO_STORE_DB`` was set. Both now go through the one shared
   :func:`mini_ork.stores.policy_store.sqlite_db_path`.
2. ``run_history._is_pending`` treated a token *present* in
   ``sent_at_watermark`` as "already mirrored". It now uses the mirror's own
   rule, ``sent_at_watermark[token] == fingerprint``, with the fingerprint
   computed by :func:`mini_ork.stores.pg_mirror._fingerprint`.
3. The Postgres timestamp guard accepted zone offsets SQLite answers NULL
   for. It is bounded to exactly the offsets ``strftime('%s')`` reads.

Everything is hermetic: temp SQLite files, fake Postgres adapters, and no
connection ever dialled. Live checks stay in ``test_run_history_followups_py``.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3

from mini_ork.cli import db_mirror_cmd, db_parity_cmd
from mini_ork.stores import pg_mirror, policy_store, run_history

#: A run timestamp SQLite reads as one epoch second.
_TIMESTAMP = "2026-01-02T03:04:05Z"

#: A fingerprint that is certainly not a row's current one.
_STALE_FINGERPRINT = "0" * 64

#: The offsets SQLite and the guard must agree on.
_OFFSETS = ("Z", "+05", "+05:30", "+14:00", "+15:00", "-12:00", "+09",
            "-05", "+15:30")


def _make_task_runs_db(path, rows: int) -> None:
    """A minimal ``task_runs`` file whose row count identifies it."""
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "create table task_runs (id text primary key, updated_at text)")
        conn.executemany(
            "insert into task_runs values (?, ?)",
            [(f"spec-run-{index}", _TIMESTAMP) for index in range(rows)],
        )
        conn.commit()
    finally:
        conn.close()


# ── Done When 1: one shared, home-parameterized resolver ────────────────────


def _planned_rows(plan: dict, table: str):
    for item in plan.get("tables", []):
        if item.get("table") == table:
            return item.get("rows")
    return None


def _parity_db_path(monkeypatch, capsys, home):
    """Run ``db-parity`` and return the SQLite file handed to its adapter."""
    recorded: dict = {}

    class _RecordingStore:
        def __init__(self, db_path, *args, **kwargs):
            recorded["db_path"] = db_path

        def list_runs(self, limit=50, **kwargs):
            return []

        def close(self):
            pass

    monkeypatch.setattr(db_parity_cmd, "SqliteRunHistory", _RecordingStore)
    monkeypatch.setattr(
        pg_mirror, "_resolve_dsn",
        lambda _dsn_env, _home: ("postgresql://fakehost/fakedb", "simple"),
    )

    def _closed(_dsn):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(db_parity_cmd, "_connect", _closed)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    capsys.readouterr()
    rc = db_parity_cmd.main(["--dsn-env", "MINI_ORK_PG_DSN"])
    capsys.readouterr()
    assert rc == db_parity_cmd.EXIT_USAGE
    assert "db_path" in recorded, "db-parity never built its SQLite adapter"
    return recorded["db_path"]


def test_both_commands_resolve_the_mo_store_db_override(tmp_path, monkeypatch,
                                                        capsys):
    home = tmp_path / "home"
    home.mkdir()
    file_a = tmp_path / "a.db"
    _make_task_runs_db(home / "state.db", rows=0)
    _make_task_runs_db(file_a, rows=2)

    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MO_STORE_DB", str(file_a))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)

    capsys.readouterr()
    rc = db_mirror_cmd.main(["--dry-run", "--json"])
    plan = json.loads(capsys.readouterr().out)
    assert rc == db_mirror_cmd.EXIT_OK
    assert _planned_rows(plan, "task_runs") == 2, plan

    resolved = _parity_db_path(monkeypatch, capsys, home)
    assert os.path.realpath(resolved) == os.path.realpath(file_a)


def test_both_commands_import_the_one_shared_resolver():
    # Both CLI modules bind the *same* function object from policy_store, not
    # a copy each, so an override cannot mean two different files.
    assert db_mirror_cmd.sqlite_db_path is policy_store.sqlite_db_path
    assert db_parity_cmd.sqlite_db_path is policy_store.sqlite_db_path
    assert not hasattr(db_parity_cmd, "_sqlite_db_path")


def test_shared_resolver_chain_is_home_parameterized(monkeypatch, tmp_path):
    monkeypatch.delenv("MO_STORE_DB", raising=False)
    monkeypatch.delenv("MINI_ORK_DB", raising=False)

    assert policy_store.sqlite_db_path(tmp_path) == str(
        tmp_path / "state.db")

    monkeypatch.setenv("MINI_ORK_DB", str(tmp_path / "b.db"))
    assert policy_store.sqlite_db_path(tmp_path) == str(tmp_path / "b.db")

    monkeypatch.setenv("MO_STORE_DB", str(tmp_path / "a.db"))
    assert policy_store.sqlite_db_path(tmp_path) == str(tmp_path / "a.db")


# ── Done When 2: the mirror's fingerprint rule ──────────────────────────────


class _RecordingPostgresStore:
    """The Postgres side of a comparison, recording ``get_run`` calls."""

    def __init__(self, run: dict) -> None:
        self._run = run
        self.get_run_calls: list[str] = []

    def list_runs(self, limit=50, **kwargs):
        return [dict(self._run)]

    def get_run(self, run_id):
        self.get_run_calls.append(str(run_id))
        return dict(self._run)

    def node_attempts(self, run_id):
        return []

    def verifier_results(self, run_id):
        return []

    def llm_calls(self, run_id):
        return []

    def execution_traces(self, run_id):
        return []

    def run_cost(self, run_id):
        return {}

    def close(self):
        pass


def _pending_fixture(tmp_path) -> dict:
    db_path = tmp_path / "state.db"
    _make_task_runs_db(db_path, rows=1)
    store = run_history.SqliteRunHistory(db_path)
    runs = store.list_runs(limit=10)
    assert runs, "the fixture row was not read back from SQLite"
    run = runs[0]
    conn = sqlite3.connect(db_path)
    try:
        key = pg_mirror._normalize_watermark(conn, run.get("updated_at"))
    finally:
        conn.close()
    return {
        "store": store,
        "runs": runs,
        "run": run,
        "key": key,
        "token": pg_mirror._key_token((run.get("id"),)),
    }


def _compare_pending(fixture: dict, postgres, sent: dict) -> dict:
    run = fixture["run"]
    return run_history.compare_stores(
        fixture["store"], postgres, fixture["runs"],
        home_id="spec-probe-home", target="probe/db",
        keys={str(run["id"]): fixture["key"]},
        watermark=fixture["key"],
        sent=sent,
    )


def test_stale_recorded_fingerprint_keeps_the_run_pending(tmp_path):
    fixture = _pending_fixture(tmp_path)
    postgres = _RecordingPostgresStore(fixture["run"])

    report = _compare_pending(
        fixture, postgres, {fixture["token"]: _STALE_FINGERPRINT})

    assert [item["run_id"] for item in report["pending"]] == [
        str(fixture["run"]["id"])], report
    assert postgres.get_run_calls == [], "a pending run must not be compared"


def test_matching_recorded_fingerprint_lets_the_run_be_compared(tmp_path):
    fixture = _pending_fixture(tmp_path)
    current = pg_mirror._fingerprint(list(fixture["run"].values()))
    postgres = _RecordingPostgresStore(fixture["run"])

    report = _compare_pending(
        fixture, postgres, {fixture["token"]: current})

    assert report["pending"] == [], report
    assert postgres.get_run_calls == [str(fixture["run"]["id"])], report


def test_the_pending_rule_uses_the_mirror_fingerprint(tmp_path, monkeypatch):
    fixture = _pending_fixture(tmp_path)
    seen: list[list] = []
    real = pg_mirror._fingerprint

    def _recording(values):
        seen.append(list(values))
        return real(values)

    monkeypatch.setattr(pg_mirror, "_fingerprint", _recording)
    monkeypatch.setattr(run_history, "_fingerprint", _recording, raising=False)

    _compare_pending(
        fixture, _RecordingPostgresStore(fixture["run"]),
        {fixture["token"]: _STALE_FINGERPRINT})

    assert seen, "the pending decision did not go through _fingerprint"
    assert fixture["run"].get("updated_at") in seen[0], (
        "the fingerprint must cover the row's content, not only its token")


# ── Done When 3: the offset guard matches SQLite's strftime ─────────────────


def _guard_pattern() -> str:
    expr = run_history._pg_text_timestamp_expr("updated_at")
    match = re.search(r"~ '([^']*)'", expr)
    assert match, "the Postgres timestamp expression carries no regex guard"
    return match.group(1)


def test_offset_guard_is_a_biconditional_with_sqlite():
    pattern = _guard_pattern()
    assert isinstance(run_history._TS_RE, str)
    assert run_history._TS_RE == pattern, (
        "the Postgres expression must guard with the module's _TS_RE")

    conn = sqlite3.connect(":memory:")
    try:
        for offset in _OFFSETS:
            value = "2026-01-02T03:04:05" + offset
            row = conn.execute(
                "select strftime('%s', ?)", (value,)).fetchone()
            sqlite_reads = row is not None and row[0] is not None
            guard_accepts = re.fullmatch(pattern, value) is not None
            assert guard_accepts is sqlite_reads, (
                f"{offset}: SQLite reads={sqlite_reads}, guard accepts="
                f"{guard_accepts}")
    finally:
        conn.close()
