"""Unit tests for the SQLite -> Postgres run-state mirror (``mini-ork db-mirror``).

Every Done When item in the kickoff is encoded here. A FakeConn/FakeCursor
records the SQL and parameters the engine issues, so no real Postgres is
needed; the declared seams (``_connect``, ``_import_psycopg`` and
``_vault_env``) are monkeypatched rather than manipulated through
``sys.modules``/``sys.path``. One test builds the *real* migration schema via
``mini_ork.stores.migrate.init_db``. The live test runs only when
``MINI_ORK_TEST_PG_DSN`` is set.
"""
import calendar
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import mini_ork.stores.pg_mirror as pg_mirror
import mini_ork.cli.db_mirror_cmd as db_mirror_cmd
import mini_ork.stores.migrate as mig

REPO = Path(__file__).resolve().parents[2]

# Deliberately no sslmode: the simple tier must not demand one. The password is
# a sentinel so the same DSN doubles as the leak probe (Done When 8).
TEST_DSN = "postgresql://mirror_user:hunter2-sentinel@pg.example.invalid:5432/teamdb"
UNPROTECTED_GAP = "secrets resolve in the clear (test fake vault)"


def _split_top_level(text):
    parts, depth, current = [], 0, []
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if current:
        parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def _unquote(name):
    name = name.strip()
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        return name[1:-1].replace('""', '"')
    return name


def apply_ddl(schema, sql):
    """Apply the mirror's DDL to a fake schema ``{table: {column: type}}``.

    Lets a test carry Postgres state across runs the way a real database
    does, so "the second run must not re-ALTER" can be asserted.
    """
    normalized = re.sub(r"\s+", " ", sql or "").strip().lower()
    match = re.match(r"create table if not exists (\w+) \((.*)\)$", normalized)
    if match:
        table, body = match.group(1), match.group(2)
        columns = schema.setdefault(table, {})
        for part in _split_top_level(body):
            if part.startswith("primary key"):
                continue
            name, _, rest = part.partition(" ")
            columns[_unquote(name)] = rest.replace(" not null", "").strip()
        return
    match = re.match(
        r"alter table (\w+) add column if not exists (\S+) (.+)$", normalized)
    if match:
        table, name, rest = match.groups()
        schema.setdefault(table, {})[_unquote(name)] = rest.split(" using ")[0].strip()
        return
    match = re.match(r"alter table (\w+) alter column (\S+) type (\S+)", normalized)
    if match:
        table, name, pg_type = match.groups()
        schema.setdefault(table, {})[_unquote(name)] = pg_type


class FakeCursor:
    """Records every statement the mirror issues, DB-API shaped."""

    def __init__(self, conn):
        self._conn = conn
        self._rows = []

    def execute(self, sql, params=None):
        self._conn.record(sql, params, many=False)
        self._rows = []
        normalized = re.sub(r"\s+", " ", sql or "").lower()
        if "information_schema.columns" in normalized and params:
            table = params[0]
            self._rows = list(self._conn.pg_columns.get(table, {}).items())
        return self

    def executemany(self, sql, seq):
        self._conn.record(sql, list(seq), many=True)
        return self

    def fetchone(self):
        return None

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class FakeConn:
    """Records SQL + params; can be told to fail the Nth commit.

    ``pg_columns`` models the live Postgres catalog: DDL the mirror issues is
    applied to it, so a test may reuse the same dict across runs to assert
    what a second run against the same database does.
    """

    def __init__(self, fail_commits=(), pg_columns=None):
        self.log = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.pg_columns = {} if pg_columns is None else pg_columns
        self._fail_commits = set(fail_commits)

    def record(self, sql, params, many=False):
        self.log.append((sql, params, many))
        normalized = re.sub(r"\s+", " ", sql or "").strip().lower()
        if normalized.startswith(("create table", "alter table")):
            apply_ddl(self.pg_columns, sql)

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        index = self.commits
        self.commits += 1
        if index in self._fail_commits:
            raise RuntimeError("simulated postgres COMMIT failure")

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class FakeVaultEnv(dict):
    """A VaultEnvironment-shaped mapping: resolve + protection_gap."""

    def __init__(self, values=None, gap=UNPROTECTED_GAP):
        super().__init__(values or {})
        self._gap = gap

    def protection_gap(self):
        return self._gap

    def resolve(self, key):
        return self.get(key)


def patch_seams(monkeypatch, conn=None, vault=None):
    calls = []

    def _fake_connect(dsn, *args, **kwargs):
        calls.append(dsn)
        if isinstance(conn, Exception):
            raise conn
        return conn

    monkeypatch.setattr(pg_mirror, "_connect", _fake_connect)
    if vault is not None:
        monkeypatch.setattr(pg_mirror, "_vault_env", lambda *a, **k: vault)
    return calls


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("MINI_ORK_HOME", str(h))
    monkeypatch.setenv("MINI_ORK_DB", str(h / "state.db"))
    monkeypatch.delenv("MINI_ORK_PG_DSN", raising=False)
    return h


