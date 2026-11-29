"""One-way, incremental mirror of a home's SQLite run state into Postgres.

The engine of ``mini-ork db-mirror``. SQLite (``<home>/state.db``) stays the
source of truth and is only *read*; Postgres receives a ``mo_``-prefixed copy
of each selected table, tagged with a per-home id so runs from many machines
land in one queryable place.

Design points that matter:

* **Schema mirror.** ``PRAGMA table_info`` gives the declared SQLite columns;
  the *actual* storage classes (``typeof``) decide the Postgres type: INTEGER
  maps to ``bigint`` (or ``double precision`` when the column really holds
  floats, or ``text`` when it holds text such as an id), REAL to
  ``double precision``, BLOB to ``bytea`` and everything else to ``text``.
  Each Postgres table carries ``_home_id text not null`` and a primary key
  ``(_home_id, <sqlite pk cols>)``. A table with no declared PK gets an extra
  ``_rowid bigint`` key column instead.
* **Schema converges from Postgres, lazily.** ``information_schema.columns``
  is read first: ``CREATE TABLE`` is issued only when the table is missing and
  ``ADD COLUMN`` only for columns Postgres lacks, so no ``ACCESS EXCLUSIVE``
  lock is taken for columns that already exist. DDL runs under a
  ``lock_timeout`` (``MO_MIRROR_LOCK_TIMEOUT``, default 5s): a busy dashboard
  reader makes the table fail for this run instead of queueing every new
  reader behind the mirror. Inference is lazy too — the ``typeof`` scan only
  runs when the DDL actually needs a type.
* **Types widen; a value is never dropped for being the wrong shape.** The
  live Postgres type plus the values *being written* decide: a ``bigint``
  column meeting a float widens to ``double precision``, anything else widens
  to ``text`` (``ALTER COLUMN ... TYPE ... USING``) before that batch inserts.
  A column created from NULL-only or empty data therefore still accepts a
  text id on a later run instead of failing every time.
* **Incremental, on a normalized key.** SQLite does not enforce column types,
  so a live ``updated_at`` can hold integers *and* text in one table and the
  two cannot be ordered against each other. The incremental query therefore
  selects and orders by one integer key computed in SQL —
  ``CASE typeof(updated_at) WHEN 'integer' THEN updated_at WHEN 'real' THEN
  CAST(updated_at AS INTEGER) WHEN 'text' THEN CAST(strftime('%s',
  updated_at) AS INTEGER) ELSE NULL END`` — and re-reads ``key >= watermark OR
  key IS NULL``. Rows whose key is NULL (unparseable text, SQL NULL) are
  re-sent every run and absorbed by the idempotent upsert, so they can never
  hide later rows; rows at the watermark are skipped when their content is
  unchanged, so same-second writes are still picked up. Other tables use the
  SQLite ``rowid``. Rows are upserted (``INSERT ... ON CONFLICT ... DO
  UPDATE``) in batches of 500, and the watermark advances after each batch
  commit rather than once per table.
* **Watermarks** live in ``<home>/pg-mirror-state.json`` (mode 0600, written
  atomically) keyed by home id *and* target (``host[:port]/dbname``), so
  pointing a home at a different Postgres starts a fresh full copy. The same
  file holds the home's own id: a random ``uuid4().hex[:16]`` generated on
  first use, never derived from the path or hostname.
* **Secrets.** The DSN never comes from argv: ``--dsn-env`` names an environment
  / vault key resolved through :func:`_vault_env`. It never appears in output,
  logs or raised errors — only host and database name are described.

The seams the tests drive are module-level so they can be replaced:
:func:`_connect`, :func:`_import_psycopg` and :func:`_vault_env`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from mini_ork.sqlite_read import connect_readonly

__all__ = [
    "BATCH_SIZE",
    "DEFAULT_TABLES",
    "MirrorConfigError",
    "MirrorConnectionError",
    "PsycopgMissingError",
    "default_home_id",
    "describe_dsn",
    "mirror",
    "plan",
]

#: The run-state tables mirrored when ``--tables`` is not given.
DEFAULT_TABLES = (
    "task_runs",
    "node_attempts",
    "verifier_results",
    "llm_calls",
    "execution_traces",
)

#: Rows per ``INSERT ... ON CONFLICT`` statement.
BATCH_SIZE = 500

#: Rows sampled for type inference in ``--dry-run`` (a preview, not a copy).
PLAN_SAMPLE_ROWS = 2000

#: Session ``lock_timeout`` for the mirror's DDL; override with the env var.
LOCK_TIMEOUT_ENV = "MO_MIRROR_LOCK_TIMEOUT"
DEFAULT_LOCK_TIMEOUT = "5s"
_LOCK_TIMEOUT_RE = re.compile(r"^\d{1,6}(ms|s)?$")

#: Postgres column-type families the widening rules reason about.
_TEXT_TYPES = frozenset({"text", "character varying", "character"})
_INT_TYPES = frozenset({"bigint", "integer", "smallint"})
_FLOAT_TYPES = frozenset({"double precision", "real"})
_BINARY_TYPES = frozenset({"bytea"})

STATE_FILENAME = "pg-mirror-state.json"
CONFIG_RELPATH = Path("config") / "pg-mirror.yaml"

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECURE_SSLMODES = ("sslmode=verify-full", "sslmode=require")


class MirrorConfigError(Exception):
    """A usage, configuration or connectivity problem (CLI exit code 2)."""


class MirrorConnectionError(MirrorConfigError):
    """A connection to the target failed; a watcher may retry this."""


class PsycopgMissingError(MirrorConfigError):
    """The psycopg driver is not installed."""


# ── seams (replaced by tests) ───────────────────────────────────────────────


def _vault_env():
    """Return the vault chain as a mapping with ``resolve``/``protection_gap``."""
    from mini_ork.dispatch.vault import vault_environment

    return vault_environment()


def _import_psycopg():
    """Import the optional driver; a seam so tests need not touch ``sys.modules``."""
    import psycopg

    return psycopg


def _connect(dsn):
    """Open a psycopg 3 connection to ``dsn``.

    Imported lazily so the module (and the whole CLI) works without the
    optional dependency installed. Any driver error is re-raised with the DSN
    scrubbed out of its message.
    """
    try:
        psycopg = _import_psycopg()
    except ImportError:
        raise PsycopgMissingError(
            "psycopg 3 is not installed; install mini-ork[postgres] "
            "(pip install 'mini-ork[postgres]')"
        ) from None
    try:
        return psycopg.connect(dsn)
    except Exception as exc:  # noqa: BLE001 - scrubbed and re-raised as config
        raise MirrorConnectionError(_scrub(_exc_text(exc), dsn)) from None


# ── DSN handling ────────────────────────────────────────────────────────────


def _exc_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _dsn_secrets(dsn: str) -> set[str]:
    """Every spelling of the credential in ``dsn`` that must never be printed."""
    secrets = {dsn}
    try:
        parts = urlsplit(dsn)
    except ValueError:
        parts = None
    if parts is not None and parts.password:
        secrets.add(parts.password)
    for match in re.finditer(r"(?i)password\s*=\s*'?([^'\s]+)'?", dsn):
        secrets.add(match.group(1))
    return {secret for secret in secrets if secret}


def _scrub(text: str, dsn: str) -> str:
    """Replace the DSN and its password with a marker."""
    for secret in sorted(_dsn_secrets(dsn), key=len, reverse=True):
        text = text.replace(secret, "<redacted>")
    return text


def _kv_value(dsn: str, key: str) -> str | None:
    match = re.search(rf"(?i)\b{re.escape(key)}\s*=\s*'?([^'\s]+)'?", dsn)
    return match.group(1) if match else None


def describe_dsn(dsn: str) -> str:
    """``host[:port]/dbname`` — the only part of a DSN that is ever printed."""
    try:
        parts = urlsplit(dsn)
    except ValueError:
        parts = None
    if parts is not None and parts.hostname:
        port = f":{parts.port}" if parts.port else ""
        dbname = (parts.path or "").lstrip("/") or _kv_value(dsn, "dbname") or "?"
        return f"{parts.hostname}{port}/{dbname}"
    host = _kv_value(dsn, "host") or "?"
    dbname = _kv_value(dsn, "dbname") or "?"
    return f"{host}/{dbname}"


def _path_home_id(home: str | os.PathLike) -> str:
    """The id the *previous* version derived: sha256 of the resolved path.

    Kept only to recognise a state file written by that version, so its id can
    be preserved as ``legacy_home_id`` rather than silently reused.
    """
    resolved = str(Path(home).resolve()).encode("utf-8")
    return hashlib.sha256(resolved).hexdigest()[:16]


def default_home_id(home: str | os.PathLike) -> str:
    """This home's id: its persisted random id, or a fresh one on first use.

    The id is ``uuid4().hex[:16]``, never derived from the path or hostname:
    two machines that both keep state under ``/home/dev/.mini-ork`` must not
    share one Postgres partition. A state file written by the previous version
    still carries its path-hash id; that is not reused (the mirror migrates it
    to a random id and keeps the old one as ``legacy_home_id``).
    """
    state = _load_raw_state(home)
    stored = state.get("home_id")
    if isinstance(stored, str) and stored and stored != _path_home_id(home):
        return stored
    return uuid.uuid4().hex[:16]


def _read_tier(home: str | os.PathLike) -> str:
    """``simple`` (default) or ``secure`` from ``<home>/config/pg-mirror.yaml``."""
    path = Path(home) / CONFIG_RELPATH
    if not path.is_file():
        return "simple"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise MirrorConfigError(f"cannot read mirror config {path}: {exc}") from None
    if not isinstance(data, dict):
        raise MirrorConfigError(f"mirror config {path} must be a mapping with a 'tier' key")
    tier = str(data.get("tier", "simple")).strip().lower()
    if tier not in ("simple", "secure"):
        raise MirrorConfigError(f"unknown mirror tier {tier!r} in {path}")
    return tier


def _has_secure_sslmode(dsn: str) -> bool:
    lowered = dsn.lower()
    return any(mode in lowered for mode in _SECURE_SSLMODES)


def _resolve_dsn(dsn_env: str, home: str | os.PathLike) -> tuple[str, str]:
    """Resolve the DSN through the vault chain, enforcing the selected tier."""
    tier = _read_tier(home)
    try:
        vault = _vault_env()
    except MirrorConfigError:
        raise
    except Exception as exc:  # noqa: BLE001 - a bad chain is a config problem
        raise MirrorConfigError(f"cannot load the vault chain: {_exc_text(exc)}") from None

    if tier == "secure":
        gap = vault.protection_gap()
        if gap is not None:
            raise MirrorConfigError(
                "secure tier requires a protected secret chain: " + str(gap)
            )

    dsn = vault.resolve(dsn_env)
    if not dsn:
        raise MirrorConfigError(
            f"{dsn_env} is not set; export it in the environment or resolve it "
            "through the vault"
        )
    if tier == "secure" and not _has_secure_sslmode(dsn):
        raise MirrorConfigError(
            "secure tier requires sslmode=verify-full or sslmode=require in the DSN"
        )
    return dsn, tier


# ── SQLite schema + row reading (read-only) ─────────────────────────────────


def _open_sqlite(db_path: str | os.PathLike):
    try:
        return connect_readonly(db_path)
    except FileNotFoundError:
        raise MirrorConfigError(f"SQLite database not found: {db_path}") from None


def _is_identifier(name: str) -> bool:
    return bool(_IDENT_RE.match(name or ""))


def _ident(name: str) -> str:
    """An SQL identifier: bare when simple, double-quoted otherwise."""
    if _is_identifier(name):
        return name
    return '"' + name.replace('"', '""') + '"'


def _q(name: str) -> str:
    """Quote a name for SQLite (always double quotes)."""
    return '"' + name.replace('"', '""') + '"'


def _resolve_pg_type(declared: str | None, storage: set[str]) -> str:
    """Postgres type from the declared SQLite type *and* the storage classes seen.

    The declared type alone is not trustworthy: real columns hold values that
    contradict it (``llm_calls.run_id`` is declared INTEGER but carries the
    text run id). When the observed storage classes cannot be represented by
    the declared type's Postgres twin, fall back to ``text``.
    """
    kind = (declared or "").strip().upper()
    kinds = {item for item in storage if item}
    if kind == "INTEGER":
        if kinds <= {"integer", "null"}:
            return "bigint"
        if kinds <= {"integer", "real", "null"}:
            return "double precision"
        return "text"
    if kind == "REAL":
        if kinds <= {"integer", "real", "null"}:
            return "double precision"
        return "text"
    if kind == "BLOB":
        if kinds <= {"blob", "null"}:
            return "bytea"
        return "text"
    return "text"


def _table_info(sqlite_conn, table: str) -> list[dict]:
    """Declared columns of ``table``: ``[{name, type, pk}]``; [] if absent."""
    rows = sqlite_conn.execute(f"pragma table_info({_q(table)})").fetchall()
    return [
        {"cid": row[0], "name": row[1], "type": row[2], "pk": row[5]}
        for row in rows
    ]


def _storage_kinds(
    sqlite_conn, table: str, names: list[str], *, limit: int | None = None
) -> list[set[str]]:
    """The SQLite storage classes actually present in each column.

    ``limit`` bounds the scan to that many rows (a sample). Types inferred
    from a sample are a starting point: a value the resulting type cannot
    take widens the column at insert time (see :func:`_widen_for_batch`).
    """
    if not names:
        return []
    typeof_cols = ", ".join(f"typeof({_q(name)})" for name in names)
    if limit is not None:
        sample_cols = ", ".join(
            f"typeof({_q(name)}) as c{index}" for index, name in enumerate(names))
        picked = ", ".join(f"c{index}" for index in range(len(names)))
        sql = (
            f"select distinct {picked} "
            f"from (select {sample_cols} from {_q(table)} limit {int(limit)})"
        )
    else:
        sql = f"select distinct {typeof_cols} from {_q(table)}"
    raw = sqlite_conn.execute(sql).fetchall()
    kinds: list[set[str]] = [set() for _ in names]
    for row in raw:
        for index, value in enumerate(row):
            if value is not None:
                kinds[index].add(value)
    return kinds


def _type_map(
    sqlite_conn, table: str, columns: list[dict], *, sample: int | None = None
) -> dict[str, str]:
    names = [col["name"] for col in columns]
    kinds = _storage_kinds(sqlite_conn, table, names, limit=sample)
    return {
        col["name"]: _resolve_pg_type(col["type"], kinds[index] if index < len(kinds) else set())
        for index, col in enumerate(columns)
    }


def _lock_timeout() -> str:
    """A validated Postgres timeout (``5s``, ``3000ms``) for the mirror's DDL."""
    raw = (os.environ.get(LOCK_TIMEOUT_ENV) or DEFAULT_LOCK_TIMEOUT).strip()
    if not _LOCK_TIMEOUT_RE.match(raw):
        raise MirrorConfigError(
            f"{LOCK_TIMEOUT_ENV} must be a Postgres timeout such as 5s or 3000ms; "
            f"got {raw!r}"
        )
    return raw


