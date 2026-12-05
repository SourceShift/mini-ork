# VF-K17b2: candidate matrix — isolate untrusted candidate code, and stop one bad id poisoning a row

## Goal

`mini_ork/verify/candidate_matrix.py` (this worktree, commit "feat(verify):
selection-time test matrix…") runs every candidate's proving tests on the base
and on every candidate tree. Candidate trees contain MODEL-WRITTEN code, so the
runner is executing untrusted code. The pre-push review (review 646) blocked the
merge on three high findings and flagged four mediums; all are real:

1. **high** — a single uncollectible test id makes the whole pytest call exit
   non-zero (4/5), and the module then marks EVERY requested id in that tree
   `"error"`, poisoning the tree's whole matrix row.
2. **high** — the candidate-tree pytest subprocess inherits the operator's full
   environment (provider credentials, `MINI_ORK_*` state pointers).
3. **high** — test ids are not confined to the tree: a file part with `../` or
   an absolute path is executed and scored.
4. **medium** — the `-rA` short-summary parser misses real `SKIPPED [n]
   path:line: reason` lines and does not map `XFAIL`/`XPASS`.
5. **medium** — parsing stdout lets a candidate's own test output print
   `PASSED <id>` and fabricate a status.

Fix all five. Keep the public API (`overlap_tests`, `run_tests`, `build`,
`build_from_run_dirs`, the CLI) and the output document's shape unchanged.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. Untrusted-code environment (finding 2)

`run_tests` runs pytest with `mini_ork.verify.test_env.scrubbed_test_env()`
(the helper the code-fix independent check already uses for model-written
probes), then additionally removes every `MO_*` and `MINI_ORK_*` variable and
sets `PYTHONDONTWRITEBYTECODE=1`. Nothing from the caller's environment that
names a credential or mini-ork state reaches a candidate's test process.

### 2. Ids confined to the tree (finding 3)

Before anything runs, validate each id's file part (the text before the first
`::`): it must be a relative path with no `..` segment, and
`os.path.realpath(os.path.join(tree, file))` must lie inside
`os.path.realpath(tree)`. An id that fails gets status `"invalid"` (add it to
`STATUSES`) in that tree and is NEVER passed to pytest.

### 3. Statuses from JUnit XML, not stdout (findings 4 and 5)

Run pytest with `--junitxml=<tmp>/r.xml -o junit_family=xunit1` (the XML file
in a `tempfile.mkdtemp()` directory OUTSIDE the tree, removed afterwards) and
derive statuses ONLY from the XML: a `<testcase>` with a `<failure>` child →
`"failed"`; `<error>` → `"error"`; `<skipped>` → `"skipped"` (an xfail shows up
as skipped with `type="pytest.xfail"` → `"xfail"`); no child → `"passed"`
(an XPASS in non-strict mode is a pass; record `"xpass"` when the testcase
carries the xpass marker pytest writes, else `"passed"`). Map a testcase to the
requested id by its `file` attribute (xunit1) and its `name` (parameters
included) plus the class name when the id has one. Stdout is used for nothing
but the evidence tail. Remove the `-rA` summary parser or keep it only as an
unused helper — the decision must not read stdout.

### 4. One bad id must not poison the row (finding 1)

Group the valid ids by file and run ONE pytest per file. If that call's XML is
missing or the exit code is not 0/1 (e.g. 4 collection/usage error, 5 no tests
collected, or a crash), rerun that file's ids ONE AT A TIME; an id whose
single-id run still yields no testcase in the XML gets `"missing"` (exit 4/5) or
`"error"` (anything else). Ids in other files are unaffected. A timeout on a
per-file run marks that file's ids `"error"` without rerunning (the budget is
spent), and the per-id reruns share the same per-call timeout.

### 5. Tests

`tests/unit/test_candidate_matrix.py`: ADD tests (update an existing assertion
only where it encoded the old poisoning or stdout parsing, with a comment):
the scrubbed environment (a fake credential env var and `MINI_ORK_HOME` are not
visible to the test process — assert via a test that writes `os.environ` to a
file in `tmp_path`); `../x.py::t`, `/abs/x.py::t` and a symlink escaping the
tree → `"invalid"` and never executed; JUnit XML parsing for pass, failure,
error, skipped, xfail, xpass, parametrised ids; a test that PRINTS
`PASSED other.py::t` cannot change `other.py::t`'s status; one uncollectible id
in file A leaves file B's statuses intact and the other ids in file A measured
via the per-id fallback.

`tests/integration/test_candidate_matrix_smoke.py`: keep the median smoke and
add one tree containing a test file with a syntax error alongside the valid
files: the other ids in that tree still get real statuses, and `select.rank`
still picks the correct candidate.

## Files in scope (touch ONLY these)

- `mini_ork/verify/candidate_matrix.py`
- `tests/unit/test_candidate_matrix.py`
- `tests/integration/test_candidate_matrix_smoke.py`

Do NOT touch `mini_ork/verify/test_env.py` (import only), `select.py`, or any
other file.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_candidate_matrix.py tests/unit/test_verify_select.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_candidate_matrix_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/candidate_matrix.py tests/unit/test_candidate_matrix.py tests/integration/test_candidate_matrix_smoke.py`

## Done when

1. Candidate test processes never see provider credentials or `MO_*` /
   `MINI_ORK_*` variables.
2. An id that escapes its tree is `invalid` and never executed.
3. Statuses come only from pytest's JUnit XML; printed text cannot fabricate a
   status; skipped/xfail/xpass are mapped.
4. One uncollectible id affects only itself; other ids in the same tree keep
   real statuses.
5. All three verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
