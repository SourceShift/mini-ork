# VF-K17b: the selection-time test matrix (every candidate's tests on every candidate)

## Goal

`mini_ork/verify/select.py` (merged) ranks candidate patches and accepts an
optional discrimination `matrix[test_id][candidate_id] = "passed" | "failed" |
…`: a test that some candidates pass and others fail "discriminates", and each
candidate gets a vote per discriminating test it passes. Nothing builds that
matrix yet. CodeMonkeys showed where it comes from: run every candidate's
tests against the base and against every other candidate, side by side —
random pick 45.8% → 57.4% on SWE-bench Verified. R2E-Gym found that fewer than
20% of generated tests actually separate candidates, so the matrix must also
report how many do.

This slice builds the matrix producer as a deterministic module: given the base
tree, N candidate trees and the pytest test ids each candidate's run proved with
(its replay `overlap`), run the union of those tests in every tree and emit the
matrix plus distinguishability statistics. Spawning the candidates is the next
slice.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R1.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/candidate_matrix.py` (new)

Standard library only; `from __future__ import annotations`. No model. Reuse
`mini_ork.verify.select.read_tolerant_json` to read `verifier_test.json`.

```python
SCHEMA = "mini-ork.candidate-matrix/v1"
DEFAULT_TIMEOUT_S = 300.0
STATUSES = ("passed", "failed", "error", "skipped", "missing")
```

- `overlap_tests(run_dir) -> list[str]` — sorted, de-duplicated
  `replay.overlap` from the run's `verifier_test.json` (tolerant parse); `[]`
  when absent.
- `run_tests(tree: str, test_ids: list[str], *, python=None,
  timeout_s=DEFAULT_TIMEOUT_S) -> dict[str, str]` — one
  `<python> -m pytest -rA -p no:cacheprovider -q <ids…>` in `cwd=tree` with
  `PYTHONDONTWRITEBYTECODE=1`; parse the `-rA` short summary lines
  (`PASSED <id>`, `FAILED <id>`, `ERROR <id>`, `SKIPPED …`) into
  `{test_id: status}`; an id pytest did not report is `"missing"` (e.g. the
  file does not exist in that tree). A timeout or a pytest exit code other than
  0/1/5 marks every requested id `"error"`. Never writes inside `tree` beyond
  what pytest itself does with `-p no:cacheprovider`.
- `build(base_tree, candidates: dict[str, tuple[str, list[str]]], *,
  python=None, timeout_s=DEFAULT_TIMEOUT_S) -> dict` — `candidates` maps
  candidate id → (tree path, its overlap test ids). Let `tests` = sorted union
  of all overlap ids. Run them in `base_tree` and in every candidate tree.
  Return:

  ```json
  {
    "schema": "mini-ork.candidate-matrix/v1",
    "tests": ["t::a"],
    "base": {"t::a": "failed"},
    "matrix": {"t::a": {"c1": "passed", "c2": "failed"}},
    "discriminating": ["t::a"],
    "distinguishability": 1.0,
    "base_failing": ["t::a"],
    "toxic": [],
    "origin": {"t::a": ["c1"]}
  }
  ```

  `discriminating` = tests passed by ≥1 candidate and failed by ≥1 candidate
  (only `passed`/`failed` count). `distinguishability` = discriminating /
  tests (None when there are no tests). `base_failing` = tests that fail on the
  base (the fail-to-pass anchor). `toxic` = tests that PASS on the base but FAIL
  on every candidate that ran them (a test no candidate can satisfy and the base
  already satisfied — R2E-Gym's "toxic" shape). `origin` = which candidates'
  runs contributed each test. The `matrix` shape is exactly what
  `select.rank(…, matrix=…)` consumes.
- `build_from_run_dirs(base_tree, run_dirs: dict[str, tuple[str, str]], **kw)`
  — convenience: `run_dirs` maps id → (tree, run_dir); it reads each run dir's
  overlap with `overlap_tests` and calls `build`.

**CLI** — `python -m mini_ork.verify.candidate_matrix --base TREE
--candidate ID=TREE:RUN_DIR [--candidate …] [--python PY] [--timeout S]
[--out FILE]` prints the document. Exit `0`, `2` on usage error.

### 2. `tests/unit/test_candidate_matrix.py` (new)

`-rA` summary parsing (passed/failed/error/skipped, parametrised ids with
brackets and spaces, a missing id); `discriminating`, `distinguishability`,
`toxic`, `base_failing` and `origin` on hand-built status dicts (factor the
statistics into a pure function `_stats(base, matrix, origin)`); `overlap_tests`
on a `verifier_test.json` with leading log lines; timeout and odd exit codes →
`error`; CLI parsing.

### 3. `tests/integration/test_candidate_matrix_smoke.py` (new) — the smoke test

Real git + real pytest, no model: a base repo in `tmp_path` with
`calc.median(xs)` buggy for even lengths, plus three candidate trees (plain
copies, not worktrees): C1 correct; C2 special-cases `[1, 2, 3, 4]` only; C3
averages the two middle values but breaks odd lengths. Each candidate tree has
its own test file proving its fix (`test_c1.py::test_even`,
`test_c2.py::test_exact`, `test_c3.py::test_even_avg`, plus one odd-length test
in C1's file). Write fake run dirs whose `verifier_test.json` lists those ids as
`replay.overlap`. Because each test file exists only in its own candidate tree,
copy every candidate's test files into every tree first (the module runs the
union; a missing file is `missing`, which the smoke must also exercise once by
NOT copying one file into one tree). Assert: C1 passes every test; C2 fails
C1's and C3's general tests; the odd-length test discriminates C3;
`distinguishability > 0`; then feed the matrix to `select.rank` with candidates
loaded from the fake run dirs and assert C1 wins.

## Files in scope (touch ONLY these)

- `mini_ork/verify/candidate_matrix.py` (new)
- `tests/unit/test_candidate_matrix.py` (new)
- `tests/integration/test_candidate_matrix_smoke.py` (new)

Do NOT touch `mini_ork/verify/select.py` (import from it only), any recipe, or
any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_candidate_matrix.py tests/unit/test_verify_select.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_candidate_matrix_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/candidate_matrix.py tests/unit/test_candidate_matrix.py tests/integration/test_candidate_matrix_smoke.py`
- `python3 -m mini_ork.verify.candidate_matrix --help`

## Done when

1. The module runs the union of every candidate's proving tests on the base and
   on every candidate tree and returns a matrix in the shape `select.rank`
   consumes.
2. It reports which tests discriminate, the distinguishability ratio, the
   fail-to-pass anchors on the base, and toxic tests.
3. Missing test files, timeouts and pytest errors are recorded as statuses,
   never as passes.
4. The smoke ranks a correct median fix above an input-special-casing fix and a
   parity-breaking fix using only executed tests.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