def _apply_lock_timeout(pg_conn, value: str) -> None:
    """Bound how long DDL waits for a lock, so readers are not queued behind it.

    ``SET`` takes no bind parameters, so the value is used as an already
    validated literal. A DDL statement that cannot get its lock within the
    timeout fails the table for this run (reported, retried next run) instead
    of blocking every new reader of the table behind an ``ACCESS EXCLUSIVE``
    request.
    """
    cursor = pg_conn.cursor()
    try:
        cursor.execute(f"set lock_timeout = '{value}'")
    finally:
        cursor.close()


def _pg_column_types(pg_conn, pg_table: str) -> dict[str, str] | None:
    """Live Postgres columns of ``pg_table`` (``{name: type}``); None if absent."""
    cursor = pg_conn.cursor()
    try:
        cursor.execute(
            "select column_name, data_type from information_schema.columns "
            "where table_schema = current_schema() and table_name = %s "
            "order by ordinal_position",
            (pg_table,),
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()
    if not rows:
        return None
    return {str(row[0]): str(row[1]).lower() for row in rows}


def _value_fits(pg_type: str, value) -> bool:
    """Whether ``value`` can be written to a ``pg_type`` column unsplit."""
    if value is None or pg_type in _TEXT_TYPES:
        return True
    if pg_type in _INT_TYPES:
        return isinstance(value, int)
    if pg_type in _FLOAT_TYPES:
        return isinstance(value, (int, float))
    if pg_type in _BINARY_TYPES:
        return isinstance(value, (bytes, bytearray, memoryview))
    return True


def _widen_type(pg_type: str, value) -> str:
    """The type a column must become to hold ``value`` without losing it."""
    if pg_type in _INT_TYPES and isinstance(value, float):
        return "double precision"
    return "text"


def _widen_for_batch(
    pg_types: dict[str, str], names: list[str], rows: list[tuple]
) -> list[str]:
    """Widen ``pg_types`` for values in ``rows`` it cannot hold; return the names.

    ``rows`` are the bound tuples being upserted (``_home_id`` first), so
    column ``names[i]`` is ``row[i + 1]``. This is the safety net behind a
    type inferred from NULL-only or empty data: the first batch that carries a
    text id widens the column *before* it is inserted.
    """
    widened: list[str] = []
    for index, name in enumerate(names):
        pg_type = pg_types.get(name)
        if pg_type is None or pg_type in _TEXT_TYPES:
            continue
        widened_here = False
        for row in rows:
            value = row[index + 1]
            if not _value_fits(pg_type, value):
                pg_type = _widen_type(pg_type, value)
                pg_types[name] = pg_type
                widened_here = True
                if pg_type in _TEXT_TYPES:
                    break        # text holds every remaining value
        if widened_here:
            widened.append(name)
    return widened


def _alter_type_sql(pg_table: str, name: str, pg_type: str) -> str:
    ident = _ident(name)
    return (
        f"alter table {pg_table} alter column {ident} "
        f"type {pg_type} using {ident}::{pg_type}"
    )


def _pk_columns(columns: list[dict]) -> list[str]:
    ordered = sorted((col for col in columns if col["pk"]), key=lambda col: col["pk"])
    return [col["name"] for col in ordered]


def _create_table_sql(
    pg_table: str,
    columns: list[dict],
    pk_cols: list[str],
    type_map: dict[str, str],
) -> str:
    defs = ["_home_id text not null"]
    for col in columns:
        defs.append(f"{_ident(col['name'])} {type_map[col['name']]}")
    if pk_cols:
        key = ["_home_id"] + [_ident(name) for name in pk_cols]
    else:
        defs.append("_rowid bigint")
        key = ["_home_id", "_rowid"]
    defs.append("primary key (" + ", ".join(key) + ")")
    return f"create table if not exists {pg_table} (" + ", ".join(defs) + ")"


def _key_token(values: tuple) -> str:
    """A JSON-safe, type-tagged token for a primary-key tuple."""
    parts: list[str] = []
    for value in values:
        if isinstance(value, (bytes, bytearray, memoryview)):
            parts.append("b:" + bytes(value).hex())
        elif isinstance(value, bool):
            parts.append("i:" + str(int(value)))
        elif isinstance(value, int):
            parts.append("i:" + str(value))
        elif isinstance(value, float):
            parts.append("r:" + repr(value))
        elif value is None:
            parts.append("n:")
        else:
            parts.append("s:" + str(value))
    return "\x1f".join(parts)


def _fingerprint(values: list) -> str:
    """Content hash used to tell an unchanged row from one updated in place."""
    return hashlib.sha256(repr(tuple(values)).encode("utf-8", "backslashreplace")).hexdigest()


def _updated_at_key_sql() -> str:
    """One integer watermark key from a mixed-kind ``updated_at`` column.

    SQLite sorts TEXT above INTEGER, so comparing raw values lets a text
    watermark hide every later integer row. Normalizing here — the same
    expression in the SELECT, WHERE and ORDER BY — makes the watermark a
    single comparable integer. Text SQLite cannot parse (and SQL NULL)
    becomes NULL; those rows are selected on every run instead of hidden.
    """
    col = _q("updated_at")
    return (
        f"case typeof({col}) "
        f"when 'integer' then {col} "
        f"when 'real' then cast({col} as integer) "
        f"when 'text' then cast(strftime('%s', {col}) as integer) "
        f"else null end"
    )


def _normalize_watermark(sqlite_conn, value):
    """Convert a stored watermark to the normalized integer key (or None).

    A state file written by the previous version can hold a text (or float)
    ``updated_at`` watermark; the same SQLite normalization the query uses
    converts it, so an old file continues instead of crashing. A text shape
    ``strftime`` cannot parse yields NULL: that table restarts from the
    beginning and re-sends everything once, which the upsert absorbs.
    """
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        row = sqlite_conn.execute(
            "select cast(strftime('%s', ?) as integer)", (value,)
        ).fetchone()
        return row[0] if row else None
    return None


def _iter_source_rows(
    sqlite_conn,
    table: str,
    names: list[str],
    pk_cols: list[str],
    *,
    use_rowid_key: bool,
    has_updated: bool,
    need_rowid: bool,
    watermark,
    sent_map: dict,
    home_id: str,
):
    """Stream ``(bound_params, key_token, fingerprint, watermark_key)``.

    Rows are read lazily from the SQLite cursor, so a large table is never
    materialised in memory. With ``updated_at`` the query re-reads the rows
    whose normalized key is ``>=`` the watermark *or* NULL (unparseable text,
    SQL NULL), ordered by that key; keys already sent at the watermark with an
    unchanged fingerprint are skipped, so a no-change run emits no upserts
    while a row updated in the same second is still picked up. The value bound
    for Postgres remains the original column value; only selection uses the
    normalized key.

    The cursor stays open across each Postgres batch commit and state fsync —
    that is what keeps the copy streaming without re-reading rows. In WAL mode
    it therefore pins a read snapshot (and holds back checkpoints) for the
    duration of this table's copy; an incremental run only re-reads rows at
    or after the watermark, so the window is the new rows, not the table.
    """
    selected = (["rowid"] if need_rowid else []) + [_q(name) for name in names]
    key_expr = _updated_at_key_sql() if has_updated else None
    if has_updated:
        selected.append(f"{key_expr} as _mirror_key")
    sql = f"select {', '.join(selected)} from {_q(table)}"
    params: list = []
    if watermark is not None:
        if has_updated:
            sql += f" where ({key_expr}) >= ? or ({key_expr}) is null"
        else:
            sql += " where rowid > ?"
        params.append(watermark)
    sql += f" order by ({key_expr})" if has_updated else " order by rowid"

    pk_indices = [names.index(name) for name in pk_cols]

    cursor = sqlite_conn.execute(sql, params)
    try:
        for raw_row in cursor:
            offset = 0
            rowid = None
            if need_rowid:
                rowid = raw_row[0]
                offset = 1
            values = list(raw_row[offset:offset + len(names)])
            candidate = raw_row[offset + len(names)] if has_updated else rowid
            if use_rowid_key:
                key_values: tuple = (rowid,)
            else:
                key_values = tuple(values[index] for index in pk_indices)
            token = _key_token(key_values)
            fingerprint = _fingerprint(values)
            if has_updated and sent_map.get(token) == fingerprint:
                continue
            bound: list = [home_id, *values]
            if use_rowid_key:
                bound.append(rowid)
            yield tuple(bound), token, fingerprint, candidate
    finally:
        cursor.close()


def _upsert_sql(
    pg_table: str,
    columns: list[str],
    conflict_cols: list[str],
    text_columns: set[str],
) -> str:
    """``INSERT ... ON CONFLICT``; text columns cast their parameter to ``text``.

    The cast is what makes a widened column usable: after ``run_id`` becomes
    ``text`` its older integer values are still read as ints from SQLite, and
    Postgres has no assignment cast from ``bigint`` to ``text`` — but an
    explicit ``$n::text`` does.
    """
    placeholders = ", ".join(
        "%s::text" if column in text_columns else "%s" for column in columns)
    idents = [_ident(column) for column in columns]
    conflicts = set(conflict_cols)
    updates = [ident for column, ident in zip(columns, idents)
               if column not in conflicts]
    action = (
        "do update set " + ", ".join(
            f"{ident} = excluded.{ident}" for ident in updates)
        if updates
        else "do nothing"
    )
    return (
        f"insert into {pg_table} ({', '.join(idents)}) "
        f"values ({placeholders}) on conflict "
        f"({', '.join(_ident(column) for column in conflict_cols)}) {action}"
    )


# ── watermark state ─────────────────────────────────────────────────────────


def _state_path(home: str | os.PathLike) -> Path:
    return Path(home) / STATE_FILENAME


def _load_raw_state(home: str | os.PathLike) -> dict:
    """The state file as a mapping (``{}`` when absent, unreadable or corrupt).

    A corrupt/unreadable watermark file costs one safe re-mirror; upserts are
    idempotent, and starting from scratch cannot lose data. Only well-shaped
    target entries are kept, so an old or hand-edited file can never crash a
    run; every target's watermarks survive, so alternating between two
    Postgres targets does not re-copy rows.
    """
    path = _state_path(home)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    targets = data.get("targets")
    clean: dict = {}
    if isinstance(targets, dict):
        for name, entry in targets.items():
            if isinstance(entry, dict) and isinstance(entry.get("tables"), dict):
                clean[str(name)] = {"tables": entry["tables"]}
    data["targets"] = clean
    return data


def _notify_legacy_home_id(legacy: str, home_id: str) -> None:
    """One line: the path-hash id was retired, and old rows are not rewritten."""
    sys.stderr.write(
        f"mini-ork db-mirror: home id {home_id} replaces the path-derived "
        f"{legacy}; rows mirrored under it are not rewritten\n"
    )


def _resolve_home_id(
    home: str | os.PathLike, requested: str
) -> tuple[str, dict, bool]:
    """Resolve the id this run mirrors under; persist it only when allowed.

    Returns ``(home_id, state, persist)``. ``state`` keeps every target's
    watermarks (so alternating between two Postgres targets does not re-copy).
    ``persist`` is False for an explicit ``--home-id`` on a home that already
    has an id: the override is used for this run, but the stored id and the
    watermarks recorded under it are left untouched.
    """
    state = _load_raw_state(home)
    stored = state.get("home_id")
    legacy_path_id = _path_home_id(home)
    requested = requested or ""

    if not isinstance(stored, str) or not stored:
        # First id for this home: whatever the caller supplied is persisted.
        home_id = requested or uuid.uuid4().hex[:16]
        state["home_id"] = home_id
        return home_id, state, True

    if stored == legacy_path_id:
        # Written by the previous version, which derived the id from the path.
        # Keep it as legacy_home_id (rows already mirrored under it stay put)
        # and take a new random id from here on.
        if requested and requested != stored:
            home_id = requested
        else:
            home_id = uuid.uuid4().hex[:16]
        state["legacy_home_id"] = stored
        state["home_id"] = home_id
        _notify_legacy_home_id(stored, home_id)
        return home_id, state, True

    if requested and requested != stored:
        # An explicit override: mirror into that id's partition from scratch
        # (its watermarks are unknown), and do not persist anything, so the
        # stored id and its watermarks survive.
        return requested, {"home_id": stored, "targets": {}}, False

    return stored, state, True


def _write_state(home: str | os.PathLike, state: dict) -> None:
    path = _state_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))


