# Recursive Self-Improvement Loop

`mini-ork self-improve` (`mini_ork/cli/self_improve.py`; `bin/mini-ork-self-improve`
is a thin launcher for it) is a wall-clock-budgeted outer loop that drives
the `recursive-self-improve` recipe against the mini-ork checkout itself.
Each iteration scans the repo + the run database + benchmark deltas for
bottlenecks, dispatches three heterogeneous-family research lenses plus an
arXiv research lane, asks Opus to synthesize a ranked patch plan, and has
the implementer lane apply the top patch inside a git worktree gated by three
deterministic Python verifiers and an Opus patch critic.

## Status (2026-12-22)

The loop works but runs rarely, and most iterations do not end in a merge. The
maintainers' `self_improve_runs` table holds 64 iterations up to 2026-08-06:
1 `success`, 39 `failed`, 13 `rejected`, 9 `aborted`, 1 `timed_out`, 1 `pending`.

One later iteration is not in that table. On 2026-10-23
`self-improve-iter-1-20261023054815` found that the bottleneck scan ran on a lane
that rejects prose, moved it to another lane and passed all four gates. A person
reviewed the change and merged it as `c1632634`.

Before relaunching, probe the lanes the recipe names. A lane whose account is out
of quota or whose key is rejected ends the iteration at its first lens, so repoint
it in the lane overlay (`config/agents.recursive-self-improve.yaml`). The overlay
still sends `kimi_lens` to Moonshot; the main `config/agents.yaml` moved that seat to
DeepSeek when the subscription lapsed.

## Quickstart

```bash
# One iteration, no LLM calls — proves wiring is OK.
bin/mini-ork self-improve --dry-run --max-iters 1

# Real run: 3h soft cap, 5h hard cap, single commit per successful iter,
# no auto-merge (user reviews branches).
bin/mini-ork self-improve --soft-cap-hours 3 --hard-cap-hours 5

# Real run with auto-merge into the current branch.
bin/mini-ork self-improve --soft-cap-hours 3 --hard-cap-hours 5 --auto-merge

# Resume after Ctrl-C or crash.
bin/mini-ork self-improve --resume --soft-cap-hours 3 --hard-cap-hours 5
```

## Architecture

```
                      ┌──────────────────────────────────────────┐
                      │  mini_ork/cli/self_improve.py (outer)    │
                      │  - wall-clock budget                     │
                      │  - per-iter worktree                     │
                      │  - learning_record sqlite                │
                      │  - branch commit + optional auto-merge   │
                      └──────────────────────────────────────────┘
                                       │
                                       ▼  per iteration
                      ┌──────────────────────────────────────────┐
                      │  mini_ork/cli/execute.py                    │
                      │  --recipe recursive-self-improve         │
                      └──────────────────────────────────────────┘
                                       │
                                       ▼
      bottleneck_lens ────┬─► perf_lens        (minimax) ─┐
      (planner lane)      ├─► correctness_lens (kimi)     ─┤
                          ├─► arch_lens        (codex)    ─┤
                          └─► arxiv_lens       (codex)    ─┴─► opus_synthesizer (opus)
                                                                  │
                                                                  ▼
                                                          bottlenecks_found
                                                                  │
                                                                  ▼
                                                          implementer (codex)
                                                                  │
                                                                  ▼
                                                          self_tests_pass
                                                                  │
                                                                  ▼
                                                          no_regression
                                                                  │
                                                                  ▼
                                                          opus_patch_critic
                                                                  │
                                                                  ▼
                                                              publisher
```

Any failing gate (`bottlenecks_found`, `self_tests_pass`, `no_regression`,
`opus_patch_critic`) escalates to `rollback`.

## Provider lanes

The outer runner copies `config/agents.recursive-self-improve.yaml` over
`$MINI_ORK_HOME/config/agents.yaml` before dispatching. That overwrites the
home's `agents.yaml` in place, so run it against a dedicated `MINI_ORK_HOME` (a
home's `agents.local.yaml` overlay still wins over the copied file). The recipe
sees:

| Lane | Model | Why this family |
|---|---|---|
| `minimax_lens` | MiniMax-M3 | Perf voter; lowest pairwise ρ with Opus per recent multi-judge studies |
| `kimi_lens` | Moonshot Kimi | Correctness voter; strong on edge-case spotting |
| `codex_lens` | OpenAI Codex | Arch + arxiv voter; best repo-locality |
| `opus_lens` | Anthropic Opus | Synthesizer; final ranking + patch composition |
| `planner` | OpenAI Codex | Cheap planner for the bottleneck scan |

`reviewer` defaults to `opus` (Anthropic) but `opus_synthesizer` uses
`opus_lens` directly to make provenance unambiguous.

## Safety boundaries

1. **Worktree isolation.** Each iteration runs in
   `.mini-ork/worktrees/iter-<N>-<ts>` on a fresh branch named
   `self-improve/iter-<N>-<ts>`.
2. **Implementer never commits.** The implementer writes the patch + the
   regression test in the worktree; the outer runner is the only thing that
   calls `git commit`, and only after every gate passes.
3. **Branches stay quarantined** unless you pass `--auto-merge`. Failed
   iterations leave the branch alone so you can inspect the diff manually.
4. **Four-layer gate** (verifiers are Python scripts under
   `recipes/recursive-self-improve/verifiers/`):
   - `bottlenecks-found.py` — synthesis has at least one ranked patch and is
     not polluted with leaked `★ Insight` / `<z-insight>` envelopes.
   - `self-tests-pass.py` — mini-ork's pytest suite (`python -m pytest -q`,
     override with `MINI_ORK_SELF_IMPROVE_TEST_CMD`) passes on the patched
     worktree, run from a hermetic temp sandbox outside the framework tree so
     the operator's `.mini-ork` home and live DB cannot change the verdict.
   - `no-regression.py` — `bash -n` clean on every changed shell file;
     benchmark utility scores show non-negative delta when historical
     data is available; implementer's own report does not say
     `refused-*` or `failed-*`.
   - `opus_patch_critic` — an Opus review of the applied diff; a
     non-approving verdict blocks promotion like a failed verifier.
