# VF-K22: every code-fix run records the exact patch it verified (`candidate.diff`)

## Goal

`mini_ork/verify/recheck.py` rebuilds the tree a run verified from
`pre-implementer-ref` plus the run's patch (`framework-edit.diff`,
`candidate.diff` or `review-diff.patch`) and re-runs its verification. A real
code-fix run (`run-vf-e2e-20261205223514`) whose reviewer was skipped (an
upstream node abstained) has NONE of those files, so `recheck` honestly returns
UNVERIFIED ("missing patch") and the run can never be rechecked. The patch the
test verifier actually judged should always be recorded, at the moment it is
judged.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `recipes/code-fix/verifiers/test.py`

Add `_write_candidate_diff()` and call it once per verifier run, right after the
post-patch suite has run (before the replay branch), whenever a base ref is
known (`_run_dir_base_ref()` — the same ref the replay uses) and the run dir is
writable:

- the diff is `git diff --binary <base_ref>` of the current working tree (the
  candidate), PLUS every untracked, non-ignored file: mark them with
  `git add -N <paths>` on a TEMPORARY index (`GIT_INDEX_FILE` pointing at a copy
  of the repo's index in a temp dir), so the real index is never changed;
- written atomically to `<run_dir>/candidate.diff`; an empty diff writes
  nothing (and removes a stale file from an earlier round);
- any failure is swallowed into a `candidate_diff_error` note in the evidence
  log — it never changes the verifier's result.
- `MO_CODEFIX_CANDIDATE_DIFF=0` disables it (default on). Document it in the
  env comment block.

Do not add a payload key: the payload stays byte-identical.

### 2. Tests

- `tests/unit/test_codefix_candidate_diff.py` (new): in a `tmp_path` git repo,
  a modified tracked file plus a new untracked file produce a `candidate.diff`
  that `git apply --check` accepts on a fresh checkout of the base; the repo's
  real index (`git diff --cached --name-only`) is unchanged afterwards; an
  empty change writes no file; the knob off writes nothing; a git failure does
  not raise.
- Run the existing payload-pin tests (see verification) to prove the payload is
  unchanged.

### 3. `tests/integration/test_codefix_candidate_diff_smoke.py` (new) — the smoke test

Run the REAL code-fix test verifier as a subprocess against a scratch repo (the
pattern in `tests/unit/test_replay_antigaming.py`'s strong-pass test) whose fix
adds a new test file; then run `python -m mini_ork.verify.recheck --run-dir
<run_dir> --target-repo <repo>` with a `run_profile.json` naming the pytest
command and a `verifier_test.json` copied from the verifier's output: the
recheck reports `REPRODUCED`.

## Files in scope (touch ONLY these)

- `recipes/code-fix/verifiers/test.py`
- `tests/unit/test_codefix_candidate_diff.py` (new)
- `tests/integration/test_codefix_candidate_diff_smoke.py` (new)

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_codefix_candidate_diff.py tests/unit/test_suite_adequacy.py tests/unit/test_codefix_certify_verifier.py tests/unit/test_replay_antigaming.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_codefix_candidate_diff_smoke.py`
- `python3 -m ruff check --select F,E9 recipes/code-fix/verifiers/test.py tests/unit/test_codefix_candidate_diff.py tests/integration/test_codefix_candidate_diff_smoke.py`

## Done when

1. Every code-fix test-verifier run with a known base writes the exact patch it
   judged (tracked and untracked changes) to `candidate.diff`.
2. The repo's real index is never modified and the verifier payload is
   byte-identical.
3. `recheck` reproduces a run from that file in the smoke.
4. All three verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
