# Plan — Postgres as the primary run store

Status: proposed (2026-11-29). Phase 0 ships with this change.

mini-ork keeps its run state in SQLite at `<home>/state.db`. That is the right
default for one laptop: zero setup, a single file, WAL-backed concurrent
readers. It is the wrong shape for a team that wants one queryable history
across many machines and a shared server. This is the honest plan for moving
the *primary* store to Postgres, and the reasoning for why the first shipped
step is a **mirror**, not a rewrite.

## 1. Measured coupling

Replacing the store is an epic because the SQLite surface is not behind one
module. Measured on this tree with plain `grep`:

| What | Count | Command |
|---|---:|---|
| Modules importing `sqlite3` | **182** | `grep -rlF 'import sqlite3' mini_ork \| wc -l` |
| Raw `.execute(` call sites | **1,299** | `grep -rnF '.execute(' mini_ork \| wc -l` |
| `.executemany(` call sites | **8** | `grep -rnF '.executemany(' mini_ork \| wc -l` |

The kickoff estimated "about 1,200" `execute` sites; the measured number is
**1,299** across **182** modules (1,290 before the mirror, plus the nine this
change adds). That is 182 places that would each need a connection and a
dialect that Postgres accepts before SQLite could be removed from the hot
path.

The SQLite-specific SQL that has no direct Postgres equivalent:

| Pattern | Occurrences | Replacement |
|---|---:|---|
| `PRAGMA ...` | **302** | connection options / `pg_catalog` queries |
| `rowid` | **80** | an explicit synthetic key column (`_rowid`) |
| `INSERT OR REPLACE` | **20** | `INSERT ... ON CONFLICT ... DO UPDATE` |
| `json_extract(...)` | **9** | `->` / `->>` operators or `jsonb_extract_path_text` |
| `datetime(...)` | **11** | `now()`, `to_timestamp`, `interval` arithmetic |

## 2. Phase 0 — the mirror (this change)

`mini-ork db-mirror` copies the run-state tables one way into Postgres. It
buys the team the immediate win — dashboards, BI, eval-report-style SQL across
homes — with **zero engine changes**: SQLite stays authoritative, the mirror
only reads it, and no caller changes a line.

It also de-risks the migration by proving the schema mapping (INTEGER →
`bigint`, REAL → `double precision`, BLOB → `bytea`), the home-tagging scheme
(`_home_id`), composite keys, and the upsert shape against a real Postgres
while the engine keeps running on SQLite.

Phase 0 explicitly does **not** make Postgres a write path.

## 3. Strangler-fig, by table family

The migration proceeds table family by table family, never as a flag day.
Each family gets a **store port** (an interface with a SQLite adapter and a
Postgres adapter) and moves behind `mini_ork/stores/policy_store.py`, which
already selects the backend (`MO_STORE_BACKEND`) and is the one place callers
ask "which store is live?".

Families, in dependency order:

1. **run + node history** — `task_runs`, `node_attempts`, `execution_traces`.
   Read-mostly, append-heavy; the best first cut because the mirror already
   proves the schema.
2. **verification** — `verifier_results`, verdict ledger, audit chains. Needs
   the hash-chain and append-only semantics preserved.
3. **cost + learning** — `llm_calls`, GRPO writeback, checkpoints. Highest
   write rate; move last.

For each family: introduce the port while the SQLite adapter still backs it,
add the Postgres adapter, run both behind a shadow-read parity check, then flip
`MO_STORE_BACKEND` for that family. Callers never import `sqlite3` for a
migrated family again.

## 4. SQLite-specific SQL to replace

* **`PRAGMA` (302)** — `table_info`, `journal_mode`, `busy_timeout`,
  `foreign_keys`, `user_version`. In Postgres these become `pg_catalog`
  queries, connection options (`statement_timeout`,
  `idle_in_transaction_session_timeout`) and real `FOREIGN KEY` constraints.
