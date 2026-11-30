"""Unit tests for the run-history read port, both adapters and ``db-parity``.

Covers every Done-When item of ``docs/plans/2026-11-29-postgres-run-store.md``
Phase 1: the SQLite adapter's rows and ordering against the live column sets,
``normalise_row``, the parity comparison against a fake second adapter, the
policy-store backend selection, and skipif-gated live-Postgres parity.
"""
import calendar
import json
import os
import sqlite3

import pytest

import mini_ork.cli.db_parity_cmd as db_parity_cmd
import mini_ork.stores.pg_mirror as pg_mirror
import mini_ork.stores.policy_store as policy_store
import mini_ork.stores.run_history as run_history

E = calendar.timegm((2023, 11, 14, 23, 59, 59))
TEXT_TS = "2023-11-14T23:59:59Z"  # strftime('%s', ...) == E

TASK_RUNS_DDL = """CREATE TABLE task_runs (
  id TEXT PRIMARY KEY, task_class TEXT NOT NULL, recipe TEXT,
  workflow_version TEXT NOT NULL DEFAULT 'latest', kickoff_path TEXT NOT NULL,
  plan_path TEXT, plan_hash TEXT, artifact_path TEXT, artifact_hash TEXT,
  status TEXT NOT NULL DEFAULT 'classified', verdict TEXT,
  cost_usd REAL NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
  trace_id TEXT, created_at INTEGER NOT NULL, updated_at,
  ended_at INTEGER, parent_epic_id TEXT, notes TEXT,
  dispatch_config_json TEXT, agents_yaml_sha TEXT, fuse_blown_lane TEXT,
  fuse_consecutive_failures INTEGER NOT NULL DEFAULT 0)"""

NODE_ATTEMPTS_DDL = """CREATE TABLE node_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
    node_id TEXT NOT NULL, attempt_no INTEGER NOT NULL, node_type TEXT,
    started_at INTEGER NOT NULL, ended_at INTEGER NOT NULL,
    result TEXT NOT NULL CHECK (result IN ('success','failure','skipped','error')),
    failure_class TEXT, checkpoint_used INTEGER NOT NULL DEFAULT 0,
    checkpoint_produced INTEGER NOT NULL DEFAULT 0, cost_usd REAL,
    provider_session_id TEXT, initiator TEXT)"""

VERIFIER_RESULTS_DDL = """CREATE TABLE verifier_results (
    result_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, verifier_name TEXT NOT NULL,
    rubric_id TEXT,
    verdict TEXT NOT NULL CHECK(verdict IN ('pass','fail','indeterminate','vacuous')),
    confidence REAL, scored_axes_json TEXT,
    is_false_positive INTEGER NOT NULL DEFAULT 0,
    is_false_negative INTEGER NOT NULL DEFAULT 0,
    annotated_by TEXT, annotated_at INTEGER, repair_run_id TEXT, notes TEXT,
    created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')))"""

LLM_CALLS_DDL = """CREATE TABLE llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL,
  model_id TEXT NOT NULL, tier TEXT NOT NULL, feature_name TEXT NOT NULL,
  actor TEXT, epic_id TEXT, dispatch_id INTEGER, run_id INTEGER, iter INTEGER,
  input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
  total_tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0,
  duration_ms INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL CHECK (status IN ('success','failed')),
  finish_reason TEXT, error_message TEXT, traceparent TEXT,
  metadata_json TEXT NOT NULL DEFAULT '{}',
  ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  session_id TEXT, error_category TEXT, retryable INTEGER,
  cached_input_tokens INTEGER DEFAULT 0,
  cache_creation_input_tokens INTEGER DEFAULT 0,
  cost_input_uncached_usd REAL DEFAULT 0, cost_input_cached_usd REAL DEFAULT 0,
  cost_cache_write_usd REAL DEFAULT 0, thinking_tokens INTEGER)"""

