# Run-history read port and `mini-ork db-parity`

Phase 1 of the Postgres move (`docs/plans/2026-11-29-postgres-run-store.md`)
ships one **read port** over run history, with a SQLite adapter and a
Postgres adapter, plus `mini-ork db-parity` to prove the two agree.

```
mini_ork.stores.run_history.RunHistory
        ├── SqliteRunHistory(db_path)      ──read-only──▶ <home>/state.db
        └── PostgresRunHistory(conn, id)   ──read-only──▶ mo_* tables (one _home_id)
```

This change ships the **read side only**. No caller is migrated and no write
path moves: SQLite stays authoritative, and `policy_store.assert_sqlite()`
keeps its current behaviour.

## The port

`RunHistory` is a `typing.Protocol`. Every method returns plain `dict` rows
keyed by column name; a missing table answers empty rather than raising.

| Method | Rows and order |
|---|---|
| `get_run(run_id)` | the `task_runs` row, or `None` |
| `list_runs(limit=50, *, status=None, recipe=None)` | newest first by the normalized `updated_at` key, ties by `id` ascending, NULL key last |
| `node_attempts(run_id)` | by `(started_at, id)` |
| `verifier_results(run_id)` | by `(created_at, result_id)` |
| `llm_calls(run_id)` | by `id` |
| `execution_traces(run_id)` | by `(created_at, trace_id)` |
| `run_cost(run_id)` | `{"llm_calls", "cost_usd", "input_tokens", "output_tokens"}`, zero-summed when empty |

SQLite does not enforce column types, so `task_runs.updated_at` can hold epoch
integers *and* text timestamps, and `llm_calls.run_id` is declared INTEGER but
holds text ids. `list_runs` orders by the same normalized integer key the
mirror uses — the `CASE typeof(updated_at) …` expression in
`mini_ork/stores/pg_mirror.py` (reused, not copied) — and both adapters link
rows by comparing the run id as **text**, so neither relies on type affinity.

`normalise_row` is the comparison currency: `5`, `"5"` and a `bigint` 5 all
become `"5"`; a float becomes `format(x, ".9g")`; bytes become hex; `None`
stays distinct from `""`.

## Selecting the backend

`policy_store.run_history_store()` follows `MO_STORE_BACKEND`:

* `sqlite` (the default) → `SqliteRunHistory(db_path())`.
* `postgres` → `PostgresRunHistory` over the `mo_<table>` mirror. The DSN is
  resolved through the very code `mini-ork db-mirror` uses, so the tier rules
  and DSN scrubbing apply unchanged; the home id is the one in
  `<home>/pg-mirror-state.json`.

Postgres fails **closed**: a missing DSN (it names the key to set), a missing
`psycopg`, or a home that has never been mirrored is a clear error — never a
silent fallback to SQLite. The DSN never appears in an error.

### Simple tier (one laptop)

No server, daemon or config file beyond the DSN in the environment:

```bash
pip install 'mini-ork[postgres]'
export MINI_ORK_PG_DSN='postgresql://mirror@localhost:5432/teamdb'
mini-ork db-mirror                 # copy this home into Postgres
mini-ork db-parity                 # prove the copy matches SQLite
export MO_STORE_BACKEND=postgres   # opt in to the read port
```

### Secure tier (shared or audited)

The secure tier is inherited from `db-mirror`: `tier: secure` in
`<home>/config/pg-mirror.yaml` requires a protected vault backend (a `sops`,
`command` or `openbao` backend; see `config/vault.example.yaml`) and an
`sslmode=verify-full` or `sslmode=require` DSN. `run_history_store()` resolves
the DSN through `MO_STORE_PG_DSN_ENV`/`MINI_ORK_PG_DSN` on that same chain, so
one config file chooses the tier and call sites do not change.

## `mini-ork db-parity`

```bash
mini-ork db-parity [--home DIR] [--dsn-env NAME] [--runs N] [--json]
```

For the `N` newest runs in SQLite (default 50), it runs every port method on
both adapters and compares normalized results, matching rows by primary key on
the columns both sides have. It reports:

* a **missing run** (in SQLite, not in the mirror);
* a **row-count difference** for a child collection;
* up to **5 cell differences**, as `table.pk.column: sqlite=… postgres=…`;
* a **schema difference** — a column present on only one side;
* a **pending** run — its SQLite `updated_at` key is newer than the mirror's
  `task_runs` watermark, so it has not been mirrored yet. Pending is not a
  divergence.

Exit codes are the contract for a scheduler:

| Code | Meaning |
|---|---|
| `0` | no divergence |
| `1` | divergence found |
| `2` | configuration or connection error (missing DSN, missing driver, bad tier, unreachable Postgres) |
| `3` | the mirror holds no rows for this home id — run `mini-ork db-mirror` first |

`--json` prints one object: `{home_id, target, runs_checked, pending,
divergences}`. The DSN is never printed; `target` is only `host[:port]/dbname`.

## What this is not

* **Not a write path.** Writes stay on SQLite in this phase; the port is read
  only and no caller is migrated.
* **Not the CI Postgres gate.** The parity *suite* is wired; running it in CI
  against a Postgres service container is still open.
* **Not deletion-aware.** It compares what the mirror copied; a row deleted in
  SQLite is reported as present in the mirror, not deleted.

## See also

* [pg-mirror.md](pg-mirror.md) — the Phase 0 copy, watermarks and tiers.
* [plans/2026-11-29-postgres-run-store.md](../plans/2026-11-29-postgres-run-store.md)
  — the phased migration.