def make_db(home_path, *, task_runs=True, node_attempts=True, verifier=False,
            llm=False, traces=False, traces_pk=True, task_rows=3):
    db = sqlite3.connect(str(Path(home_path) / "state.db"))
    if task_runs:
        db.execute(
            "CREATE TABLE task_runs (id TEXT PRIMARY KEY, recipe TEXT,"
            " status TEXT, cost_usd REAL, duration_ms INTEGER, updated_at TEXT)"
        )
        for i in range(1, task_rows + 1):
            db.execute(
                "INSERT INTO task_runs VALUES (?,?,?,?,?,?)",
                ("r%d" % i, "code-fix", "done" if i % 2 else "running",
                 i * 0.25, 1000 * i, "2026-01-0%dT00:00:00Z" % ((i - 1) % 9 + 1)),
            )
    if node_attempts:
        db.execute(
            "CREATE TABLE node_attempts (attempt_id TEXT PRIMARY KEY,"
            " run_id TEXT, node_id TEXT, payload BLOB, tries INTEGER,"
            " updated_at TEXT)"
        )
        for i in (1, 2):
            db.execute(
                "INSERT INTO node_attempts VALUES (?,?,?,?,?,?)",
                ("n%d" % i, "r1", "plan-%d" % i, b"\x00\x01blob", i,
                 "2026-01-0%dT00:00:00Z" % i),
            )
    if verifier:
        db.execute("CREATE TABLE verifier_results (id TEXT PRIMARY KEY, verdict TEXT)")
        db.execute("INSERT INTO verifier_results VALUES ('v1','pass')")
    if llm:
        db.execute("CREATE TABLE llm_calls (id TEXT PRIMARY KEY, model TEXT, cost REAL)")
        db.execute("INSERT INTO llm_calls VALUES ('c1','glm',0.01)")
    if traces:
        if traces_pk:
            db.execute("CREATE TABLE execution_traces (id TEXT PRIMARY KEY, span TEXT)")
        else:
            db.execute("CREATE TABLE execution_traces (trace_id TEXT, event TEXT)")
        db.execute("INSERT INTO execution_traces VALUES ('t1','span-a')")
        db.execute("INSERT INTO execution_traces VALUES ('t2','span-b')")
    db.commit()
    db.close()


def invoke(argv, monkeypatch, capsys):
    rc = None
    err = None
    argv = list(argv)
    try:
        try:
            rc = db_mirror_cmd.main(argv)
        except TypeError:
            monkeypatch.setattr("sys.argv", ["db-mirror"] + argv)
            rc = db_mirror_cmd.main()
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
        err = exc
    except BaseException as exc:  # the clause is about what may reach the user
        rc = None
        err = exc
    captured = capsys.readouterr()
    text = captured.out + "\n" + captured.err
    return rc, text, err


def norm_sql(sql):
    return re.sub(r"\s+", " ", sql or "").lower()


def all_sql(conn):
    return "\n".join(norm_sql(sql) for sql, _p, _m in conn.log)


def create_sql(conn, table):
    """The ``CREATE TABLE`` statement issued for ``table`` ('' if none)."""
    for sql, _params, _many in conn.log:
        normalized = norm_sql(sql)
        if normalized.startswith("create table") and table in normalized:
            return normalized
    return ""


def upsert_entries(conn, table):
    out = []
    for sql, params, many in conn.log:
        s = norm_sql(sql)
        if "insert" in s and "on conflict" in s and re.search(
            r"into\s+%s\b" % re.escape(table), s
        ):
            out.append((s, params, many))
    return out


def rows_in_entry(params, many):
    if many and isinstance(params, (list, tuple)):
        return list(params)
    if (isinstance(params, (list, tuple)) and params
            and all(isinstance(p, (list, tuple)) for p in params)):
        return list(params)
    return [params]


def upsert_rows(conn, table):
    rows = []
    for _s, params, many in upsert_entries(conn, table):
        rows.extend(rows_in_entry(params, many))
    return rows


def flat_values(rows):
    out = []
    for row in rows:
        if isinstance(row, (list, tuple)):
            out.extend(row)
        else:
            out.append(row)
    return [str(v) for v in out]


def json_keys(obj):
    keys = set()
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str):
                keys.add(key)
            keys |= json_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            keys |= json_keys(item)
    return keys


def state_of(home):
    return json.loads((Path(home) / "pg-mirror-state.json").read_text(encoding="utf-8"))


def watermark_of(home, table="task_runs"):
    for entry in state_of(home).get("targets", {}).values():
        if isinstance(entry, dict):
            item = entry.get("tables", {}).get(table)
            if item is not None:
                return item.get("watermark")
    return None


def upsert_ids(conn, table):
    return {row[1] for row in upsert_rows(conn, table) if len(row) > 1}


def epoch(text):
    """The UTC epoch SQLite's ``strftime('%s', text)`` returns for ``text``."""
    return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))


def _untyped_db(home, rows):
    """A ``task_runs`` whose ``updated_at`` has no affinity, so ints stay ints."""
    db = sqlite3.connect(str(Path(home) / "state.db"))
    db.execute(
        "create table if not exists task_runs "
        "(id integer primary key, updated_at, payload text)")
    db.executemany("insert into task_runs values (?, ?, ?)", rows)
    db.commit()
    db.close()


# ── Done When 1: tables, keys, type mapping, every row ─────────────────────


def test_creates_mo_tables_with_home_id_and_composite_pks(home, monkeypatch, capsys):
    make_db(home)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "task_runs,node_attempts"], monkeypatch, capsys)
    assert rc == 0, text
    sql = all_sql(conn)
    assert "create table" in sql
    assert "mo_task_runs" in sql and "mo_node_attempts" in sql
    assert re.search(r"_home_id\s+text\s+not\s+null", sql)
    assert re.search(r"primary\s+key\s*\(\s*_home_id\s*,\s*id\s*\)", sql)
    assert re.search(r"primary\s+key\s*\(\s*_home_id\s*,\s*attempt_id\s*\)", sql)
    assert re.search(r"duration_ms\s+bigint", sql)
    assert re.search(r"cost_usd\s+double\s+precision", sql)
    assert re.search(r"payload\s+bytea", sql)


def test_upserts_every_row_and_stores_watermarks(home, monkeypatch, capsys):
    make_db(home)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "task_runs,node_attempts"], monkeypatch, capsys)
    assert rc == 0, text
    assert len(upsert_rows(conn, "mo_task_runs")) == 3
    assert len(upsert_rows(conn, "mo_node_attempts")) == 2
    state = Path(home) / "pg-mirror-state.json"
    assert state.is_file()
    keys = json_keys(json.loads(state.read_text(encoding="utf-8")))
    assert {"task_runs", "node_attempts"} <= keys
    assert stat.S_IMODE(os.stat(str(state)).st_mode) == 0o600


# ── Done When 2: home id ────────────────────────────────────────────────────