* **`rowid` (80)** — SQLite gives every row an implicit integer id. Postgres
  has none, so the mirror's `_rowid bigint` becomes a `GENERATED ALWAYS AS
  IDENTITY` column on tables that lacked an explicit key.
* **`INSERT OR REPLACE` (20)** — it deletes and re-inserts, which resets
  identity and fires delete triggers. Replace with
  `INSERT ... ON CONFLICT (...) DO UPDATE SET ...` (the mirror's shape).
* **JSON functions (9)** — `json_extract(x, '$.k')` becomes `x -> 'k'` /
  `x ->> 'k'`; store as `jsonb` so indexes are possible.
* **`datetime(...)` (11)** — SQLite stores ISO strings; Postgres uses
  `timestamptz`. This is the migration with the most subtle tests: text
  comparison of ISO-8601 is order-correct only for a fixed format and UTC.
  Ports must return timezone-aware values.

## 5. Migrations parity

SQLite migration history lives in `mini_ork/stores/migrate.py` and the
`db/migrations/` scripts, keyed by `PRAGMA user_version`. Postgres needs the
same ordered, idempotent migration set applied with the same version counter
(e.g. a `schema_migrations` table). Rules:

* Every SQLite migration gets a Postgres twin; the version numbers must match.
* A migration is applied transactionally; no partially applied version.
* `mini-ork doctor` gains a check that the two histories agree.
* The mirror's DDL is re-derivable, so it does not depend on the migration
  files — it reads the live SQLite schema and the live Postgres catalog each
  run, issuing only the statements the target lacks.

## 6. WAL semantics vs MVCC

SQLite's WAL mode gives one writer and many readers: readers see a consistent
snapshot while the writer appends to the WAL. Postgres MVCC gives concurrent
writers with snapshot isolation per transaction. The differences a port must
respect:

* **Read-your-writes.** Inside a SQLite transaction a reader sees its own
  writes; under Postgres `READ COMMITTED` it also does, but a *second*
  connection does not until commit. Code that opens a second connection mid
  transaction would change behaviour.
* **Locking.** SQLite serialises writers with `busy_timeout`; Postgres blocks
  or errors per `lock_timeout`. Long interactive transactions must be avoided.
* **Snapshot boundaries.** The mirror issues one `SELECT` per table and
  streams it, so each table is read consistently, but there is **no** shared
  read transaction across tables: a run can see table A from before and table
  B from after a concurrent write. Writes go to Postgres in short committed
  batches, but the streaming SQLite cursor stays open across those commits
  and the per-batch state fsync — the copy is streamed, not buffered. In WAL
  mode that pins the read snapshot (and holds back checkpoints) for the
  table's copy: an incremental run only re-reads rows at or after the
  watermark, so the window is the new rows; a first full copy holds it for
  the whole table. Paging the source query is the port's job.

## 7. Parity test strategy

A **parity suite** runs the same operation against both backends and asserts
identical observable results:

* A parameterised fixture creates the same tables in a temp SQLite DB and a
  Postgres schema (or a throwaway database).
* Each port operation is executed twice — once per adapter — and the
  normalised result sets are compared. Rows are sorted by primary key; values
  are normalised (floats with a tolerance, timestamps to UTC, bytes as hex).
* The suite is skipped without `MINI_ORK_TEST_PG_DSN`, exactly like the mirror
  live test, so the laptop default stays zero-setup.
* A **shadow mode** runs the Postgres adapter alongside the SQLite one on
  real runs and reports divergence without failing the run, until a family's
  parity is clean.

## 8. Milestones and exit criteria

**Phase 0 — mirror (shipped).**
Exit criteria: `mini-ork db-mirror` mirrors the five run-state tables with
`_home_id` and composite keys, is idempotent across runs, passes its unit
suite and `make lint`, and requires no engine change.

**Phase 1 — store ports + parity harness.**
Exit criteria: `policy_store` exposes a port per family with SQLite and
Postgres adapters; the parity suite covers all five run-state tables and is
green in CI against a Postgres service container.

*Status (2026-11-30): the run-history read port shipped — `RunHistory` in
`mini_ork/stores/run_history.py` with `SqliteRunHistory` and
`PostgresRunHistory`, `policy_store.run_history_store()` for backend selection,
and `mini-ork db-parity` (exit 0 clean, 1 divergence, 2 config/connection,
3 empty mirror). It is read-only; no caller is migrated and writes stay on
SQLite. Live-Postgres tests are skipif-gated on `MINI_ORK_TEST_PG_DSN`. Still
open: running the parity suite in CI against a Postgres service container, and
the remaining table families.*

**Phase 2 — run/node history on Postgres (opt-in).**
Exit criteria: `MO_STORE_BACKEND=postgres` runs `code-fix` end to end on
Postgres; shadow-read parity shows zero divergence over a week; SQLite remains
the default and the fallback.

**Phase 3 — verification + cost/learning families.**
Exit criteria: ledger hash chains verify identically on both backends; GRPO
writeback parity is clean; migrations parity check in `mini-ork doctor` passes.

**Phase 4 — Postgres primary, SQLite export.**
Exit criteria: fresh installs default to Postgres; a one-shot `state.db`
export keeps the laptop tier working; removal of the SQLite write path is
tracked as a separate change with its own parity gate.

The mirror is Phase 0 and stays useful after the migration: it is the
read-only bridge for teams that run a mix of SQLite homes and a Postgres
primary.
