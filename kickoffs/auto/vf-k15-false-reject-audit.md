# VF-K15: measure false rejections — runs rejected, then accepted on the same spec

## Goal

mini-ork audits false APPROVALS thoroughly (oracle integrity, judge validity,
gate hackability) but has no instrument for false REJECTIONS: a correct fix that
a reviewer, a verifier or a gate turned down. Those are not free — the SDD plan
measured a reviewer that failed 5 of 8 correct fixes and $169 lost to
post-implementation rejections — and OpenAI found that 59.4% of the SWE-bench
Verified tasks o3 did not consistently solve had flawed tests or descriptions.

The cheapest honest signal in mini-ork's own history: the same kickoff (same
`kickoff_sha256`) was rejected in one run and then accepted (published) in a
later run. Each such pair is a candidate false rejection of the earlier attempt.
This slice adds a deterministic, read-only audit over `state.db` that counts and
lists those pairs, split by rejection stage and recipe, with a Wilson interval
on the rate. It changes no gate.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R10 item 2.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/false_reject_audit.py` (new)

Standard library only (`sqlite3`, `json`, `math`, …); `from __future__ import
annotations`. Opens the DB read-only (`file:<path>?mode=ro`, `uri=True`).

Schema facts (`task_runs`): `id`, `recipe`, `kickoff_path`, `kickoff_sha256`
(may be NULL on old rows), `status` (one of `classified, planned, executing,
verifying, reviewing, published, rolled_back, failed, not_needed, superseded`),
`verdict` (`APPROVE, REQUEST_CHANGES, ESCALATE, CRASH` or NULL), `cost_usd`,
`created_at` (unix seconds).

Definitions:

- **rejected** run: `status IN ('rolled_back', 'failed')` AND `verdict IS NOT
  'CRASH'`. Its **stage** is `reviewer` when `verdict IN ('REQUEST_CHANGES',
  'ESCALATE')`, else `verifier` (rolled back or failed without a reviewer
  rejection).
- **accepted** run: `status = 'published'`.
- Group runs by spec identity: `kickoff_sha256` when non-NULL (strength
  `"same_spec"`), else `kickoff_path` (strength `"same_path"` — weaker, the file
  may have been edited between runs). Within a group, order by `created_at`.
- A **pair** is a rejected run followed (later `created_at`) by an accepted run
  in the same group. Each rejected run pairs with the FIRST later accepted run;
  a rejected run with no later acceptance is unpaired.

`audit(db_path, *, since_days=None, recipe=None) -> dict` returns:

```json
{
  "schema": "mini-ork.false-reject-audit/v1",
  "window": {"since_days": null, "recipe": null},
  "rejected": 0,
  "paired": 0,
  "rate": null,
  "wilson_low": null,
  "wilson_high": null,
  "by_stage": {"reviewer": {"rejected": 0, "paired": 0}, "verifier": {"rejected": 0, "paired": 0}},
  "by_recipe": {},
  "by_strength": {"same_spec": 0, "same_path": 0},
  "cost_of_paired_rejections_usd": 0.0,
  "pairs": [{"rejected_run": "", "accepted_run": "", "stage": "", "recipe": "", "strength": "", "gap_s": 0}]
}
```

`rate = paired / rejected` (None when `rejected == 0`), Wilson 95% interval
(z = 1.96) on it. `pairs` sorted by rejected run time, newest first, capped at
200 (the counts are not capped). A DB without `task_runs` or without the
`kickoff_sha256` column must still work (treat the column as NULL). An
unreadable DB raises `AuditError` (module exception).

`write_record(db_path, report) -> str` writes the report to
`<dirname(abspath(db))>/false-reject-audit/latest.json` atomically (the same
"next to the DB" convention as `gate-hackability/` and `judge-validity/`) and
returns the path.

**CLI** — `python -m mini_ork.verify.false_reject_audit [--db PATH]
[--since-days N] [--recipe R] [--write] [--json]`. `--db` defaults to
`$MINI_ORK_DB`, else `$MINI_ORK_HOME/state.db`, else `.mini-ork/state.db`.
Without `--json` it prints a short human summary (rejected, paired, rate with
interval, and the stage split). Exit `0` on success, `2` on a missing or
unreadable DB.

### 2. Tests

`tests/unit/test_false_reject_audit.py` (new): build a `tmp_path` sqlite DB with
a minimal `task_runs` table and rows covering: a reviewer rejection later
published (same sha) → paired, stage reviewer, strength same_spec; a verifier
rollback later published (NULL sha, same path) → paired, same_path; a rejection
never accepted → unpaired; a CRASH → not counted; an acceptance BEFORE a
rejection → not a pair; two rejections then one acceptance → both pair with it;
`--since-days` and `--recipe` filters; Wilson bounds against a hand-computed
value; a DB lacking the `kickoff_sha256` column; `write_record` path and
content; CLI exit codes 0 and 2.

### 3. `tests/integration/test_false_reject_audit_smoke.py` (new) — the smoke test

Real `mini-ork` schema: create a fresh DB in `tmp_path` by running the repo's
own schema bootstrap the way other tests do (find it with `git grep -n
"def init_db\|db/init" mini_ork tests | head`; if no Python entry point exists,
create `task_runs` by executing the `CREATE TABLE IF NOT EXISTS "task_runs"`
statement from the repo's migrations), insert a realistic sequence of runs, run
the CLI with `--json --write`, and assert the counts, the rate, and that
`false-reject-audit/latest.json` exists next to the DB and parses.

## Files in scope (touch ONLY these)

- `mini_ork/verify/false_reject_audit.py` (new)
- `tests/unit/test_false_reject_audit.py` (new)
- `tests/integration/test_false_reject_audit_smoke.py` (new)

Do NOT touch the DB schema, migrations, any gate, any recipe, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_false_reject_audit.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_false_reject_audit_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/false_reject_audit.py tests/unit/test_false_reject_audit.py tests/integration/test_false_reject_audit_smoke.py`
- `python3 -m mini_ork.verify.false_reject_audit --help`

## Done when

1. The audit pairs each rejected run with the first later published run of the
   same spec, splits pairs by stage (reviewer vs verifier), recipe and identity
   strength, and reports the rate with a Wilson 95% interval and the cost of the
   paired rejections.
2. CRASH runs, acceptances that precede the rejection, and runs of other specs
   never pair.
3. It is read-only on the DB and writes its record only with `--write`, next to
   the DB.
4. The smoke passes against a DB built from the real schema.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
