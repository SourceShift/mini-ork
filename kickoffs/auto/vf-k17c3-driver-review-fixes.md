# VF-K17c3: candidates driver — absolute homes, a clean applied patch, safe templates

## Goal

The pre-push review (review 653) blocked `mini_ork/cli/candidates.py` on three
high findings and two mediums; all are real for the standard invocation
(`mini-ork candidates kickoff.md --target <repo>` with no `MINI_ORK_HOME`
exported):

1. **high** — the driver and its children disagree on the run dir whenever
   `MINI_ORK_HOME` is unset: the driver resolves `.mini-ork` against its own
   cwd while each child runs with `cwd=<worktree>`, so the child writes its run
   dir somewhere the driver never reads.
2. **high** — the default relative `MINI_ORK_HOME`/`--out-dir` lands the
   worktrees inside the target repo and breaks child launch and evidence
   reading.
3. **high** — `--apply` runs `git add -N .` in the winner's worktree, sweeping
   child-run state (`.mini-ork/`), bytecode and anything else untracked into
   the patch applied to the target.
4. **medium** — `MO_CANDIDATES_RUN_CMD` substitutes placeholders BEFORE
   `shlex.split`, so a path containing a space splits into two arguments.
5. **medium** — a child `run` may re-isolate into its own worktree
   (workspace mode), so the candidate's edits never land in the driver's
   worktree.

Keep every behaviour the acceptance suite (`tests/unit/test_cli_candidates_spec.py`)
and the unit tests pin. All paths are relative to the repository root. Execute
the workflow exactly; do not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

1. **One absolute home.** At startup resolve the home ONCE to an absolute path:
   `MINI_ORK_HOME` if set (made absolute against the driver's cwd), else
   `<git toplevel of the driver's cwd, else the driver's cwd>/.mini-ork`. Use it
   for the default `--out-dir`, for locating every child run dir, and pass it to
   every child explicitly as `MINI_ORK_HOME=<absolute>`. Make `--out-dir`
   absolute too. Refuse (exit 2, nothing created) when `--out-dir` would lie
   inside the target repo's working tree.
2. **A clean applied patch.** For `--apply`, build the winner's patch as
   `git diff --binary <base>` of tracked changes PLUS untracked files listed by
   `git ls-files --others --exclude-standard` (honours `.gitignore`), excluding
   any path under `.mini-ork/`, any `__pycache__/` segment and any `*.pyc`;
   mark those with `git add -N` on a THROWAWAY copy of the winner worktree's
   index (`GIT_INDEX_FILE` in a temp dir), never `git add -N .` on the real
   index. Record the applied file list in `selection.json` (`"applied_files"`).
3. **Templates split first.** `child_command`: `shlex.split` the
   `MO_CANDIDATES_RUN_CMD` template FIRST, then substitute the placeholders in
   each token, so a substituted value is always exactly one argv element.
4. **Children stay in place.** The default child argv passes `--workspace
   in-place` to `run` (the flag `mini-ork run` already supports), and the child
   environment sets `MO_WORKSPACE_MODE=in-place` if that variable is read
   (check with `git grep -n "MO_WORKSPACE" mini_ork | head`; set it only if it
   exists).

## Tests

`tests/unit/test_cli_candidates.py`: ADD tests — unset `MINI_ORK_HOME` with the
driver started from a different cwd than the target: children receive the same
absolute `MINI_ORK_HOME` the driver reads from, and evidence is found; an
`--out-dir` inside the target is refused (exit 2, nothing created); `--apply`
on a winner worktree containing `.mini-ork/state`, `__pycache__/x.pyc`, a
gitignored file and a real new source file applies ONLY the real change and the
new source file, and the winner worktree's real index is unchanged; a
`MO_CANDIDATES_RUN_CMD` placeholder whose value contains a space stays one argv
element; the default child argv contains `--workspace in-place`. Do not change
existing assertions.

Run the acceptance suite unchanged.

## Files in scope (touch ONLY these)

- `mini_ork/cli/candidates.py`
- `tests/unit/test_cli_candidates.py`

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_cli_candidates_spec.py tests/unit/test_cli_candidates.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_candidates_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/cli/candidates.py tests/unit/test_cli_candidates.py`

## Done when

1. With `MINI_ORK_HOME` unset, driver and children use one absolute home and the
   driver reads every child's evidence; an out-dir inside the target is refused.
2. `--apply` lands exactly the winner's real source changes — no run state, no
   bytecode, nothing gitignored — without touching the winner's real index.
3. Template placeholders never split an argument; children never re-isolate.
4. All three verification commands exit 0 and the acceptance suite is unchanged.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