def test_home_id_random_persisted_and_override(home, monkeypatch, capsys):
    """The default id is a random uuid, not the path hash; it persists, and an
    explicit ``--home-id`` overrides for one run without replacing it."""
    make_db(home)
    state_file = Path(home) / "pg-mirror-state.json"

    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 0, text
    first_id = json.loads(state_file.read_text(encoding="utf-8"))["home_id"]
    path_hash = hashlib.sha256(
        str(Path(home).resolve()).encode("utf-8")).hexdigest()[:16]
    assert re.fullmatch(r"[0-9a-f]{16}", first_id), first_id
    assert first_id != path_hash, "the id must not be derived from the path"
    assert first_id in flat_values(upsert_rows(conn, "mo_task_runs"))

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    assert f"home id {first_id} ->" in text2, "the id must persist across runs"

    conn3 = FakeConn()
    patch_seams(monkeypatch, conn=conn3, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc3, text3, _ = invoke(
        ["--tables", "task_runs", "--home-id", "team-home-7"], monkeypatch, capsys)
    assert rc3 == 0, text3
    values = flat_values(upsert_rows(conn3, "mo_task_runs"))
    assert "team-home-7" in values
    assert first_id not in values
    # An override is not the first id, so it is not persisted.
    assert json.loads(state_file.read_text(encoding="utf-8"))["home_id"] == first_id


# ── Done When 3: incremental watermark ──────────────────────────────────────


def test_second_run_no_upserts_and_changed_row_only(home, monkeypatch, capsys):
    make_db(home, verifier=True)
    tables = "task_runs,node_attempts,verifier_results"

    conn1 = FakeConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", tables], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert len(upsert_rows(conn1, "mo_task_runs")) == 3
    assert len(upsert_rows(conn1, "mo_node_attempts")) == 2
    assert len(upsert_rows(conn1, "mo_verifier_results")) == 1

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", tables], monkeypatch, capsys)
    assert rc2 == 0, text2
    assert upsert_rows(conn2, "mo_task_runs") == []
    assert upsert_rows(conn2, "mo_node_attempts") == []
    assert upsert_rows(conn2, "mo_verifier_results") == []

    db = sqlite3.connect(str(Path(home) / "state.db"))
    db.execute("UPDATE task_runs SET updated_at = '2026-06-01T00:00:00Z' WHERE id = 'r2'")
    db.commit()
    db.close()

    conn3 = FakeConn()
    patch_seams(monkeypatch, conn=conn3, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc3, text3, _ = invoke(["--tables", tables], monkeypatch, capsys)
    assert rc3 == 0, text3
    rows = upsert_rows(conn3, "mo_task_runs")
    assert len(rows) == 1
    assert "r2" in flat_values(rows)


def test_mixed_type_updated_at_uses_one_normalized_key(home, monkeypatch, capsys):
    """A live state.db held 2,087 integer updated_at values beside 2 text
    timestamps in task_runs; max() over the mix raised TypeError and failed the
    table. One SQL-normalized integer key orders them all: the parseable text
    row sets the watermark, while rows whose text is not a date normalize to
    NULL and are re-sent every run (the upsert absorbs them)."""
    make_db(home, node_attempts=False)
    db = sqlite3.connect(str(Path(home) / "state.db"))
    db.execute("UPDATE task_runs SET updated_at = 1795000000 WHERE id = 'r1'")
    db.execute("UPDATE task_runs SET updated_at = 1795000100 WHERE id = 'r2'")
    db.execute("UPDATE task_runs SET updated_at = '2026-10-27 12:36:08' WHERE id = 'r3'")
    db.commit()
    db.close()

    conn1 = FakeConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert "TypeError" not in text1
    assert len(upsert_rows(conn1, "mo_task_runs")) == 3
    state = json.loads((Path(home) / "pg-mirror-state.json").read_text(encoding="utf-8"))
    watermark = state["targets"]["pg.example.invalid:5432/teamdb"]["tables"][
        "task_runs"]["watermark"]
    assert isinstance(watermark, int) and not isinstance(watermark, bool)

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    values = flat_values(upsert_rows(conn2, "mo_task_runs"))
    # '1795000000' in a TEXT column is not a date: NULL key, re-sent, hidden
    # from nothing. The parseable row at the watermark is unchanged: skipped.
    assert "r1" in values and "r2" in values
    assert "r3" not in values


# ── Review fixes: normalized integer watermark key ─────────────────────────


def test_text_first_then_a_later_integer_row_is_still_mirrored(home, monkeypatch, capsys):
    """DW1: a text watermark must not hide later integer rows.

    The table starts with two text timestamps, so the first run's watermark is
    a text-derived integer. A row inserted afterwards with an integer
    ``updated_at`` newer than everything must still be selected on run 2.
    """
    _untyped_db(home, [
        (1, "2026-05-30 12:00:00", "a"),
        (2, "2026-06-01 00:00:00", "b"),
    ])
    conn1 = FakeConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert upsert_ids(conn1, "mo_task_runs") == {1, 2}
    watermark = watermark_of(home)
    assert isinstance(watermark, int) and not isinstance(watermark, bool)
    assert watermark == epoch("2026-06-01 00:00:00")

    newer = watermark + 3600
    _untyped_db(home, [(3, newer, "c")])
    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    assert upsert_ids(conn2, "mo_task_runs") == {3}
    assert watermark_of(home) == newer


def test_unparseable_updated_at_is_resent_and_blocks_nothing(home, monkeypatch, capsys):
    """DW2: a NULL-key row is re-sent every run and never hides later rows."""
    _untyped_db(home, [
        (1, "not a date", "a"),
        (2, "2026-03-01 00:00:01", "b"),
    ])
    conn1 = FakeConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert upsert_ids(conn1, "mo_task_runs") == {1, 2}

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    assert upsert_ids(conn2, "mo_task_runs") == {1}

    _untyped_db(home, [(3, "2026-04-01 00:00:01", "c")])
    conn3 = FakeConn()
    patch_seams(monkeypatch, conn=conn3, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc3, text3, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc3 == 0, text3
    assert upsert_ids(conn3, "mo_task_runs") == {1, 3}


def test_real_shape_ints_plus_one_text_row(home, monkeypatch, capsys):
    """DW3: 3 integer rows plus one 'YYYY-MM-DD HH:MM:SS' row all land in run 1;
    run 2 re-sends nothing older than the watermark."""
    text_when = "2026-12-31 23:59:59"
    _untyped_db(home, [
        (1, 1760000000, "a"),
        (2, 1760000100, "b"),
        (3, 1760000200, "c"),
        (4, text_when, "d"),
    ])
    conn1 = FakeConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert upsert_ids(conn1, "mo_task_runs") == {1, 2, 3, 4}
    watermark = watermark_of(home)
    assert isinstance(watermark, int) and not isinstance(watermark, bool)
    assert watermark == epoch(text_when)

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    assert upsert_rows(conn2, "mo_task_runs") == []


def _write_task_runs_state(home, watermark):
    state = {
        "home_id": "0123456789abcdef",
        "targets": {pg_mirror.describe_dsn(TEST_DSN): {"tables": {"task_runs": {
            "watermark": watermark,
            "watermark_column": "updated_at",
            "columns": ["id", "updated_at", "payload"],
            "postgres_table": "mo_task_runs",
            "sent_at_watermark": {},
        }}}},
    }
    (Path(home) / "pg-mirror-state.json").write_text(
        json.dumps(state, indent=2) + "\n", encoding="utf-8")


def test_legacy_text_watermark_state_migrates_without_crashing(home, monkeypatch, capsys):
    """DW4: an old state file's text watermark is normalized on load."""
    legacy_text = "2026-01-02 00:00:01"
    legacy_epoch = epoch(legacy_text)
    _untyped_db(home, [
        (1, "2026-01-01 00:00:01", "below"),
        (2, "2026-01-03 00:00:01", "above"),
        (3, legacy_epoch + 100000, "above-int"),
    ])
    _write_task_runs_state(home, legacy_text)

    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 0, text
    assert upsert_ids(conn, "mo_task_runs") == {2, 3}
    after = watermark_of(home)
    assert isinstance(after, int) and not isinstance(after, bool)
    assert after == legacy_epoch + 100000


def test_legacy_unparseable_watermark_restarts_that_table(home, monkeypatch, capsys):
    """DW4: a text watermark that converts to NULL restarts the table, once."""
    _untyped_db(home, [
        (1, "2026-01-01 00:00:01", "a"),
        (2, "2026-01-03 00:00:01", "b"),
    ])
    _write_task_runs_state(home, "01/02/2026 12:00")

    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 0, text
    assert upsert_ids(conn, "mo_task_runs") == {1, 2}
    assert isinstance(watermark_of(home), int)


# ── Review fixes: a unique per-home id ─────────────────────────────────────


def test_same_path_with_a_fresh_state_file_gets_a_new_home_id(home, monkeypatch, capsys):
    """DW5: two machines at one path must not share one Postgres partition."""
    make_db(home)
    state_file = Path(home) / "pg-mirror-state.json"

    conn1 = FakeConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1
    first = state_of(home)["home_id"]

    state_file.unlink()          # a second machine initializing the same path
    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    second = state_of(home)["home_id"]

    assert first != second
    assert re.fullmatch(r"[0-9a-f]{16}", first)
    assert re.fullmatch(r"[0-9a-f]{16}", second)


def test_legacy_path_hash_state_gets_a_new_id_and_one_notice(home, monkeypatch, capsys):
    """DW5: an old path-hash id is kept as legacy_home_id and noticed once."""
    make_db(home)
    legacy = hashlib.sha256(
        str(Path(home).resolve()).encode("utf-8")).hexdigest()[:16]
    (Path(home) / "pg-mirror-state.json").write_text(
        json.dumps({"home_id": legacy, "targets": {}}, indent=2) + "\n",
        encoding="utf-8")

    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 0, text
    state = state_of(home)
    assert re.fullmatch(r"[0-9a-f]{16}", state["home_id"])
    assert state["home_id"] != legacy
    assert state["legacy_home_id"] == legacy

    extras = [
        line for line in text.splitlines()
        if line.strip() and not (
            line.startswith("home id ") or line.startswith("  task_runs"))
    ]
    assert len(extras) == 1, text
    assert "not rewritten" in extras[0]


def test_explicit_home_id_on_first_use_is_persisted(home, monkeypatch, capsys):
    """DW5: --home-id X on first use is persisted and reused afterwards."""
    make_db(home)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(
        ["--tables", "task_runs", "--home-id", "custom-id-123"], monkeypatch, capsys)
    assert rc == 0, text
    assert "home id custom-id-123 ->" in text
    assert state_of(home)["home_id"] == "custom-id-123"

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    assert "home id custom-id-123 ->" in text2


# ── Done When 4: no declared PK -> _rowid ──────────────────────────────────


def test_table_without_declared_pk_uses_rowid(home, monkeypatch, capsys):
    make_db(home, task_runs=False, node_attempts=False, traces=True, traces_pk=False)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "execution_traces"], monkeypatch, capsys)
    assert rc == 0, text
    sql = all_sql(conn)
    assert re.search(r"_rowid\s+bigint", sql)
    assert re.search(r"primary\s+key\s*\(\s*_home_id\s*,\s*_rowid\s*\)", sql)
    assert len(upsert_rows(conn, "mo_execution_traces")) == 2


# ── Done When 4b: late column -> ADD COLUMN IF NOT EXISTS ──────────────────


def test_new_sqlite_column_triggers_add_column_if_not_exists(home, monkeypatch, capsys):
    make_db(home)
    postgres = {}
    conn1 = FakeConn(pg_columns=postgres)
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1

    db = sqlite3.connect(str(Path(home) / "state.db"))
    db.execute("ALTER TABLE task_runs ADD COLUMN label TEXT")
    db.execute(
        "INSERT INTO task_runs (id, recipe, status, cost_usd, duration_ms,"
        " updated_at, label) VALUES ('r9','code-fix','done',1.5,9000,"
        "'2026-07-01T00:00:00Z','tagged-new')"
    )
    db.commit()
    db.close()

    conn2 = FakeConn(pg_columns=postgres)
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    alters = [s for s, _p, _m in conn2.log if re.search(r"alter\s+table", norm_sql(s))]
    assert alters, "a late SQLite column must produce an ALTER TABLE"
    joined = "\n".join(norm_sql(s) for s in alters)
    assert "mo_task_runs" in joined and "label" in joined
    assert re.search(r"if\s+not\s+exists", joined)
    assert len(alters) == 1, "only the missing column may be altered"
    assert "tagged-new" in flat_values(upsert_rows(conn2, "mo_task_runs"))


class _BlindCatalogConn(FakeConn):
    """Driver whose ``information_schema`` probe always comes back empty.

    Real Postgres reports its columns, but a proxy, a lagging replica or a
    driver shim can stay silent. The mirror must still converge a late column
    from what it last recorded locally instead of concluding the table is new.
    """

    def cursor(self):
        cursor = super().cursor()
        cursor.fetchall = lambda: []
        return cursor


def test_late_column_is_altered_when_the_catalog_cannot_report_it(home, monkeypatch, capsys):
    make_db(home)
    conn1 = _BlindCatalogConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1

    db = sqlite3.connect(str(Path(home) / "state.db"))
    db.execute("ALTER TABLE task_runs ADD COLUMN label TEXT")
    db.execute(
        "INSERT INTO task_runs (id, recipe, status, cost_usd, duration_ms,"
        " updated_at, label) VALUES ('r9','code-fix','done',1.5,9000,"
        "'2026-07-01T00:00:00Z','tagged-new')"
    )
    db.commit()
    db.close()

    conn2 = _BlindCatalogConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    alters = [s for s, _p, _m in conn2.log if re.search(r"alter\s+table", norm_sql(s))]
    assert len(alters) == 1, "only the column that appeared later may be altered"
    joined = norm_sql(alters[0])
    assert "mo_task_runs" in joined and "label" in joined
    assert re.search(r"if\s+not\s+exists", joined)
    assert "tagged-new" in flat_values(upsert_rows(conn2, "mo_task_runs"))


# ── Done When 5: commit failure holds the watermark ────────────────────────


def test_commit_raises_watermark_held_and_next_run_retries(home, monkeypatch, capsys):
    make_db(home)
    conn1 = FakeConn(fail_commits={0})
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs,node_attempts"], monkeypatch, capsys)
    assert rc1 == 1, text1

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs,node_attempts"], monkeypatch, capsys)
    assert rc2 == 0, text2
    counts = sorted((len(upsert_rows(conn2, "mo_task_runs")),
                     len(upsert_rows(conn2, "mo_node_attempts"))))
    assert counts == [0, 3], counts


# ── Done When 6: driver missing / DSN missing ──────────────────────────────


def test_psycopg_missing_exits_2_with_install_hint(home, monkeypatch, capsys):
    make_db(home)

    # Drive the missing driver through the declared import seam, never by
    # editing sys.modules: the real _connect converts ImportError into the
    # install hint.
    def _no_driver():
        raise ImportError("psycopg is not installed (test)")

    monkeypatch.setattr(pg_mirror, "_import_psycopg", _no_driver)
    monkeypatch.setattr(pg_mirror, "_vault_env",
                        lambda *a, **k: FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 2, text
    assert "mini-ork[postgres]" in text


def test_missing_dsn_exits_2_naming_env_var_not_value(home, monkeypatch, capsys):
    make_db(home)
    patch_seams(monkeypatch, conn=FakeConn(), vault=FakeVaultEnv({}))
    monkeypatch.delenv("MINI_ORK_PG_DSN", raising=False)
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 2, text
    assert "MINI_ORK_PG_DSN" in text

    rc2, text2, _ = invoke(
        ["--tables", "task_runs", "--dsn-env", "MINI_ORK_SPEC_ABSENT_DSN"],
        monkeypatch, capsys)
    assert rc2 == 2, text2
    assert "MINI_ORK_SPEC_ABSENT_DSN" in text2


def test_dsn_resolves_through_the_vault_seam(home, monkeypatch, capsys):
    make_db(home)
    dsn2 = "postgresql://spec-resolve@pg2.example.invalid/db2"
    conn = FakeConn()
    calls = patch_seams(monkeypatch, conn=conn,
                        vault=FakeVaultEnv({"MINI_ORK_SPEC_DSN_CUSTOM": dsn2}))
    rc, text, _ = invoke(
        ["--tables", "task_runs", "--dsn-env", "MINI_ORK_SPEC_DSN_CUSTOM"],
        monkeypatch, capsys)
    assert rc == 0, text
    assert calls == [dsn2]


# ── Done When 7: secure tier ───────────────────────────────────────────────


def _secure_config(home):
    cfg_dir = Path(home) / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "pg-mirror.yaml").write_text("tier: secure\n", encoding="utf-8")


def test_secure_tier_unprotected_vault_exits_2(home, monkeypatch, capsys):
    make_db(home)
    _secure_config(home)
    patch_seams(monkeypatch, conn=FakeConn(), vault=FakeVaultEnv(
        {"MINI_ORK_PG_DSN": TEST_DSN + "?sslmode=require"}, gap=UNPROTECTED_GAP))
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 2, text


def test_secure_tier_dsn_without_sslmode_exits_2(home, monkeypatch, capsys):
    make_db(home)
    _secure_config(home)
    patch_seams(monkeypatch, conn=FakeConn(),
                vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}, gap=None))
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 2, text


