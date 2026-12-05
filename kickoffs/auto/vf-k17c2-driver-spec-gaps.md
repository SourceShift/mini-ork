# VF-K17c2: make the candidates driver satisfy its blind acceptance suite

## Goal

`mini_ork/cli/candidates.py` (this worktree) is the `candidates` driver: N
isolated `code-fix` child runs of one kickoff, then the cross-candidate test
matrix and `select.rank`. The run that built it was rolled back because its
blind spec suite could not import (a missing `import mini_ork`). That suite,
with only the import fixed, is now committed as
`tests/unit/test_cli_candidates_spec.py`, and 9 of its 21 tests fail against the
driver. The failures share a likely root cause: the suite's fake child runner
(invoked through `MO_CANDIDATES_RUN_CMD`) never writes its record file
(`rec/rec-c0.json`), so the children are not launched the way the suite — and
the original spec — expect, and every decision downstream comes out `withhold`
(exit 3) instead of `publish`/`none`/`refuse`.

Read the original spec in `kickoffs/auto/vf-k17c-candidates-driver.md` (in this
worktree) — it is the contract — and the failing tests, then fix the DRIVER so
all 21 pass. The suite is the acceptance test: do not edit it, except where a
test contradicts the original spec; if you believe one does, leave it failing
and write the reason to `${MINI_ORK_RUN_DIR}/spec-test-defect.md`.

The 9 failing tests (run the file to see each assertion):
`test_child_environment_hygiene`, `test_run_cmd_template_substitution`,
`test_default_child_command_engine_resolution`, `test_worktrees_detached_at_base`,
`test_child_run_dir_layout_and_evidence_read`, `test_failed_child_still_candidate`,
`test_all_refuted_decision_none_exit_one`, `test_child_logs`,
`test_apply_refused_dirty_target`.

Things to check first, in order: how `MO_CANDIDATES_RUN_CMD` is read and
substituted (`{kickoff}`, `{recipe}`, `{worktree}`, `{run_id}`, `{run_dir}`,
split with `shlex.split`, no shell); which environment the child receives (the
spec removes ONLY `MO_CONTRIBUTE_*` — the suite's runner reads its own variables
from the inherited environment); the child's cwd; where child stdout/stderr go
(`<out-dir>/c<i>.log`); and the exit-code mapping (`0` publish, `3` withhold,
`1` none, `2` refusal — including `--apply` on a dirty target, which must exit 2
with `selection.json` still written).

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Files in scope (touch ONLY these)

- `mini_ork/cli/candidates.py`
- `tests/unit/test_cli_candidates.py` (only if an existing test encoded the
  wrong behaviour; say why in a comment)

Do NOT edit `tests/unit/test_cli_candidates_spec.py`, `select.py`,
`candidate_matrix.py`, or any other file.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_cli_candidates_spec.py tests/unit/test_cli_candidates.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_candidates_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/cli/candidates.py`

## Done when

1. All 21 tests in `tests/unit/test_cli_candidates_spec.py` pass, unchanged.
2. The driver's own unit tests and smoke still pass.
3. All three verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
