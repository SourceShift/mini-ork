# Verdict ledger — proof refs, verdict vs admission, hash chain

`mini-ork ledger` keeps an append-only, tamper-evident record of the decision
each run reached: whether it was **proven**, whether its output may be **acted
on**, and a `proof_ref` committing to the evidence behind it.

It is pull-based. The executor is not touched and `state.db`, the run dirs and
`run-verdict.json` stay exactly where they are; `mini-ork ledger sync` reads
them and writes one new line per run into `<home>/ledger/verdicts.jsonl`.

## Why verdict ≠ admission

Every run already leaves its verdict scattered across files:

- `run-verdict.json` — `verdict: pass|fail`, plus `levels_decision`
  (`publish`/`refute`/…), `levels_ok`;
- `verify-result.json`, `review-verdict.json`, `verifier-*.log`;
- `task_runs.status` and `task_runs.verdict` in `state.db`.

None of that proves later that a decision was not edited, and it mixes two
different questions. **Verdict** answers *was the work proven?* **Admission**
answers *may the result be acted on?*

They disagree in practice. In the 400 runs before this feature landed, 66 ended
`verdict: fail` with `levels_decision: publish`: the code change was withheld
from publish because a gate failed, but the run was still *published* in the
task sense. Recording only `task_runs.status = published` would call those 66
successes; recording only `verdict = fail` would throw away every healthy run
whose non-code deliverables shipped. So every ledger record carries both, and
an explicit admission decision:

> `ADMIT` iff `task_status == "published"` **and** `verdict == "pass"` **and**
> `levels_decision != "refute"` **and** `levels_ok is not False`.

Everything else is `DENY` with one reason per failed condition — e.g.
`verdict fail with levels_decision publish`, or `no run verdict` when
`run-verdict.json` is missing. That gives `mini-ork ledger stats` something
concrete to count instead of a bare pass/fail.

## Record fields

One JSON object per line:

| field | meaning |
|---|---|
| `seq` | 1-based position in the ledger |
| `run_id`, `recipe` | the run and the recipe it used |
| `task_status` | `task_runs.status` |
| `reviewer_verdict` | `task_runs.verdict` (the reviewer's word), or null |
| `verdict`, `levels_decision` | from `run-verdict.json`; null when absent |
| `levels_ok` | `run-verdict.json`'s `levels_ok`; null when absent |
| `admission` | `ADMIT` or `DENY` |
| `admission_reasons` | one string per failed admission condition |
| `evidence` | `[{"path", "sha256"}, …]`, paths relative to the run dir |
| `proof_ref` | SHA-256 over the canonical JSON of `evidence` |
| `recorded_at` | when the record was written (UTC ISO 8601) |
| `prev_hash` | the previous record's `record_hash`, or 64 zeros for the first |
| `record_hash` | SHA-256 over the record without `record_hash`/`signature` |
| `signature` | secure tier only: HMAC-SHA256(key, `record_hash`) |

The evidence set is the files that exist among `run-verdict.json`,
`verdict.json`, `verify-result.json`, `review-verdict.json`, `verifier-*.log`,
`verifier_*.json`, `framework-edit.diff`, `kickoff.md` and `plan.json`, sorted
by path. Every file is hashed in full; one over 64 MiB is still hashed and
noted in its entry rather than truncated.

### `proof_ref`

`proof_ref = sha256(canonical_json(evidence))`, where canonical means
`json.dumps(sort_keys=True, separators=(",", ":"))`. It is deterministic: the
same evidence gives the same ref, and changing a single byte of one evidence
file changes it. It is the commitment a record makes to what it rested on — no
paths, sizes or timestamps leak into the digest, only the content hashes.

### The hash chain

`seq` is contiguous, and each record's `prev_hash` is the previous record's
`record_hash`; the first record links to 64 zeros. `record_hash` covers the
record's own content. Editing an admission, deleting a line or swapping two
lines therefore breaks the chain.

## Syncing

```bash
mini-ork ledger sync              # append records for new terminal runs
mini-ork ledger sync --limit 10   # at most 10 this time
mini-ork ledger sync --json       # {"appended": [run_id, …]}
```

`sync` records each run whose `task_runs.status` is terminal (`run_status.TERMINAL`),
that has a run dir under `<home>/runs/<run_id>`, and that is not already in the
ledger. Ordering is `ended_at`, falling back to `created_at` for rows that never
recorded an end time. It is idempotent — a second `sync` appends nothing — and
retroactive: the first run backfills every existing terminal run. Reads go
through `mini_ork.sqlite_read.connect_readonly`, so `sync` never writes
`state.db`.

### Scheduling with `mini-ork automations`

The ledger is only as fresh as the last `sync`, so run it on a schedule. An
existing automation can add a cron entry that runs `mini-ork ledger sync` once
an hour (the ledger is append-only and idempotent, so overlap is harmless):

```bash
mini-ork automations add --name ledger-sync --schedule "17 * * * *" \
  --recipe code-fix --kickoff <path-to-a-noop-kickoff>
```

Or add a plain OS-level cron line, which is all an automation tick is:

```cron
17 * * * *  cd /path/to/repo && mini-ork ledger sync >> .mini-ork/ledger-sync.log 2>&1
```

## Inspecting

```bash
mini-ork ledger show <run_id>         # human summary: admission + reasons
mini-ork ledger show <run_id> --json  # the whole record
mini-ork ledger stats                 # ADMIT/DENY counts, top reasons
mini-ork ledger stats --json          # {"total", "admission", "top_reasons"}
```

## Verifying

```bash
mini-ork ledger verify            # seq continuity, prev_hash links, record_hash,
                                  # and (secure tier) every signature
mini-ork ledger verify --evidence # also re-hash every evidence file
mini-ork ledger verify --json     # {"ok", "records", "first_bad_seq", "problems"}
```

Exit code 0 means the chain is intact; 1 means a problem was found, naming the
first broken record's `seq`. The chain checks catch edits, deletions and
reorderings of the ledger itself. `--evidence` additionally re-hashes the
evidence files from disk and names any file whose content changed after the
record was written — the ledger does not copy evidence, it commits to it, so
detecting later change is exactly what `proof_ref` is for.

## Tiers

`<home>/config/ledger.yaml` selects the tier; a missing file means `simple`.
Copy `config/ledger.example.yaml` to get started.

- **simple** — the laptop tier. The hash chain and `proof_ref` only. No
  secret, no server: editing a ledger line is detectable on the same machine.
- **secure** — the shareable tier. Each record also carries
  `signature = HMAC-SHA256(MO_LEDGER_SIGNING_KEY, record_hash)`, so a recipient
  with the key can prove a record was written by a key holder, not merely that
  the file is internally consistent. The key resolves through the vault
  (`mini_ork.dispatch.vault.vault_environment`), the same chain
  `MO_REPORT_SIGNING_KEY` uses.

The secure tier **fails closed**: a missing `MO_LEDGER_SIGNING_KEY`, or a
secret chain that offers no at-rest protection (the env + file default), raises
a configuration error *before* anything is appended, and the CLI exits 2. That
is deliberate — silently downgrading to the simple tier would drop the
signature the operator asked for. Put the key in `config/vault.yaml` behind a
`sops`, `command` or `openbao` backend (the `mini-ork vault status` check
reports which are wired) and the tier turns on with no other change.

## Credit

The two ideas this feature adopts — **verdict ≠ admission**, and a `proof_ref`
commitment carried by every decision — come from QWED's Verification Context
spec (QWED-AI/qwed-verification, Apache-2.0). Only the ideas were borrowed; no
QWED code is copied, and nothing here links against it. Apache-2.0 is named for
attribution.