def test_secure_tier_verify_full_mirrors(home, monkeypatch, capsys):
    make_db(home)
    _secure_config(home)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv(
        {"MINI_ORK_PG_DSN": TEST_DSN + "?sslmode=verify-full"}, gap=None))
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 0, text
    assert len(upsert_rows(conn, "mo_task_runs")) == 3


# ── Done When 8: no DSN leak ───────────────────────────────────────────────


def test_dsn_sentinel_appears_in_no_output_or_exception(home, monkeypatch, capsys):
    make_db(home)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc_ok, text_ok, err_ok = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc_ok == 0, text_ok
    assert err_ok is None
    assert "hunter2-sentinel" not in text_ok

    boom = RuntimeError("connection failed: " + TEST_DSN)
    patch_seams(monkeypatch, conn=boom, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc_boom, text_boom, err_boom = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    # A connection failure is a configuration error (exit 2), reported as a
    # redacted message; it never escapes as a traceback carrying the DSN.
    assert rc_boom == 2, text_boom
    assert err_boom is None
    assert "hunter2-sentinel" not in text_boom
    assert "hunter2-sentinel" not in repr(err_boom)


# ── Done When 9: dry-run connects to nothing ───────────────────────────────


def test_dry_run_connects_to_nothing_and_prints_ddl(home, monkeypatch, capsys):
    make_db(home)
    conn = FakeConn()
    calls = patch_seams(monkeypatch, conn=conn,
                        vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--dry-run"], monkeypatch, capsys)
    assert calls == []
    assert rc == 0, text
    flat = re.sub(r"\s+", " ", text.lower())
    assert "create table" in flat
    assert "mo_task_runs" in flat and "mo_node_attempts" in flat
    assert "_home_id" in text
    assert re.search(r"\b3\b", text)
    assert re.search(r"\b2\b", text)


def test_table_missing_from_sqlite_skipped_with_warning(home, monkeypatch, capsys):
    make_db(home)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "task_runs,verifier_results"], monkeypatch, capsys)
    assert rc == 0, text
    assert len(upsert_rows(conn, "mo_task_runs")) == 3
    assert "verifier_results" in text


