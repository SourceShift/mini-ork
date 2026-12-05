# VF-K17c: `candidates` — run code-fix N ways in isolation, then choose by execution

## Goal

Every high-scoring open-source coding agent generates several candidate patches
and lets execution choose; mini-ork's `code-fix` produces one. The pieces now
exist on main: `mini_ork/verify/select.py` ranks candidate run dirs (REFUTED
dropped; PROVEN levels, independent check, regressions, discrimination votes,
model score, diff size), and `mini_ork/verify/candidate_matrix.py` runs every
candidate's proving tests on the base and on every candidate. This slice adds
the driver that produces the candidates: N `code-fix` child runs of the SAME
kickoff, each in its own git worktree, each with a different implementer lane
(CodeMonkeys' "Barrel of Monkeys": mixing model families beat the best single
member, 66.2% vs 62.8%), then the matrix, then the ranking.

Selection never lowers the bar: the winner is publishable only if every required
level is PROVEN (`select.rank` decision `publish`). Applying the winner to the
target is explicit (`--apply`) and refuses a dirty target.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R1.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/cli/candidates.py` (new)

`from __future__ import annotations`; standard library plus imports of
`mini_ork.verify.select` and `mini_ork.verify.candidate_matrix`. Exposes
`main(argv=None) -> int` and runs as `python -m mini_ork.cli.candidates`.

```
candidates <kickoff.md> --target REPO [--lanes L1,L2,...] [--n N]
           [--recipe code-fix] [--max-parallel P] [--apply] [--json]
           [--out-dir DIR]