5. **Hard budget caps.** `--hard-cap-hours` kills mid-iteration via
   `timeout(1)` around the native execute runtime. Defaults: 3h soft / 5h hard.
6. **Convergence shortcut.** When the bottleneck scanner emits
   `## Status: converged`, the outer loop exits cleanly without running
   further iterations.

## Cost model

| Step | Family | ~Cost per iter |
|---|---|---|
| bottleneck_scanner | Codex | ~$0.20 |
| perf_lens | MiniMax | ~$0.30 |
| correctness_lens | Kimi | ~$0.20 |
| arch_lens | Codex | ~$0.40 |
| arxiv_research | Codex + jina MCP | ~$0.30 |
| opus_synthesizer | **Opus** | **$3-6** (dominant) |
| implementer | Codex | ~$0.50 |
| verifiers | — | $0 (local Python) |
| opus_patch_critic | **Opus** | one Opus call (not yet measured; not in the totals below) |
| **Per iter** | | **~$5-8** |
| **3h budget (3-4 iters)** | | **~$15-30** |
| **5h budget (5-7 iters)** | | **~$25-50** |

Caps live in `config/agents.recursive-self-improve.yaml`:

- `per_run_usd: 6.00` — one iteration
- `per_epic_usd: 50.00` — one outer-loop session
- `daily_cap_usd: 60.00` — global guard

## Cross-iteration learning

State lives in `$MINI_ORK_DB` (default `.mini-ork/state.db`):

- `self_improve_runs` — one row per iteration with outcome, deadlines,
  branch, and notes.
- `learning_record` — one row per ranked bottleneck. Status moves through
  `open → resolved` (the implemented rank-1 finding) or `open → deferred →
  superseded` (lower ranks, superseded by the next successful iteration).
  `queued`/`attempted`/`rejected` are allowed by the schema but never written.
- `self_improve_arxiv_refs` — many-to-many between iterations and the
  arXiv papers they cited. `used_in_patch` is meant to flip to 1 when a
  paper's technique lands in a successful patch, but nothing writes it yet
  (only the web learning page reads it).

Inspect after a run:

```bash
sqlite3 .mini-ork/state.db \
  "SELECT iter, outcome, notes FROM self_improve_runs ORDER BY iter;"

sqlite3 .mini-ork/state.db \
  "SELECT iter, category, title, outcome, severity, confidence
     FROM learning_record ORDER BY iter, rank;"

sqlite3 .mini-ork/state.db \
  "SELECT arxiv_id, title, COUNT(*) AS refs, SUM(used_in_patch) AS hits
     FROM self_improve_arxiv_refs GROUP BY arxiv_id, title
     ORDER BY hits DESC, refs DESC;"
```

## What the loop will *not* do

- Modify `main` directly — every commit lands on a `self-improve/iter-*`
  branch. Auto-merge is opt-in.
- Skip tests with `--no-verify`. Verifier failures route to rollback.
- Apply a patch with new infrastructure (graph DB, new lib helper, new
  MCP tool, new SQL table) unless `arxiv-refs.md` contains an arXiv
  paper supporting it. The opus_synthesizer drops unjustified-infra
  patches to lower-ranked, and the implementer refuses them with an
  `infra-unjustified` report if they end up at rank 1 by mistake.
- Run more than one patch per iteration. The runner's rollback model
  assumes a single point of failure per iter.

## Failure modes & recovery

| Symptom | Likely cause | Fix |
|---|---|---|
| `[err] migration 0017 failed` | the `sqlite3` CLI rejected `0017_self_improve_learning.sql` (with no `sqlite3` on PATH the runner skips the migration) | run the SQL by hand and read the error |
| Outer runner exits immediately | invalid cap hours (soft>hard) | fix flags |
| Iter ends with `outcome=timed_out` | one Opus call hung | inspect `runs/<id>/execute.log`; consider lower per-iter budget |
| Iter ends with `outcome=failed` | scanner found no actionable items | inspect `runs/<id>/bottleneck-scan.md`; manual seed |
| All iters end with `outcome=rejected` | implementer can't satisfy verifiers | inspect `runs/<id>/implementer-report.md` + `patches/iter-*.diff` |
| Outer loop hits `--converged` quickly | mini-ork is stable enough that the scanner finds nothing | success |

## Extending

- New lens family? Add a `<name>_lens` to `config/agents.recursive-self-improve.yaml`
  and a new node in `recipes/recursive-self-improve/workflow.yaml`. Keep
  pairwise voter correlation low — avoid two researchers on the same
  provider family.
- Want a stricter no-regression gate? Edit
  `recipes/recursive-self-improve/verifiers/no-regression.py` to require
  a positive benchmark delta rather than just non-negative.
- Want to suppress arXiv calls? Remove the `arxiv_research` node from
  `workflow.yaml` — the synthesizer will run without external evidence
  but new-infra patches will fail (correctly) at the synth-rank stage.

## Testing

```bash
python3 -m pytest -q tests/unit/test_mini_ork_self_improve_py.py \
  recipes/recursive-self-improve/verifiers/tests/
```

`test_mini_ork_self_improve_py.py` covers the outer runner's pure core
(`decide_outcome`, cap validation, the DB record blocks); the verifier tests
cover `no-regression.py`'s benchmark delta. The bash-era
`tests/integration/test_recursive_self_improve_recipe.sh` was removed with the
2026-07 bash removal.