def test_default_table_set_is_the_five_run_state_tables(home, monkeypatch, capsys):
    make_db(home, verifier=True, llm=True, traces=True)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke([], monkeypatch, capsys)
    assert rc == 0, text
    sql = all_sql(conn)
    for table in ("mo_task_runs", "mo_node_attempts", "mo_verifier_results",
                  "mo_llm_calls", "mo_execution_traces"):
        assert table in sql, table


def test_upserts_batched_in_500_row_chunks(home, monkeypatch, capsys):
    make_db(home, node_attempts=False, task_rows=501)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 0, text
    sizes = [len(rows_in_entry(params, many))
             for _s, params, many in upsert_entries(conn, "mo_task_runs")]
    assert sum(sizes) == 501
    assert max(sizes) <= 500
    assert len(sizes) >= 2
    # Each batch commits (the first commit also carries the DDL); a first sync
    # never loads the whole table into one transaction.
    assert conn.commits >= len(sizes) >= 2


# ── Done When 10: CLI surface ──────────────────────────────────────────────


def test_json_flag_is_accepted(home, monkeypatch, capsys):
    make_db(home)
    patch_seams(monkeypatch, conn=FakeConn(),
                vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--json", "--tables", "task_runs"], monkeypatch, capsys)
    assert rc == 0, text
    assert "hunter2-sentinel" not in text


def test_unknown_flag_is_a_usage_error_exit_2(home, monkeypatch, capsys):
    rc, text, _ = invoke(["--definitely-not-a-flag"], monkeypatch, capsys)
    assert rc == 2, text


def test_registration_present():
    import mini_ork.cli.main as cli_main

    assert "db-mirror" in cli_main.SUBCOMMAND_REGISTRY


# ── Review fixes: DDL from Postgres, watermark correctness, batch commits ──


def test_ddl_is_issued_against_a_fresh_postgres_not_local_state(home, monkeypatch, capsys):
    """F1: a home pointed at a brand-new Postgres still creates its tables.

    The second run below carries the first run's local state but a new (empty)
    Postgres, so the DDL decision must come from Postgres, never from the
    state file — otherwise the tables are silently never created there.
    """
    make_db(home, task_rows=2)
    conn1 = FakeConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    assert upsert_rows(conn2, "mo_task_runs") == []      # nothing changed
    assert create_sql(conn2, "mo_task_runs")             # fresh PG: CREATE issued
    assert "id" in conn2.pg_columns["mo_task_runs"]


def test_existing_table_is_not_recreated_or_recreated_per_column(home, monkeypatch, capsys):
    """F13: the steady state issues no DDL and a bounded lock timeout.

    The old code ran ``CREATE TABLE IF NOT EXISTS`` plus one ``ADD COLUMN IF
    NOT EXISTS`` per column on every run; each took an ``ACCESS EXCLUSIVE``
    lock even when the column already existed.
    """
    make_db(home, task_rows=2)
    postgres = {}
    conn1 = FakeConn(pg_columns=postgres)
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert create_sql(conn1, "mo_task_runs")

    conn2 = FakeConn(pg_columns=postgres)
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    assert upsert_rows(conn2, "mo_task_runs") == []
    ddl = [norm_sql(sql) for sql, _p, _m in conn2.log
           if norm_sql(sql).startswith(("create table", "alter table"))]
    assert ddl == [], "an unchanged table must not be re-locked for DDL"
    assert re.search(r"set lock_timeout = '\d", all_sql(conn2)), \
        "DDL must run under a lock_timeout so readers are not queued behind it"


def test_watermarks_are_keyed_by_target(home, monkeypatch, capsys):
    """F1: pointing a mirrored home at a new Postgres re-copies everything."""
    make_db(home, task_rows=2)
    dsn_a = "postgresql://mirror@host-a.example.invalid:5432/db_a"
    dsn_b = "postgresql://mirror@host-b.example.invalid:5432/db_b"

    conn1 = FakeConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": dsn_a}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert len(upsert_rows(conn1, "mo_task_runs")) == 2

    conn_same = FakeConn()
    patch_seams(monkeypatch, conn=conn_same, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": dsn_a}))
    rc_same, text_same, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc_same == 0, text_same
    assert upsert_rows(conn_same, "mo_task_runs") == []

    conn_b = FakeConn()
    patch_seams(monkeypatch, conn=conn_b, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": dsn_b}))
    rc_b, text_b, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc_b == 0, text_b
    # A different target must not inherit the first target's watermark.
    assert len(upsert_rows(conn_b, "mo_task_runs")) == 2

    # F14: going back to the first target must *not* re-copy — mirroring to
    # db_b rewrote the state file and must not have erased db_a's watermark.
    conn_a2 = FakeConn()
    patch_seams(monkeypatch, conn=conn_a2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": dsn_a}))
    rc_a2, text_a2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc_a2 == 0, text_a2
    assert upsert_rows(conn_a2, "mo_task_runs") == [], \
        "the other target's watermark must survive"
    state = json.loads((Path(home) / "pg-mirror-state.json").read_text(encoding="utf-8"))
    assert set(state["targets"]) == {"host-a.example.invalid:5432/db_a",
                                     "host-b.example.invalid:5432/db_b"}


def test_integer_column_holding_text_falls_back_to_text(home, monkeypatch, capsys):
    """F3: llm_calls.run_id is declared INTEGER but carries the text run id."""
    make_db(home, task_runs=False, node_attempts=False)
    db = sqlite3.connect(str(Path(home) / "state.db"))
    db.execute(
        "CREATE TABLE llm_calls (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " run_id INTEGER, cost REAL)")
    db.execute("INSERT INTO llm_calls (run_id, cost) VALUES (?, ?)",
               ("pg-mirror-20261129", 0.25))
    db.commit()
    db.close()

    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke(["--tables", "llm_calls"], monkeypatch, capsys)
    assert rc == 0, text
    create = create_sql(conn, "mo_llm_calls")
    assert "run_id text" in create
    assert "run_id bigint" not in create
    assert "id bigint" in create                      # real integer stays numeric
    assert "pg-mirror-20261129" in flat_values(upsert_rows(conn, "mo_llm_calls"))


def test_null_only_column_widens_to_text_when_a_text_value_arrives(
        home, monkeypatch, capsys):
    """F3: a bigint inferred from NULL-only data must widen, not fail forever.

    A fresh home whose only ``llm_calls`` row has ``run_id NULL`` creates
    ``run_id bigint``. Once a text run id arrives, ``ADD COLUMN IF NOT EXISTS``
    cannot fix the type — the column has to be ALTERed, before that batch
    inserts, or every later run fails with InvalidTextRepresentation.
    """
    make_db(home, task_runs=False, node_attempts=False)
    db_path = Path(home) / "state.db"
    db = sqlite3.connect(str(db_path))
    db.execute(
        "CREATE TABLE llm_calls (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " run_id INTEGER, cost REAL)")
    db.execute("INSERT INTO llm_calls (run_id, cost) VALUES (NULL, 0.1)")
    db.commit()
    db.close()

    postgres = {}
    conn1 = FakeConn(pg_columns=postgres)
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "llm_calls"], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert postgres["mo_llm_calls"]["run_id"] == "bigint"

    db = sqlite3.connect(str(db_path))
    db.execute("INSERT INTO llm_calls (run_id, cost) VALUES (?, 0.2)",
               ("pg-mirror-20261129",))
    db.commit()
    db.close()

    conn2 = FakeConn(pg_columns=postgres)
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "llm_calls"], monkeypatch, capsys)
    assert rc2 == 0, text2

    assert postgres["mo_llm_calls"]["run_id"] == "text"
    normalized = [norm_sql(sql) for sql, _p, _m in conn2.log]
    alter_at = next(
        index for index, sql in enumerate(normalized)
        if sql.startswith("alter table mo_llm_calls alter column run_id type text"))
    insert_at = next(
        index for index, sql in enumerate(normalized) if sql.startswith("insert into"))
    assert alter_at < insert_at, "the column must widen before the batch inserts"
    # The widened column casts its parameters so an older integer run id still
    # inserts; ids stay numeric.
    insert_sql = normalized[insert_at]
    assert re.search(r"values \(%s::text, %s, %s::text, %s\)", insert_sql), insert_sql
    assert "pg-mirror-20261129" in flat_values(upsert_rows(conn2, "mo_llm_calls"))


def test_unchanged_incremental_run_does_not_scan_the_table(home, monkeypatch, capsys):
    """F16: type inference runs only when DDL needs a type."""
    make_db(home, task_rows=3)
    postgres = {}
    calls = []
    real = pg_mirror._storage_kinds

    def counting(*args, **kwargs):
        calls.append(args[1] if len(args) > 1 else None)
        return real(*args, **kwargs)

    monkeypatch.setattr(pg_mirror, "_storage_kinds", counting)
    conn1 = FakeConn(pg_columns=postgres)
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert "task_runs" in calls, "the first run must infer a type to create the table"

    calls.clear()
    conn2 = FakeConn(pg_columns=postgres)
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    assert calls == [], "an unchanged table must not be scanned for types"


def test_same_second_write_is_not_dropped(home, monkeypatch, capsys):
    """F2: rows at the watermark value are re-read, not silently skipped.

    Uses the real schema, where ``task_runs.updated_at`` is INTEGER unix
    seconds — the case that made a strict ``>`` watermark lose whole seconds.
    """
    db_path = _real_schema_db(home)          # r1 mirrored at updated_at = 300

    conn1 = FakeConn()
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 0, text1
    assert len(upsert_rows(conn1, "mo_task_runs")) == 1

    # Both actions land on the same unix second as the mirrored row.
    db = sqlite3.connect(str(db_path))
    db.execute(
        "INSERT INTO task_runs (id, task_class, recipe, workflow_version,"
        " kickoff_path, created_at, updated_at)"
        " VALUES ('r2','code_fix','code-fix','latest','kickoff-2.md',300,300)")
    db.execute("UPDATE task_runs SET status = 'published' WHERE id = 'r1'")
    db.commit()
    db.close()

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    rows = upsert_rows(conn2, "mo_task_runs")
    values = flat_values(rows)
    assert "r2" in values, "a row inserted in the watermark second must not be lost"
    assert "published" in values, "an in-place update in the watermark second must be re-sent"

    # ...and a run with nothing new still issues no upserts.
    conn3 = FakeConn()
    patch_seams(monkeypatch, conn=conn3, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc3, text3, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc3 == 0, text3
    assert upsert_rows(conn3, "mo_task_runs") == []


def test_failed_batch_keeps_earlier_batches_committed(home, monkeypatch, capsys):
    """F7: a late failure resumes from the last committed batch, not row 0."""
    make_db(home, node_attempts=False, task_rows=501)
    conn1 = FakeConn(fail_commits={1})       # second batch commit fails
    patch_seams(monkeypatch, conn=conn1, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc1, text1, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc1 == 1, text1

    conn2 = FakeConn()
    patch_seams(monkeypatch, conn=conn2, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc2, text2, _ = invoke(["--tables", "task_runs"], monkeypatch, capsys)
    assert rc2 == 0, text2
    resent = len(upsert_rows(conn2, "mo_task_runs"))
    assert 0 < resent < 501, resent           # not a full restart


def test_watch_retries_a_transient_connection_failure(home, monkeypatch, capsys):
    """F6: a watcher must not die when Postgres restarts mid-loop."""
    args = SimpleNamespace(json=False, dsn_env="MINI_ORK_PG_DSN", watch=1.0)
    attempts = []
    sleeps = []

    def _fake_mirror(*_a, **_k):
        attempts.append(1)
        if len(attempts) == 1:
            raise pg_mirror.MirrorConnectionError("connection refused")
        return {"home_id": "h", "tier": "simple", "postgres": "x/y", "tables": []}

    def _fake_sleep(_seconds):
        sleeps.append(1)
        if len(sleeps) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(pg_mirror, "mirror", _fake_mirror)
    monkeypatch.setattr(db_mirror_cmd.time, "sleep", _fake_sleep)
    rc = db_mirror_cmd._watch(args, home, "state.db", ["task_runs"], "h")
    assert rc == 0
    assert len(attempts) == 2, "the loop must retry after a connection failure"
    text = capsys.readouterr().err
    assert "retrying" in text and "connection refused" in text
    assert "Traceback" not in text


def test_watch_exits_2_on_a_configuration_error(home, monkeypatch):
    """F6: a misconfiguration will not fix itself, so the watcher exits 2."""
    args = SimpleNamespace(json=False, dsn_env="MINI_ORK_PG_DSN", watch=1.0)

    def _fake_mirror(*_a, **_k):
        raise pg_mirror.MirrorConfigError("MINI_ORK_PG_DSN is not set")

    monkeypatch.setattr(pg_mirror, "mirror", _fake_mirror)
    monkeypatch.setattr(db_mirror_cmd.time, "sleep",
                        lambda _s: pytest.fail("must not sleep on a config error"))
    assert db_mirror_cmd._watch(args, home, "state.db", ["task_runs"], "h") == 2


# ── real migration schema ──────────────────────────────────────────────────


def _real_schema_db(home) -> Path:
    """Build the schema from ``db/migrations`` and seed two real-shape rows."""
    db_path = Path(home) / "state.db"
    rc, _out, err = mig.init_db(db=str(db_path), root=str(REPO))
    assert rc == 0, err
    db = sqlite3.connect(str(db_path))
    db.execute(
        "INSERT INTO task_runs (id, task_class, recipe, workflow_version,"
        " kickoff_path, created_at, updated_at)"
        " VALUES ('r1','code_fix','code-fix','latest','kickoff.md',300,300)")
    db.execute(
        "INSERT INTO llm_calls (provider, model_id, tier, feature_name, run_id,"
        " status, cost_usd)"
        " VALUES ('anthropic','claude-test','default','reviewer',"
        "         'pg-mirror-20261129','success',0.1)")
    db.commit()
    db.close()
    return db_path


def test_real_migration_schema_types_and_keys(home, monkeypatch, capsys):
    """The DDL matches the real migrations, not the invented test fixtures."""
    _real_schema_db(home)
    conn = FakeConn()
    patch_seams(monkeypatch, conn=conn, vault=FakeVaultEnv({"MINI_ORK_PG_DSN": TEST_DSN}))
    rc, text, _ = invoke([], monkeypatch, capsys)
    assert rc == 0, text

    assert re.search(r"primary key \(_home_id, id\)", create_sql(conn, "mo_task_runs"))
    assert re.search(r"primary key \(_home_id, id\)", create_sql(conn, "mo_node_attempts"))
    assert re.search(r"primary key \(_home_id, result_id\)",
                     create_sql(conn, "mo_verifier_results"))
    assert re.search(r"primary key \(_home_id, id\)", create_sql(conn, "mo_llm_calls"))
    assert re.search(r"primary key \(_home_id, trace_id\)",
                     create_sql(conn, "mo_execution_traces"))

    # task_runs.updated_at is INTEGER unix seconds in the real schema.
    assert "updated_at bigint" in create_sql(conn, "mo_task_runs")
    # llm_calls.run_id is declared INTEGER but holds text in production.
    assert "run_id text" in create_sql(conn, "mo_llm_calls")
    assert "pg-mirror-20261129" in flat_values(upsert_rows(conn, "mo_llm_calls"))


# ── live Postgres (opt-in only) ────────────────────────────────────────────


@pytest.mark.skipif(not os.environ.get("MINI_ORK_TEST_PG_DSN"),
                    reason="set MINI_ORK_TEST_PG_DSN to run against a live Postgres")
def test_live_postgres_end_to_end(tmp_path, monkeypatch, capsys):
    import psycopg

    dsn = os.environ["MINI_ORK_TEST_PG_DSN"]
    home = tmp_path / "live-home"
    home.mkdir()
    make_db(home)
    # Unique per test run so a crashed earlier run cannot inflate the count.
    home_id = "live-" + tmp_path.name
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_DB", str(home / "state.db"))
    monkeypatch.setenv("MINI_ORK_PG_DSN", dsn)
    rc, text, _ = invoke(["--tables", "task_runs", "--home-id", home_id],
                         monkeypatch, capsys)
    assert rc == 0, text

    # The live test has to check Postgres, not just the exit code.
    with psycopg.connect(dsn) as pg:
        with pg.cursor() as cur:
            cur.execute(
                "select count(*), min(recipe) from mo_task_runs where _home_id = %s",
                (home_id,))
            count, recipe = cur.fetchone()
            assert count == 3, count
            assert recipe == "code-fix"
        pg.execute("delete from mo_task_runs where _home_id = %s", (home_id,))