# ── dry-run planning ────────────────────────────────────────────────────────


def plan(db_path: str | os.PathLike, tables: list[str]) -> list[dict]:
    """Describe the DDL and row counts for ``tables`` without connecting.

    Types are inferred from a bounded sample of each table, not the whole
    table: this is a preview, and a real mirror widens a column at insert
    time if the sample missed a value it cannot hold.
    """
    sqlite_conn = _open_sqlite(db_path)
    try:
        results = []
        for table in tables:
            columns = _table_info(sqlite_conn, table)
            if not columns:
                results.append({"table": table, "status": "missing", "rows": 0, "ddl": None})
                continue
            count = sqlite_conn.execute(f"select count(*) from {_q(table)}").fetchone()[0]
            type_map = _type_map(
                sqlite_conn, table, columns, sample=PLAN_SAMPLE_ROWS)
            results.append({
                "table": table,
                "status": "planned",
                "rows": int(count),
                "ddl": _create_table_sql(
                    "mo_" + table, columns, _pk_columns(columns), type_map),
            })
        return results
    finally:
        sqlite_conn.close()


# ── the mirror ──────────────────────────────────────────────────────────────


def _sync_schema(
    pg_conn,
    cursor,
    sqlite_conn,
    table: str,
    pg_table: str,
    columns: list[dict],
    pk_cols: list[str],
    known_columns: list[str] | None = None,
) -> dict[str, str]:
    """Converge ``pg_table`` to the live SQLite schema; return its column types.

    The decision comes from Postgres: ``CREATE TABLE`` only when the table is
    absent, ``ADD COLUMN`` only for the columns it lacks. An existing column
    is left alone — re-issuing the DDL every run took an ``ACCESS EXCLUSIVE``
    lock per column and queued every reader behind it. The SQLite ``typeof``
    scan runs only when a type is actually needed (table or column missing),
    so an unchanged incremental run never scans the table.

    When the catalog cannot report the table (``information_schema`` came back
    empty — a driver or replica that hides it), the last column set this home
    recorded in local state stands in for "what Postgres already has", so a
    column that appeared later still gets its ``ADD COLUMN`` instead of a
    bare, already-satisfied ``CREATE TABLE``.
    """
    existing = _pg_column_types(pg_conn, pg_table)
    if existing is None:
        type_map = _type_map(sqlite_conn, table, columns)
        cursor.execute(_create_table_sql(pg_table, columns, pk_cols, type_map))
        existing = _pg_column_types(pg_conn, pg_table)
        if existing is not None:
            known = set(existing)
        elif isinstance(known_columns, (list, tuple)):
            # The catalog is still silent (a fake driver, a lagging replica):
            # fall back to what this home last recorded, so a column that
            # appeared later is still altered in.
            existing = dict(type_map)
            known = set(known_columns)
        else:
            existing = dict(type_map)
            known = set(existing)
    else:
        known = set(existing)
    missing = [col for col in columns if col["name"] not in known]
    if missing:
        type_map = _type_map(sqlite_conn, table, missing)
        for col in missing:
            cursor.execute(
                f"alter table {pg_table} add column if not exists "
                f"{_ident(col['name'])} {type_map[col['name']]}"
            )
            existing[col["name"]] = type_map[col["name"]]
    return existing


