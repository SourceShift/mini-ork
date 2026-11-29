# Postgres mirror of run state (`mini-ork db-mirror`)

`mini-ork db-mirror` copies a home's SQLite run state into Postgres so a team
can query every member's runs and the team server from one place. It is
**one-way and incremental**: SQLite stays the source of truth and is only
read; the engine is untouched.

```
SQLite <home>/state.db ──read-only──▶ mini-ork db-mirror ──upsert──▶ Postgres mo_* tables
```

## Setup — simple tier (one laptop)

The simple tier needs no server, daemon or config file: the DSN comes from the
environment or the vault's env/file backends.

```bash
pip install 'mini-ork[postgres]'          # psycopg 3, the only extra needed
export MINI_ORK_PG_DSN='postgresql://mirror@localhost:5432/teamdb'
mini-ork db-mirror --dry-run              # prints planned DDL + row counts, connects to nothing
mini-ork db-mirror                        # mirrors the five default tables
```

A missing `MINI_ORK_PG_DSN` exits 2 naming the variable — never an empty
connection string. If the psycopg driver is absent the command exits 2 with
`install mini-ork[postgres]`.

## Setup — secure tier (shared or audited)

Copy `config/pg-mirror.example.yaml` to `<home>/config/pg-mirror.yaml` and set
`tier: secure`. The secure tier fails closed unless both hold:

1. The **vault chain is protected** — `protection_gap()` is `None`, i.e. a
   `sops`, `command` or `openbao` backend is configured (see
   `config/vault.example.yaml`). An env/file-only chain is refused.
2. The **DSN forces TLS** — it contains `sslmode=verify-full` (recommended) or
   `sslmode=require`.

The DSN is resolved through `mini_ork.dispatch.vault.vault_environment()`
under the key named by `--dsn-env` (default `MINI_ORK_PG_DSN`). It is never
passed on argv and never appears in output, logs or errors: the command prints
only host and database name.

## Tables and keys

Each SQLite table becomes a `mo_`-prefixed Postgres table with an extra
`_home_id text not null` column. The primary key is `(_home_id, <sqlite pk>)`;
a table with no declared PK gets `_rowid bigint` and key
`(_home_id, _rowid)`.

| SQLite table | Postgres table | Key |
|---|---|---|
| `task_runs` | `mo_task_runs` | `(_home_id, id)` |
| `node_attempts` | `mo_node_attempts` | `(_home_id, id)` |
| `verifier_results` | `mo_verifier_results` | `(_home_id, result_id)` |
| `llm_calls` | `mo_llm_calls` | `(_home_id, id)` |
| `execution_traces` | `mo_execution_traces` | `(_home_id, trace_id)` |

Column types follow the declared SQLite type *and* the values the column
actually holds: INTEGER → `bigint`, REAL → `double precision`, BLOB → `bytea`,
everything else → `text`. When the stored values contradict the declaration
the column falls back to `text` — `llm_calls.run_id` is declared INTEGER but
holds the text run id, so it mirrors as `text` rather than failing every run.
A float really stored in an INTEGER column becomes `double precision`.

Types also **widen at insert time**, because a type inferred once can be
wrong: a fresh home whose only `llm_calls` row has `run_id NULL` created
`run_id bigint`, and `ADD COLUMN IF NOT EXISTS` cannot change that. When a
batch carries a value the existing column cannot hold, the mirror issues
`ALTER TABLE ... ALTER COLUMN <c> TYPE text USING <c>::text` (or
`double precision` for a float in an integer column) *before* inserting, then
casts that column's parameters with `%s::text` so older integer values still
go in. A shared database therefore converges on the type its values need,
no matter which home created the column first.

The DDL is derived from Postgres and the live SQLite schema, never from this
home's local state file: `information_schema.columns` is read first, a
`CREATE TABLE` is issued only when the table is missing, and
`ALTER TABLE ... ADD COLUMN IF NOT EXISTS` only for columns Postgres lacks.
An existing table is not re-locked: re-issuing one `ADD COLUMN` per column
per run took an `ACCESS EXCLUSIVE` lock each time and queued readers behind
the mirror. DDL runs under `lock_timeout` (default `5s`, override with
`MO_MIRROR_LOCK_TIMEOUT`), so a busy dashboard reader makes that table fail
for this run (reported, retried next run) instead of blocking new readers.

