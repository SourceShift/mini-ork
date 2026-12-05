# VF-K4: changed-line coverage instrument with a vacuity guard

## Goal

mini-ork proves the `target` level from per-test OUTCOME overlap (a test passes
on the candidate and fails on the base). Nothing measures whether a test
actually EXECUTED the lines the patch changed, so a test that fails on the base
for an unrelated reason can stand in as proof. TDD-Bench scores a reproduction
test as fail-to-pass × coverage of the patch's changed lines; DeFlaker flags a
failing test that executed no changed line as likely flaky or pre-existing.

This slice builds the instrument only: a standalone, deterministic module that,
given a repo, a base ref and a set of pytest test ids, reports which changed
Python lines are executable statements, which of them ran, and which tests ran
them. It must never report a vacuous 100%: `diff-cover` returns 100% when no
changed line has coverage data, and that is exactly the trap to avoid. Wiring
the instrument into the code-fix verifier and the level vector is the next slice
and is out of scope here.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R3.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/changed_lines.py` (new)

Standard library only at import time (`argparse`, `json`, `os`, `re`,
`subprocess`, `sys`, `tempfile`, `dataclasses`, `pathlib`, `typing`). Start with
`from __future__ import annotations`. `coverage` is used ONLY as a subprocess in
the target interpreter (`<python> -m coverage …`), never imported by this
module. No network, no model.

**Constants**

```python
SCHEMA = "mini-ork.changed-lines/v1"
MEASURED, UNVERIFIED, NOT_APPLICABLE = "MEASURED", "UNVERIFIED", "NOT_APPLICABLE"
DEFAULT_TIMEOUT_S = 300.0
```

**`changed_python_lines(repo: str, base: str) -> dict[str, list[int]]`**

- `git -C <repo> diff -U0 --no-color --no-renames <base> -- '*.py'` → parse each
  `+++ b/<path>` header and each `@@ -a,b +c,d @@` hunk; the changed lines of
  `<path>` are `c .. c+d-1` (`d` defaults to 1; `d == 0` adds nothing). Skip
  `/dev/null` (deleted files).
- Plus every untracked `.py` file
  (`git -C <repo> ls-files --others --exclude-standard -- '*.py'`): all of its
  lines.
- Paths are repo-relative POSIX strings; lines sorted, de-duplicated.
- A git failure raises `ChangedLinesError` (a module exception class).

**`measure(repo, base, test_ids, *, python=None, timeout_s=DEFAULT_TIMEOUT_S) -> dict`**

Returns the report dict (schema below). Steps:

1. `changed = changed_python_lines(repo, base)`. Empty → `NOT_APPLICABLE`,
   reason `"no Python line changed"`.
2. `test_ids` empty → `UNVERIFIED`, reason `"no test ids to measure"`.
3. Toolchain probe: `<python> -c "import coverage, pytest"`. Non-zero →
   `UNVERIFIED`, `"failure_kind": "toolchain"`, reason naming the missing
   module.
4. In a fresh `tempfile.mkdtemp()` (removed afterwards), write a coverage rc
   file:

   ```ini
   [run]
   source = <abs repo>
   dynamic_context = test_function
   data_file = <tmp>/.coverage
   ```

   and run, with `cwd=repo`, env `COVERAGE_RCFILE=<rc>` and
   `PYTHONDONTWRITEBYTECODE=1`:
   `<python> -m coverage run --rcfile=<rc> -m pytest -q -p no:cacheprovider <test_ids…>`.
   A timeout → `UNVERIFIED`, reason `"timeout"`. pytest exit codes 0 and 1 are
   both fine (we measure execution, not pass/fail); exit 5 (no tests collected)
   or any other code → `UNVERIFIED` with the code in the reason.
5. `<python> -m coverage json --rcfile=<rc> --show-contexts -o <tmp>/cov.json`.
   Missing or unparsable JSON → `UNVERIFIED`. If
   `totals.num_statements == 0` → `UNVERIFIED`, reason
   `"coverage recorded no statements"` (the vacuity guard).
6. For each changed `(path, line)`: look the file up in `files` (match on the
   repo-relative path; coverage may key absolute or relative paths — normalise
   both). A line in `executed_lines` is EXECUTED; a line in `missing_lines` is a
   statement that did NOT run; anything else (blank, comment, docstring
   continuation, file absent from the data) is not a statement and is excluded
   from the denominator.
7. `statements_changed == 0` → `NOT_APPLICABLE`, reason
   `"no changed line is an executable statement"`.
8. Otherwise `MEASURED`. Contexts: from the file's `contexts` map
   (`{"<line>": ["<ctx>", …]}`); drop the empty context `""`. A test touches the
   change when its context appears on at least one executed changed line.
   Map a context back to a requested test id when the id's final `::`
   component (with any `[param]` suffix removed) equals the context's last
   dotted component; contexts that map to no id are kept under their raw name.

**Report schema** (every key always present; `None` where not measured):

```json
{
  "schema": "mini-ork.changed-lines/v1",
  "status": "MEASURED | UNVERIFIED | NOT_APPLICABLE",
  "reason": "…",
  "failure_kind": "toolchain | null",
  "base": "<ref>",
  "changed": {"pkg/mod.py": [3, 4]},
  "statements_changed": 2,
  "executed_changed": 1,
  "coverage_ratio": 0.5,
  "executed": {"pkg/mod.py": [3]},
  "not_executed": {"pkg/mod.py": [4]},
  "tests_touching_change": ["tests/test_mod.py::test_a"],
  "tests_not_touching_change": ["tests/test_mod.py::test_b"],
  "tool": {"python": "<path>", "coverage": "<version or null>"}
}
```

`coverage_ratio` is `executed_changed / statements_changed` rounded to 3, and is
`None` unless `status == MEASURED`. It is NEVER 1.0 when nothing was measured.

**CLI** — `python -m mini_ork.verify.changed_lines --repo DIR --base REF
[--test ID ...] [--python PY] [--timeout S] [--out FILE]` prints the report
JSON (and writes it to `--out` when given). Exit `0` for `MEASURED` and
`NOT_APPLICABLE`, `3` for `UNVERIFIED`, `2` for a usage/git error.

The module never writes inside `--repo`: coverage data, rc and JSON live in the
temp dir, and pytest runs with `-p no:cacheprovider`.

### 2. `tests/unit/test_verify_changed_lines_py.py` (new)

Hermetic, no coverage needed: hunk parsing (`+c,d`, `+c`, `+c,0`, multiple
hunks, deleted file, untracked file) using a real `git init` repo in
`tmp_path`; report shaping from a canned `cov.json` dict (factor step 6–8 into a
pure function `_shape(changed, cov_json, test_ids)` so it is unit-testable):
executed vs missing vs non-statement lines, the `statements_changed == 0`
NOT_APPLICABLE case, the `num_statements == 0` UNVERIFIED case, context→test-id
mapping including `[param]` ids; the toolchain-missing path (point `--python` at
an interpreter stub script in `tmp_path` that exits 1); CLI exit codes.

### 3. `tests/integration/test_changed_lines_smoke.py` (new) — the smoke test

Real git, real interpreter, end to end:

- Scratch repo in `tmp_path`: commit `calc.py` (`def add(a, b): return a - b`
  plus an untouched `def mul`) and `test_calc.py` with `test_add` and
  `test_mul`; then change `add` to `return a + b` (uncommitted).
- Run the CLI as a subprocess with `--base HEAD --test test_calc.py::test_add
  --test test_calc.py::test_mul`.
- If `coverage` is importable in `sys.executable`: assert `MEASURED`,
  `statements_changed >= 1`, `executed_changed >= 1`,
  `tests_touching_change == ["test_calc.py::test_add"]`, `test_mul` in
  `tests_not_touching_change`, and the repo's `git status --porcelain` shows
  only the one modified file (nothing written by the instrument).
- If `coverage` is NOT importable: assert exit code 3, `UNVERIFIED`,
  `failure_kind == "toolchain"` — never `MEASURED`, never a ratio.
- A third case: a comment-only change → `NOT_APPLICABLE` when coverage is
  available (skip that case with `pytest.skip` only when coverage is absent).

## Files in scope (touch ONLY these)

- `mini_ork/verify/changed_lines.py` (new)
- `tests/unit/test_verify_changed_lines_py.py` (new)
- `tests/integration/test_changed_lines_smoke.py` (new)

Do NOT touch `recipes/code-fix/verifiers/test.py`, `mini_ork/verify/levels.py`,
`pyproject.toml`, any recipe, or any doc. Wiring is the next slice.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_changed_lines_py.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_changed_lines_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/changed_lines.py tests/unit/test_verify_changed_lines_py.py tests/integration/test_changed_lines_smoke.py`
- `python3 -m mini_ork.verify.changed_lines --help`

## Done when

1. Changed Python lines are parsed exactly from `git diff -U0` plus untracked
   files, against the given base.
2. With coverage available, the report names which changed statements ran and
   which tests ran them; `coverage_ratio` is computed only over executable
   statements.
3. Nothing measured is never a pass: no data, zero statements recorded, zero
   tests, a timeout or a missing toolchain are `UNVERIFIED` (exit 3), and a
   change with no executable statement is `NOT_APPLICABLE`.
4. The instrument writes nothing inside the target repo.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