def _sync_table(
    sqlite_conn,
    pg_conn,
    table: str,
    home_id: str,
    state: dict,
    target: str,
    home: str | os.PathLike,
    lock_timeout: str,
    *,
    persist_state: bool = True,
) -> dict:
    columns = _table_info(sqlite_conn, table)
    if not columns:
        return {"table": table, "status": "missing", "rows": 0}

    # Per table: a failed commit may have rolled the session's SET back.
    _apply_lock_timeout(pg_conn, lock_timeout)

    names = [col["name"] for col in columns]
    pk_cols = _pk_columns(columns)
    use_rowid_key = not pk_cols
    has_updated = "updated_at" in names
    need_rowid = use_rowid_key or not has_updated
    pg_table = "mo_" + table

    tables_state = state["targets"][target]["tables"]
    previous = tables_state.get(table)
    if not isinstance(previous, dict):
        previous = {}
    watermark = previous.get("watermark")
    if has_updated and watermark is not None:
        # An old state file can hold a text/float watermark; convert it with
        # the query's normalization before it is compared as an integer.
        watermark = _normalize_watermark(sqlite_conn, watermark)
    sent_map = previous.get("sent_at_watermark")
    if not isinstance(sent_map, dict):
        sent_map = {}

    insert_cols = ["_home_id", *names]
    conflict_cols = ["_home_id"]
    if use_rowid_key:
        insert_cols.append("_rowid")
        conflict_cols.append("_rowid")
    else:
        conflict_cols.extend(pk_cols)

    cursor = pg_conn.cursor()
    total = 0
    new_watermark = watermark
    committed = False
    batch: list[tuple] = []

    def flush() -> None:
        nonlocal total, new_watermark, sent_map, committed, upsert
        if not batch and committed:
            return
        if batch:
            rows = [item[0] for item in batch]
            widened = _widen_for_batch(pg_types, names, rows)
            for name in widened:
                cursor.execute(_alter_type_sql(pg_table, name, pg_types[name]))
            if widened:
                upsert = _upsert_sql(
                    pg_table, insert_cols, conflict_cols, _text_columns())
            cursor.executemany(upsert, rows)
            total += len(batch)
        pg_conn.commit()
        committed = True
        candidates = [item[3] for item in batch if item[3] is not None]
        if candidates:
            batch_max = max(candidates)
            if new_watermark is None or batch_max > new_watermark:
                new_watermark = batch_max
                sent_map = {
                    item[1]: item[2] for item in batch if item[3] == new_watermark
                }
            elif batch_max == new_watermark:
                for item in batch:
                    if item[3] == new_watermark:
                        sent_map[item[1]] = item[2]
        tables_state[table] = {
            "watermark": new_watermark,
            "watermark_column": "updated_at" if has_updated else "rowid",
            "columns": names,
            "postgres_table": pg_table,
            "sent_at_watermark": dict(sorted(sent_map.items())),
        }
        # Advance the durable watermark only after this batch committed.
        if persist_state:
            _write_state(home, state)
        batch.clear()

    try:
        # Types come from the live Postgres table, not from local state:
        # another home may have created or widened a column since the last run.
        pg_types = _sync_schema(
            pg_conn, cursor, sqlite_conn, table, pg_table, columns, pk_cols,
            known_columns=previous.get("columns"))

        def _text_columns() -> set[str]:
            return {name for name in insert_cols
                    if pg_types.get(name) in _TEXT_TYPES}

        upsert = _upsert_sql(pg_table, insert_cols, conflict_cols, _text_columns())

        for item in _iter_source_rows(
            sqlite_conn, table, names, pk_cols,
            use_rowid_key=use_rowid_key, has_updated=has_updated,
            need_rowid=need_rowid, watermark=watermark,
            sent_map=sent_map, home_id=home_id,
        ):
            batch.append(item)
            if len(batch) >= BATCH_SIZE:
                flush()
        if batch or not committed:
            flush()
    except Exception:
        pg_conn.rollback()
        raise
    finally:
        cursor.close()

    return {"table": table, "status": "ok", "rows": total}