EXECUTION_TRACES_DDL = """CREATE TABLE execution_traces (
  trace_id TEXT PRIMARY KEY, run_id INTEGER, workflow_version_id TEXT,
  agent_version_id TEXT NOT NULL DEFAULT '', task_class TEXT NOT NULL,
  prompt_version_hash TEXT NOT NULL DEFAULT '',
  context_bundle_hash TEXT NOT NULL DEFAULT '',
  tool_calls TEXT NOT NULL DEFAULT '[]', files_read TEXT NOT NULL DEFAULT '[]',
  files_written TEXT NOT NULL DEFAULT '[]',
  verifier_output TEXT NOT NULL DEFAULT '{}', reviewer_verdict TEXT,
  cost_usd REAL NOT NULL DEFAULT 0.0, duration_ms INTEGER NOT NULL DEFAULT 0,
  final_artifact_ref TEXT,
  status TEXT NOT NULL CHECK (status IN ('success','failure','pending')),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""

ALL_DDL = {
    "task_runs": TASK_RUNS_DDL,
    "node_attempts": NODE_ATTEMPTS_DDL,
    "verifier_results": VERIFIER_RESULTS_DDL,
    "llm_calls": LLM_CALLS_DDL,
    "execution_traces": EXECUTION_TRACES_DDL,
}


def _build_db(path, tables=tuple(ALL_DDL)):
    db = sqlite3.connect(str(path))
    for table in tables:
        db.execute(ALL_DDL[table])
    return db


def _insert_run(db, rid, updated, created=None, recipe="code-fix",
                status="published", cost=1.0):
    if created is None:
        created = updated if isinstance(updated, int) else E
    db.execute(
        "INSERT INTO task_runs (id, task_class, recipe, kickoff_path, status,"
        " cost_usd, duration_ms, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (rid, "code_fix", recipe, "kickoff.md", status, cost, 1000,
         created, updated))


def _seed_ordering_runs(db):
    # normalized keys: r1=E-100 < rt=E < t1=t2=E+50 < r2=E+100, rnull=NULL
    _insert_run(db, "r1", E - 100)
    _insert_run(db, "r2", E + 100, status="failed")
    _insert_run(db, "rt", TEXT_TS)
    _insert_run(db, "t1", E + 50, recipe="research")
    _insert_run(db, "t2", E + 50, recipe="research")
    _insert_run(db, "rnull", None, recipe=None)


def _seed_children(db):
    db.executemany(
        "INSERT INTO node_attempts (run_id, node_id, attempt_no, started_at,"
        " ended_at, result) VALUES (?,?,?,?,?,?)",
        [("r1", "na", 1, 100, 150, "success"),
         ("r1", "nb", 1, 300, 350, "success"),
         ("r1", "nc", 1, 200, 250, "failure"),
         ("r1", "nd", 1, 100, 110, "skipped")])
    db.executemany(
        "INSERT INTO verifier_results (result_id, run_id, verifier_name,"
        " verdict, created_at) VALUES (?,?,?,?,?)",
        [("v1", "r1", "gate", "pass", 10),
         ("v2", "r1", "gate", "fail", 30),
         ("v3", "r1", "gate", "vacuous", 20),
         ("v0", "r1", "gate", "indeterminate", 10)])
    # run_id holds TEXT ids in an INTEGER-declared column: 'r1' stays text,
    # '42' is folded to integer 42 by SQLite affinity.
    db.executemany(
        "INSERT INTO llm_calls (provider, model_id, tier, feature_name,"
        " run_id, cost_usd, status) VALUES (?,?,?,?,?,?,?)",
        [("prov", "m1", "tier", "feat", "r1", 0.25, "success"),
         ("prov", "m1", "tier", "feat", "r1", 0.75, "success"),
         ("prov", "m1", "tier", "feat", "r1", 1.0, "success"),
         ("prov", "m1", "tier", "feat", "42", 2.0, "success")])
    db.executemany(
        "INSERT INTO execution_traces (trace_id, run_id, task_class, status,"
        " created_at) VALUES (?,?,?,?,?)",
        [("et-b", "r1", "code_fix", "success", "2023-11-14T01:00:00.000Z"),
         ("et-a", "r1", "code_fix", "success", "2023-11-14T01:00:00.000Z"),
         ("et3", "r1", "code_fix", "failure", "2023-11-14T02:00:00.000Z")])


@pytest.fixture
def history(tmp_path):
    db_path = tmp_path / "state.db"
    db = _build_db(db_path)
    _seed_ordering_runs(db)
    _seed_children(db)
    db.commit()
    db.close()
    return run_history.SqliteRunHistory(str(db_path))


def _col(row, key):
    return row[key] if isinstance(row, dict) else row[0]


def _ids(rows):
    return [_col(row, "id") for row in rows]


def _num(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return value


def _empty(result):
    return result is None or len(list(result)) == 0


def _zero_cost(value):
    if not isinstance(value, dict):
        return value in (0, 0.0)
    return all(not item for item in value.values())


# ── Done When 1: the SQLite adapter ─────────────────────────────────────────


def test_list_runs_orders_newest_first_text_timestamp_by_time(history):
    # normalized keys descending; ties by id; NULL key last
    assert _ids(history.list_runs()) == [
        "r2", "t1", "t2", "rt", "r1", "rnull"]


def test_list_runs_ties_by_id_ascending_and_null_key_last(history):
    ids = _ids(history.list_runs())
    assert ids.index("t1") < ids.index("t2"), ids
    assert ids[-1] == "rnull", ids


def test_list_runs_filters_status_and_recipe(history):
    assert _ids(history.list_runs(status="failed")) == ["r2"]
    assert sorted(_ids(history.list_runs(recipe="code-fix"))) == [
        "r1", "r2", "rt"]
    assert sorted(_ids(history.list_runs(status="published",
                                         recipe="research"))) == ["t1", "t2"]


def test_list_runs_limit_takes_the_newest(history):
    assert _ids(history.list_runs(limit=2)) == ["r2", "t1"]


def test_list_runs_default_limit_is_50(tmp_path):
    db_path = tmp_path / "state.db"
    db = _build_db(db_path)
    _insert_run(db, "top", E + 999)
    for i in range(55):
        _insert_run(db, f"f{i:02d}", E - 1000 - i)
    db.commit()
    db.close()
    ids = _ids(run_history.SqliteRunHistory(str(db_path)).list_runs())
    assert len(ids) == 50, len(ids)
    assert ids[0] == "top"
    assert "f54" not in ids


def test_child_collections_ordering(history):
    assert [_col(r, "node_id") for r in history.node_attempts("r1")] == [
        "na", "nd", "nc", "nb"]
    assert [_col(r, "result_id") for r in history.verifier_results("r1")] == [
        "v0", "v1", "v3", "v2"]


def test_llm_calls_text_run_ids_and_traces_ordering(history):
    r1 = history.llm_calls("r1")
    assert [_num(_col(r, "id")) for r in r1] == [1, 2, 3]
    assert all(_num(_col(r, "cost_usd")) != 2.0 for r in r1)
    only42 = history.llm_calls("42")
    assert [_num(_col(r, "cost_usd")) for r in only42] == [2.0]
    assert [_col(r, "trace_id") for r in history.execution_traces("r1")] == [
        "et-a", "et-b", "et3"]


def test_missing_table_answers_empty_never_raising(tmp_path):
    db_path = tmp_path / "partial.db"
    db = _build_db(db_path, tables=("task_runs",))
    _insert_run(db, "r1", E)
    db.commit()
    db.close()
    rh = run_history.SqliteRunHistory(str(db_path))
    assert _ids(rh.list_runs()) == ["r1"]
    assert _empty(rh.node_attempts("r1"))
    assert _empty(rh.verifier_results("r1"))
    assert _empty(rh.llm_calls("r1"))
    assert _empty(rh.execution_traces("r1"))
    assert _zero_cost(rh.run_cost("r1"))
    assert _zero_cost(rh.run_cost("no-such-run"))


def test_run_cost_sums_a_run_and_is_zero_when_empty(tmp_path):
    db_path = tmp_path / "state.db"
    db = _build_db(db_path)
    _insert_run(db, "costly", E, cost=2.0)
    _insert_run(db, "broke", E - 10, cost=5.0)
    db.executemany(
        "INSERT INTO llm_calls (provider, model_id, tier, feature_name,"
        " run_id, cost_usd, status) VALUES (?,?,?,?,?,?,?)",
        [("prov", "m1", "tier", "feat", "costly", 0.25, "success"),
         ("prov", "m1", "tier", "feat", "costly", 0.75, "success"),
         ("prov", "m1", "tier", "feat", "broke", 0.5, "success")])
    db.commit()
    db.close()
    rh = run_history.SqliteRunHistory(str(db_path))
    assert not _zero_cost(rh.run_cost("costly"))
    assert _zero_cost(rh.run_cost("no-such-run"))
    assert rh.run_cost("costly") == {
        "llm_calls": 2, "cost_usd": 1.0, "input_tokens": 0, "output_tokens": 0}
    assert rh.run_cost("broke")["cost_usd"] == pytest.approx(0.5)


# ── Done When 2: normalise_row ──────────────────────────────────────────────


def test_normalise_row_equivalences():
    nr = run_history.normalise_row
    assert nr({"a": 5}) == nr({"a": "5"})
    assert nr({"a": -7}) == nr({"a": "-7"})
    assert nr({"a": 0.1}) == nr({"a": 0.1000000000001})
    assert nr({"a": None}) != nr({"a": ""})


def test_normalise_row_bytes_bool_and_plain_text():
    nr = run_history.normalise_row
    assert nr({"a": b"\xde\xad"})["a"] == "dead"
    assert nr({"a": memoryview(b"\xde\xad")})["a"] == "dead"
    assert nr({"a": True})["a"] == 1
    assert nr({"a": False})["a"] == 0
    assert nr({"a": 5})["a"] == "5"
    assert nr({"a": 1234567890123.0})["a"] == format(1234567890123.0, ".9g")
    assert nr({"a": "plain text stays"})["a"] == "plain text stays"
    assert nr({"a": None})["a"] is None
    assert nr({"a": ""})["a"] == ""


# ── Done When 3: parity logic against a fake second adapter ─────────────────

DSN = "postgres://spec-user:spec-secret-pw@spec-host-1/specdb"
TARGET = "spec-host-1/specdb"
HOME_ID = "a1b2c3d4e5f60718"
PK_OF = {"task_runs": "id", "node_attempts": "id",
         "verifier_results": "result_id", "llm_calls": "id",
         "execution_traces": "trace_id"}
PARITY_TABLES = tuple(ALL_DDL)


class _FakeCursor:
    description = ()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, *args, **kwargs):
        return self

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def close(self):
        pass


class _FakeConn:
    def __init__(self):
        self.read_only = False
        self.closed = False

    def cursor(self, *args, **kwargs):
        return _FakeCursor()

    def execute(self, *args, **kwargs):
        return _FakeCursor()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def transaction(self, *args, **kwargs):
        return self


def _fake_connect(dsn=None, *args, **kwargs):
    return _FakeConn()


class FakePostgresStore:
    """A second adapter satisfying RunHistory, built from altered rows."""

    def __init__(self, conn=None, home_id=None, entries=None):
        self._entries = list(entries or [])

    def _entry(self, run_id):
        for rid, entry in self._entries:
            if rid == run_id:
                return entry
        return {}

    def get_run(self, run_id, *args, **kwargs):
        entry = self._entry(run_id)
        return dict(entry["run"]) if entry.get("run") else None

    def list_runs(self, limit=50, *, status=None, recipe=None, **kwargs):
        rows = [entry["run"] for _, entry in self._entries if entry.get("run")]
        if status is not None:
            rows = [r for r in rows if r.get("status") == status]
        if recipe is not None:
            rows = [r for r in rows if r.get("recipe") == recipe]
        return [dict(r) for r in rows[:limit]]

    def node_attempts(self, run_id, *args, **kwargs):
        return [dict(r) for r in self._entry(run_id).get("node_attempts", [])]

    def verifier_results(self, run_id, *args, **kwargs):
        return [dict(r) for r in self._entry(run_id).get("verifier_results", [])]

    def llm_calls(self, run_id, *args, **kwargs):
        return [dict(r) for r in self._entry(run_id).get("llm_calls", [])]

    def execution_traces(self, run_id, *args, **kwargs):
        return [dict(r) for r in self._entry(run_id).get("execution_traces", [])]

    def run_cost(self, run_id, *args, **kwargs):
        value = self._entry(run_id).get("run_cost")
        return dict(value) if isinstance(value, dict) else value


class ParityScaffold:
    def __init__(self, monkeypatch, tmp_path):
        self.monkeypatch = monkeypatch
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.db_path = self.home / "state.db"
        self.entries = None
        monkeypatch.setenv("MINI_ORK_HOME", str(self.home))
        for var in ("MO_STORE_DB", "MINI_ORK_DB", "MO_STORE_BACKEND",
                    "MO_STORE_PG_DSN_ENV", "MINI_ORK_TEST_PG_DSN"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("MINI_ORK_PG_DSN", DSN)
        monkeypatch.setattr(pg_mirror, "_connect", _fake_connect, raising=False)
        for module in (pg_mirror, run_history, db_parity_cmd):
            for name in ("_connect", "connect"):
                monkeypatch.setattr(module, name, _fake_connect, raising=False)

    def seed_sqlite(self):
        db = sqlite3.connect(str(self.db_path))
        for table in PARITY_TABLES:
            db.execute(ALL_DDL[table])
        # r_a (E-100) and r_b (E) are mirrored; r_new (E+100) may be newer.
        for rid, updated in (("r_a", E - 100), ("r_b", E), ("r_new", E + 100)):
            db.execute(
                "INSERT INTO task_runs (id, task_class, recipe, kickoff_path,"
                " status, cost_usd, duration_ms, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (rid, "code_fix", "code-fix", "kickoff.md", "published",
                 1.0, 1000, updated, updated))
        db.executemany(
            "INSERT INTO node_attempts (run_id, node_id, attempt_no,"
            " started_at, ended_at, result) VALUES (?,?,?,?,?,?)",
            [("r_a", "pa", 1, 100, 150, "success"),
             ("r_a", "pb", 1, 200, 250, "success")])
        db.execute(
            "INSERT INTO verifier_results (result_id, run_id, verifier_name,"
            " verdict, created_at) VALUES (?,?,?,?,?)",
            ("vr-b", "r_b", "gate", "pass", 5))
        db.executemany(
            "INSERT INTO llm_calls (provider, model_id, tier, feature_name,"
            " run_id, cost_usd, status) VALUES (?,?,?,?,?,?,?)",
            [("prov", "m1", "tier", "feat", "r_a", 0.25, "success"),
             ("prov", "m1", "tier", "feat", "r_new", 3.5, "success")])
        db.execute(
            "INSERT INTO execution_traces (trace_id, run_id, task_class,"
            " status, created_at) VALUES (?,?,?,?,?)",
            ("et-b", "r_b", "code_fix", "success", "2023-11-14T00:00:00.000Z"))
        db.commit()
        db.close()
        real = run_history.SqliteRunHistory(str(self.db_path))
        run_ids = [r["id"] for r in real.list_runs(limit=50)]
        self.entries = []
        for rid in run_ids:
            self.entries.append((rid, {
                "run": dict(real.get_run(rid)),
                "node_attempts": [dict(r) for r in real.node_attempts(rid)],
                "verifier_results": [dict(r) for r in real.verifier_results(rid)],
                "llm_calls": [dict(r) for r in real.llm_calls(rid)],
                "execution_traces": [dict(r) for r in real.execution_traces(rid)],
                "run_cost": real.run_cost(rid),
            }))
        return run_ids

    def install_fake(self, entries=None):
        entries = self.entries if entries is None else entries

        def factory(conn=None, home_id=None, *args, **kwargs):
            return FakePostgresStore(entries=entries)

        self.monkeypatch.setattr(
            run_history, "PostgresRunHistory", factory, raising=False)
        self.monkeypatch.setattr(
            db_parity_cmd, "PostgresRunHistory", factory, raising=False)

    def write_state(self, watermark):
        state = {"home_id": HOME_ID, "targets": {TARGET: {"tables": {}}}}
        for table in PARITY_TABLES:
            state["targets"][TARGET]["tables"][table] = {
                "watermark": watermark,
                "watermark_column": "updated_at",
                "columns": [],
                "postgres_table": "mo_" + table,
                "sent_at_watermark": {},
            }
        (self.home / "pg-mirror-state.json").write_text(
            json.dumps(state, indent=2) + "\n")

    def run(self, *extra):
        return db_parity_cmd.main(["--home", str(self.home), *extra])


@pytest.fixture
def parity(monkeypatch, tmp_path):
    return ParityScaffold(monkeypatch, tmp_path)


def _captured(capsys):
    captured = capsys.readouterr()
    return captured.out + captured.err


def _mutate_cell(entries, rid, table, pk_value, column, value):
    for entry_rid, entry in entries:
        if entry_rid == rid:
            for row in entry[table]:
                if str(row.get(PK_OF[table])) == str(pk_value):
                    row[column] = value
                    return
    raise AssertionError("mutation target not found: %s.%s" % (rid, table))


def test_parity_identical_data_exits_zero(parity, capsys):
    parity.seed_sqlite()
    parity.install_fake()
    parity.write_state(E + 1000)
    rc = parity.run("--dsn-env", "MINI_ORK_PG_DSN")
    text = _captured(capsys)
    assert rc == 0, text
    assert "spec-secret-pw" not in text


def test_parity_changed_cost_cell_exits_one_naming_the_cell(parity, capsys):
    parity.seed_sqlite()
    _mutate_cell(parity.entries, "r_a", "llm_calls", 1, "cost_usd", 9.99)
    parity.install_fake()
    parity.write_state(E + 1000)
    rc = parity.run("--dsn-env", "MINI_ORK_PG_DSN")
    text = _captured(capsys)
    assert rc == 1, text
    for token in ("llm_calls", "cost_usd", "0.25", "9.99"):
        assert token in text, (token, text)


def test_parity_one_sided_column_is_a_schema_difference(parity, capsys):
    parity.seed_sqlite()
    for _, entry in parity.entries:
        entry["run"]["mo_extra"] = "zz"
    parity.install_fake()
    parity.write_state(E + 1000)
    rc = parity.run("--dsn-env", "MINI_ORK_PG_DSN")
    text = _captured(capsys)
    assert rc == 1, text
    assert "mo_extra" in text, text


def test_parity_run_newer_than_watermark_is_pending_not_divergence(parity, capsys):
    parity.seed_sqlite()
    mirrored = [(rid, entry) for rid, entry in parity.entries if rid != "r_new"]
    parity.install_fake(mirrored)
    parity.write_state(E)
    rc = parity.run("--dsn-env", "MINI_ORK_PG_DSN", "--json")
    text = _captured(capsys)
    assert rc == 0, text
    payload = json.loads(text)
    assert not payload["divergences"], payload
    assert "r_new" in json.dumps(payload["pending"]), payload


def test_parity_empty_mirror_exits_three_with_hint(parity, capsys):
    parity.seed_sqlite()
    parity.install_fake(entries=[])
    rc = parity.run("--dsn-env", "MINI_ORK_PG_DSN")
    text = _captured(capsys)
    assert rc == 3, text
    assert "db-mirror" in text, text


def test_parity_missing_dsn_env_exits_two(parity, capsys):
    parity.seed_sqlite()
    parity.write_state(E + 1000)
    rc = parity.run("--dsn-env", "MINI_ORK_SPEC_UNSET_DSN")
    text = _captured(capsys)
    assert rc == 2, text
    assert "MINI_ORK_SPEC_UNSET_DSN" in text, text


def test_parity_missing_node_attempt_is_a_row_count_difference(parity, capsys):
    parity.seed_sqlite()
    for _, entry in parity.entries:
        if entry["run"].get("id") == "r_a":
            entry["node_attempts"] = entry["node_attempts"][:1]
    parity.install_fake()
    parity.write_state(E + 1000)
    rc = parity.run("--dsn-env", "MINI_ORK_PG_DSN")
    text = _captured(capsys)
    assert rc == 1, text
    assert "node_attempts" in text, text


def test_parity_json_reports_the_contract_fields(parity, capsys):
    parity.seed_sqlite()
    parity.install_fake()
    parity.write_state(E + 1000)
    rc = parity.run("--dsn-env", "MINI_ORK_PG_DSN", "--runs", "2", "--json")
    text = _captured(capsys)
    assert rc == 0, text
    payload = json.loads(text)
    for key in ("home_id", "target", "runs_checked", "pending", "divergences"):
        assert key in payload, payload
    assert payload["home_id"] == HOME_ID
    assert payload["runs_checked"] == 2


def test_parity_runs_option_limits_to_the_newest_sqlite_runs(parity, capsys):
    parity.seed_sqlite()
    parity.install_fake()
    parity.write_state(E + 1000)
    rc = parity.run("--dsn-env", "MINI_ORK_PG_DSN", "--runs", "2", "--json")
    text = _captured(capsys)
    assert rc == 0, text
    assert json.loads(text)["runs_checked"] == 2
    rc = parity.run("--dsn-env", "MINI_ORK_PG_DSN", "--runs", "1", "--json")
    text = _captured(capsys)
    assert rc == 0, text
    assert json.loads(text)["runs_checked"] == 1


# ── Done When 4: backend selection ──────────────────────────────────────────

SECRET_MARK = "spec-secret-pw-7f3a"
SECRET_DSN = f"postgres://spec-user:{SECRET_MARK}@spec-host-9.invalid/spec-db"


def _fresh_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_SECRETS", str(home / "secrets.local.sh"))
    for var in ("MO_STORE_DB", "MINI_ORK_DB", "MO_STORE_BACKEND",
                "MO_STORE_PG_DSN_ENV", "MINI_ORK_PG_DSN"):
        monkeypatch.delenv(var, raising=False)
    return home


def _call_store():
    try:
        store = policy_store.run_history_store()
    except BaseException as exc:  # SystemExit is BaseException, not Exception
        return None, exc
    return store, None


def test_run_history_store_defaults_to_sqlite_adapter(monkeypatch, tmp_path):
    _fresh_home(monkeypatch, tmp_path)
    store, exc = _call_store()
    assert exc is None, exc
    assert isinstance(store, run_history.SqliteRunHistory)
    assert not isinstance(store, run_history.PostgresRunHistory)


def test_postgres_without_dsn_names_the_dsn_env_var(monkeypatch, tmp_path):
    _fresh_home(monkeypatch, tmp_path)
    monkeypatch.setenv("MO_STORE_BACKEND", "postgres")
    store, exc = _call_store()
    assert store is None, "run_history_store() did not fail closed without a DSN"
    assert exc is not None
    assert "MINI_ORK_PG_DSN" in str(exc), str(exc)
    assert SECRET_MARK not in str(exc), str(exc)


def test_unknown_backend_exits_sixty_four(monkeypatch, tmp_path):
    _fresh_home(monkeypatch, tmp_path)
    monkeypatch.setenv("MO_STORE_BACKEND", "spec-bogus")
    store, exc = _call_store()
    assert store is None, "an unknown MO_STORE_BACKEND must not select any adapter"
    assert isinstance(exc, SystemExit), exc
    assert exc.code == 64, exc.code


def test_postgres_failure_never_prints_the_dsn(monkeypatch, tmp_path):
    _fresh_home(monkeypatch, tmp_path)
    monkeypatch.setenv("MO_STORE_BACKEND", "postgres")
    monkeypatch.setenv("MINI_ORK_PG_DSN", SECRET_DSN)
    store, exc = _call_store()
    assert store is None, "postgres selection must fail closed without a mirror"
    assert exc is not None
    message = str(exc)
    assert SECRET_MARK not in message, message
    assert SECRET_DSN not in message, message


# ── Done When 5: live Postgres (skipif-gated on MINI_ORK_TEST_PG_DSN) ───────

LIVE_HOME_ID = "c0ffee00c0ffee01"
LIVE_DSN_ENV = "MINI_ORK_TEST_PG_DSN"
_LIVE = pytest.mark.skipif(
    not os.environ.get(LIVE_DSN_ENV),
    reason="MINI_ORK_TEST_PG_DSN is not set; live Postgres checks are "
           "declared skipif-gated by the kickoff",
)


def _seed_live(db_path):
    db = sqlite3.connect(str(db_path))
    for table in PARITY_TABLES:
        db.execute(ALL_DDL[table])
    for rid, updated in (("lr_a", E - 100), ("lr_b", E)):
        db.execute(
            "INSERT INTO task_runs (id, task_class, recipe, kickoff_path,"
            " status, cost_usd, duration_ms, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (rid, "code_fix", "code-fix", "kickoff.md", "published",
             1.0, 1000, updated, updated))
    db.execute(
        "INSERT INTO node_attempts (run_id, node_id, attempt_no, started_at,"
        " ended_at, result) VALUES (?,?,?,?,?,?)",
        ("lr_a", "la", 1, 100, 150, "success"))
    db.execute(
        "INSERT INTO verifier_results (result_id, run_id, verifier_name,"
        " verdict, created_at) VALUES (?,?,?,?,?)",
        ("lvr-b", "lr_b", "gate", "pass", 5))
    db.executemany(
        "INSERT INTO llm_calls (provider, model_id, tier, feature_name,"
        " run_id, cost_usd, status) VALUES (?,?,?,?,?,?,?)",
        [("prov", "m1", "tier", "feat", "lr_a", 0.25, "success"),
         ("prov", "m1", "tier", "feat", "lr_b", 1.5, "success")])
    db.execute(
        "INSERT INTO execution_traces (trace_id, run_id, task_class, status,"
        " created_at) VALUES (?,?,?,?,?)",
        ("let-b", "lr_b", "code_fix", "success", "2023-11-14T00:00:00.000Z"))
    db.commit()
    db.close()


def _mirror_live(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    db_path = home / "state.db"
    _seed_live(db_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    for var in ("MO_STORE_DB", "MINI_ORK_DB", "MO_STORE_BACKEND",
                "MO_STORE_PG_DSN_ENV"):
        monkeypatch.delenv(var, raising=False)
    report = pg_mirror.mirror(
        db_path, list(pg_mirror.DEFAULT_TABLES), LIVE_HOME_ID, LIVE_DSN_ENV, home)
    assert report["home_id"] == LIVE_HOME_ID, report
    return home, db_path


def _norm(rows):
    return [run_history.normalise_row(r) for r in rows]


@_LIVE
def test_live_postgres_adapter_matches_sqlite_on_every_method(monkeypatch, tmp_path):
    home, db_path = _mirror_live(tmp_path, monkeypatch)
    dsn = os.environ[LIVE_DSN_ENV]
    conn = pg_mirror._connect(dsn)
    try:
        pg_store = run_history.PostgresRunHistory(conn, LIVE_HOME_ID)
        sq_store = run_history.SqliteRunHistory(str(db_path))
        assert _norm(pg_store.list_runs()) == _norm(sq_store.list_runs())
        assert _norm(pg_store.list_runs(status="published")) == \
            _norm(sq_store.list_runs(status="published"))
        for rid in ("lr_a", "lr_b"):
            assert _norm(pg_store.node_attempts(rid)) == \
                _norm(sq_store.node_attempts(rid))
            assert _norm(pg_store.verifier_results(rid)) == \
                _norm(sq_store.verifier_results(rid))
            assert _norm(pg_store.llm_calls(rid)) == \
                _norm(sq_store.llm_calls(rid))
            assert _norm(pg_store.execution_traces(rid)) == \
                _norm(sq_store.execution_traces(rid))
            assert pg_store.run_cost(rid) == sq_store.run_cost(rid)
        for row in pg_store.list_runs():
            rid = _col(row, "id")
            assert _norm([pg_store.get_run(rid)]) == _norm([sq_store.get_run(rid)])
    finally:
        conn.close()


@_LIVE
def test_live_db_parity_exits_zero_against_a_fresh_mirror(monkeypatch, tmp_path):
    home, _db_path = _mirror_live(tmp_path, monkeypatch)
    dsn = os.environ[LIVE_DSN_ENV]
    monkeypatch.setenv("MINI_ORK_PG_DSN", dsn)
    rc = db_parity_cmd.main(["--home", str(home), "--json"])
    assert rc == 0


# ── review fixes: timestamp guard, UTC session, db-mirror prefix matching ───


@pytest.mark.parametrize("value, shaped", [
    ("2026-10-27 12:36:08", True),
    ("2026-10-27T12:36:08.5Z", True),
    ("2026-10-27", True),
    ("2026-13-45 10:00:00", False),
    ("2026-10-27 99:99:99", False),
    ("not a date", False),
])
def test_timestamp_guard_rejects_out_of_range_fields(value, shaped):
    """A value the guard admits is cast to timestamptz; out-of-range fields
    must sort as NULL instead of raising mid-query."""
    import re

    assert bool(re.match(run_history._TS_RE, value)) is shaped


def test_postgres_reads_run_in_a_utc_session():
    """SQLite reads a zone-less timestamp as UTC, so the Postgres session must too."""
    executed = []

    class _Cursor(_FakeCursor):
        def execute(self, sql, *args, **kwargs):
            executed.append(sql)

    class _Conn(_FakeConn):
        def cursor(self, *args, **kwargs):
            return _Cursor()

    store = run_history.PostgresRunHistory(_Conn(), "h1")
    store._readonly(lambda: None)
    assert executed == ["set local time zone 'UTC'"]


def test_db_mirror_refuses_home_prefix_as_home_id():
    """`--home` must not abbreviate to `--home-id` and write a path as the id."""
    from mini_ork.cli import db_mirror_cmd

    with pytest.raises(SystemExit):
        db_mirror_cmd._build_parser().parse_args(["--home", "/tmp/x"])