```

- `--lanes` default `minimax,deepseek_flash,opus`; `--n` defaults to the
  number of lanes (lanes are reused round-robin when `--n` is larger); `--n 1`
  is refused (exit 2: one candidate is plain `run`).
- `--out-dir` default `$MINI_ORK_HOME/candidates/<driver-id>` where driver-id =
  `cand-<UTC yyyymmddHHMMSS>-<4 hex>`.

**Steps:**

1. Refuse (exit 2, nothing created) when `--target` is not a git repo. Record
   `base = git -C target rev-parse HEAD`.
2. For each candidate `c<i>`: `git -C target worktree add --detach
   <out-dir>/wt/c<i> <base>`. Also create `<out-dir>/wt/base` the same way (the
   untouched base tree the matrix needs).
3. Launch each child (at most `--max-parallel`, default 2, at a time) with
   `subprocess.Popen` running the command from `child_command(...)` (below), in
   `cwd=<worktree>`, with an environment that: sets `MO_TARGET_CWD=<worktree>`,
   `MINI_ORK_RUN_ID=<driver-id>-c<i>`, `MO_ROUTING_POLICY=workflow_default`,
   `MINI_ORK_NONINTERACTIVE=1`, `MINI_ORK_PROFILE_GATE=0`,
   `MINI_ORK_AGENTS=<out-dir>/agents-c<i>.yaml` (a file the driver writes:
   `lanes: {implementer: <lane>}`); and REMOVES every `MO_CONTRIBUTE_*`
   variable (a candidate must never push or open a PR). Child stdout/stderr go
   to `<out-dir>/c<i>.log`.
4. `child_command(kickoff, recipe, env)` returns the argv. Default:
   `[<engine bin/mini-ork>, "run", "--placement", "local", recipe, <abs
   kickoff>]` where the engine is `MINI_ORK_ENGINE_ROOT` (else `MINI_ORK_ROOT`,
   else the repo containing this module). When `MO_CANDIDATES_RUN_CMD` is set,
   it is a shell-free argv template (split with `shlex.split`) in which
   `{kickoff}`, `{recipe}`, `{worktree}`, `{run_id}`, `{run_dir}` are
   substituted — this is the seam the tests and smoke use to substitute a
   deterministic fake runner.
5. A child's run dir is `$MINI_ORK_HOME/runs/<run_id>`, or `<out-dir>/runs/<run_id>`
   when `MO_CANDIDATES_RUN_CMD` is set (passed in as `{run_dir}`). A child that
   exits non-zero or leaves no run dir is still a candidate: `select.load_candidate`
   reads whatever evidence exists (an empty level vector is simply never
   publishable).
6. Matrix: `candidate_matrix.build_from_run_dirs(<wt/base>, {c<i>: (<wt/c<i>>,
   <run_dir>)})`. Any exception → matrix `None` and the error recorded.
7. Ranking: `select.rank([select.load_candidate(run_dir, cid="c<i>") …],
   matrix=<matrix["matrix"] or None>)`.
8. Write `<out-dir>/selection.json`: `{"schema": "mini-ork.candidates/v1",
   "driver_id", "kickoff", "target", "base", "lanes": {c<i>: lane},
   "children": {c<i>: {"run_id", "run_dir", "worktree", "rc", "log"}},
   "matrix": <doc or null>, "matrix_error", "selection": <rank result>,
   "applied": false}`.
9. `--apply`: only when `selection.decision == "publish"`; refuse (exit 2,
   selection still written) when `git -C target status --porcelain` is
   non-empty. Apply the winner's change with `git -C <winner wt> diff <base>`
   piped into `git -C target apply --3way` (include untracked files: `git -C
   <winner wt> add -N .` first). Set `"applied": true` and rewrite
   `selection.json`.
10. Cleanup: remove every worktree (`git worktree remove --force`) except the
    winner's, which is kept for inspection; its path is in `selection.json`.

Exit codes: `0` decision `publish`, `3` `withhold`, `1` `none`, `2`
usage/refusal.

### 2. Tests

`tests/unit/test_cli_candidates.py` (new): argv parsing and refusals (`--n 1`,
non-git target); lane round-robin; the child environment (MO_TARGET_CWD,
MINI_ORK_AGENTS file content, run id, `MO_CONTRIBUTE_*` removed);
`child_command` default vs `MO_CANDIDATES_RUN_CMD` template substitution;
`--apply` refused on a dirty target and when the decision is not `publish`;
worktrees removed except the winner's. Use a `MO_CANDIDATES_RUN_CMD` pointing at
a small fake runner script written into `tmp_path`.

### 3. `tests/integration/test_candidates_smoke.py` (new) — the smoke test

Real git, real pytest, a fake runner instead of an LLM: a `tmp_path` target repo
with a buggy `calc.median` and a committed test file. The fake runner (a Python
script in `tmp_path`, invoked via `MO_CANDIDATES_RUN_CMD`) reads the lane from
the `MINI_ORK_AGENTS` file and writes a different patch into `{worktree}` per
lane — lane A: a correct fix plus a fail-to-pass test; lane B: an input
special-case; lane C: a parity-breaking fix — and writes `{run_dir}` with a
`run-verdict.json` (levels from the patch: all PROVEN for A and C, `preserve`
REFUTED for B) and a `verifier_test.json` whose `replay.overlap` lists its
test ids. Run `python -m mini_ork.cli.candidates <kickoff> --target <repo>
--lanes A,B,C --out-dir <tmp>/out --apply` as a subprocess; assert exit 0, B
dropped, A chosen over C (the matrix's odd-length test separates them), the
target's working tree now contains A's fix, `selection.json` records
`applied: true`, and only A's worktree remains.

## Files in scope (touch ONLY these)

- `mini_ork/cli/candidates.py` (new)
- `tests/unit/test_cli_candidates.py` (new)
- `tests/integration/test_candidates_smoke.py` (new)

Do NOT touch `mini_ork/cli/main.py` (registering the subcommand is a separate
change), `mini_ork/verify/select.py`, `mini_ork/verify/candidate_matrix.py`,
`recipes/code-fix/`, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_cli_candidates.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_candidates_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/cli/candidates.py tests/unit/test_cli_candidates.py tests/integration/test_candidates_smoke.py`
- `python3 -m mini_ork.cli.candidates --help`

## Done when

1. `candidates` runs N isolated child runs of the same kickoff, each in its own
   worktree with its own implementer lane, never with contribution env vars.
2. It builds the cross-candidate test matrix and ranks the candidates with
   `select.rank`, writing every input and the decision to `selection.json`.
3. `--apply` changes the target only for a `publish` decision and a clean
   target, and keeps only the winner's worktree.
4. The smoke picks the correct fix over an input special-case and a
   parity-breaking fix with real git and real pytest.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