def mirror(
    db_path: str | os.PathLike,
    tables: list[str],
    home_id: str,
    dsn_env: str,
    home: str | os.PathLike,
) -> dict:
    """Mirror ``tables`` from SQLite at ``db_path`` into Postgres.

    Returns a report ``{home_id, tier, postgres, tables: [...]}``. Raises
    :class:`MirrorConfigError` for a missing DSN, an unprotected secure tier,
    a missing driver or a connection failure. A table that fails to copy is
    reported with ``status: "failed"``; the rest still mirror.
    """
    dsn, tier = _resolve_dsn(dsn_env, home)
    lock_timeout = _lock_timeout()   # validate before touching any table
    target = describe_dsn(dsn)
    home_id, state, persist_state = _resolve_home_id(home, home_id)
    targets = state.get("targets")
    if not isinstance(targets, dict):
        targets = {}
        state["targets"] = targets
    targets.setdefault(target, {"tables": {}})

    sqlite_conn = _open_sqlite(db_path)
    try:
        try:
            pg_conn = _connect(dsn)
        except MirrorConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 - scrubbed into a config error
            raise MirrorConnectionError(_scrub(_exc_text(exc), dsn)) from None

        results: list[dict] = []
        try:
            for table in tables:
                try:
                    results.append(_sync_table(
                        sqlite_conn, pg_conn, table, home_id, state, target,
                        home, lock_timeout, persist_state=persist_state))
                except MirrorConfigError as exc:
                    results.append({
                        "table": table, "status": "failed", "rows": 0,
                        "error": _scrub(str(exc), dsn),
                    })
                except Exception as exc:  # noqa: BLE001 - recorded per table
                    results.append({
                        "table": table, "status": "failed", "rows": 0,
                        "error": _scrub(_exc_text(exc), dsn),
                    })
        finally:
            pg_conn.close()
    finally:
        sqlite_conn.close()

    if persist_state:
        _write_state(home, state)
    return {
        "home_id": home_id,
        "tier": tier,
        "postgres": describe_dsn(dsn),
        "tables": results,
    }