Type inference scans a table only when a type is actually needed — the first
time a table is created, or when a column is added. An unchanged incremental
run never scans the data; it reads the types from Postgres. `--dry-run`
previews the DDL from a bounded sample (the first 2,000 rows per table)
instead of scanning a large table; a real run's insert-time widening corrects
a type the sample got wrong.

The default set is those five tables; `--tables a,b,c` narrows or extends it.
A table missing from the SQLite database is skipped with a warning.

## Querying across homes

`_home_id` is `--home-id`, or by default the sha256 of the resolved home path
truncated to 16 hex — so two machines never collide.

```sql
-- One team dashboard row per home.
SELECT _home_id,
       count(*)               AS runs,
       sum(cost_usd)          AS spend,
       max(updated_at)        AS last_seen
FROM mo_task_runs
GROUP BY _home_id
ORDER BY last_seen DESC;

-- Join attempts to their run, across every machine that mirrored.
SELECT r._home_id, r.id AS run_id, r.recipe, a.node_id, a.attempt_no
FROM mo_task_runs AS r
JOIN mo_node_attempts AS a
  ON a._home_id = r._home_id AND a.run_id = r.id
WHERE r.status = 'failed'
ORDER BY r.updated_at DESC;

-- Compare the same run's cost recorded on two homes (cross-home join).
SELECT a._home_id AS home_a, b._home_id AS home_b,
       a.id, a.cost_usd AS cost_a, b.cost_usd AS cost_b
FROM mo_task_runs AS a
JOIN mo_task_runs AS b
  ON b.id = a.id AND b._home_id <> a._home_id
WHERE a.recipe = 'code-fix';
```

## Scheduling (cron or automations)

The mirror is safe to re-run: upserts are idempotent and watermarks only
advance after each 500-row batch commits. Watermarks are keyed by home id
**and** target (`host[:port]/dbname`), so pointing the same home at a
different Postgres (laptop → team server) starts a fresh full copy there
instead of trusting watermarks that described another database. The state
file keeps every target's watermarks; a run updates only the target it
mirrors to, so alternating between two databases does not re-copy rows. A
cron entry is enough:

```cron
*/15 * * * *  cd /path/to/repo && MINI_ORK_HOME=$HOME/.mini-ork /usr/bin/mini-ork db-mirror >>$HOME/.mini-ork/db-mirror.log 2>&1
```

Long-running hosts can use `--watch 60` instead. A watcher treats a transient
connection failure (Postgres restarting, network blip) as retryable: it logs
the failure and tries again on the next tick, and only exits 2 for a
configuration error that will not fix itself (missing DSN, missing driver,
unprotected secure tier). A `mini-ork automations` entry may call
`db-mirror` on the same schedule; the exit code is the contract:

* `0` — every table mirrored (a missing table is a warning, not a failure)
* `1` — at least one table failed; the others still mirrored
* `2` — usage, configuration, missing driver or connection error

`--json` emits the per-table report for a scheduler to parse.

## Tiers

| | simple | secure |
|---|---|---|
| Config | none (default) | `<home>/config/pg-mirror.yaml`, `tier: secure` |
| Secret source | env or vault env/file backend | vault chain with a protected backend |
| TLS | whatever the DSN says | `sslmode=verify-full` or `require`, enforced |

One config file chooses the tier; call sites do not change.

## What the mirror is not

* **Not a write path.** SQLite is authoritative. Postgres receives copies; no
  engine code reads from it.
* **Not a migration.** It does not replace the run store. For that, see
  `docs/plans/2026-11-29-postgres-run-store.md`.
* **Not real-time, and only partly update-aware.** It is a scheduled pull.
  `task_runs.updated_at` is the only updated-at column among the default
  tables; the mirror re-reads `>=` that watermark and skips rows whose content
  is unchanged, so a row written in the same second as the previous run is
  still picked up on the next run. The other four default tables
  (`node_attempts`, `verifier_results`, `llm_calls`, `execution_traces`) have
  no `updated_at`, so they use a SQLite `rowid` watermark and are
  insert-only: an UPDATE to an already-mirrored row is not seen. In
  particular, later `verifier_results` annotations (`is_false_positive`,
  `is_false_negative`, `annotated_at`, …) and the reward/status columns
  written back to `execution_traces` stay at their first-seen values.
* **Not deletion-aware.** Deleted SQLite rows are not removed from Postgres;
  the mirror only inserts and updates.
* **Not a schema authority.** Postgres columns are a union of the SQLite
  columns the mirroring homes have seen.
