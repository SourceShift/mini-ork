# VF-K20: a spec test that breaks inside its own harness abstains, it never refutes

## Goal

framework-edit's blind `spec_test_author` writes tests the implementer may not
edit (the tamper fence). When one of those tests is broken in its OWN code, no
implementation can pass it, yet `recipes/framework-edit/verifiers/spec-tests.py`
reports `pass: false, verdict: "fail"`, the contract level is REFUTED, and the
run rolls back a correct implementation. Two live incidents on 2026-12-05, both
confirmed by re-running the suite with only the test bug fixed (all green):

- `run-vf-k3-gen-test-stability-20261205060721`: the test module's own helper
  `def _strengthen(monkeypatch, trees, *, …)` was called as
  `_strengthen(trees, base=…)` at five sites →
  `TypeError: _strengthen() missing 1 required positional argument: 'trees'`
  raised at the call site in the test file.
- `run-vf-k12b-recheck-20261205061621`: the module's fixture helper
  `build_run_dir()` did `Path(tmp) / "run"` then `.mkdir()` with a missing
  parent → `FileNotFoundError`, traceback `test_spec_recheck.py:81: in
  build_run_dir` then stdlib `pathlib`, never reaching the code under test.

The verifier already has `harness_defects()` (`_HARNESS_DEFECT_RES`: fixture
misuse patterns only) and files `spec-test-defect.md` when EVERY failure is a
harness defect, which stops the revise rounds (RB-18). Two gaps:

1. The classifier misses faults raised in the test module's own code (the two
   incidents above).
2. Even when every failure IS a harness defect, the payload still says
   `fail`, so the run refutes and rolls back. mini-ork's rule is that a
   measurement that measured nothing is an abstention: withhold, keep the tree.

Source: `docs/research/2026-12-05-verification-oss-comparison.md` programme,
incidents during its implementation; see also memory note "spec emits UNSAT".

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `recipes/framework-edit/verifiers/spec-tests.py`

**(a) A locality classifier for self-inflicted faults.** Add
`self_inflicted_faults(output: str, spec_dir: str) -> dict[str, str]` returning
`{unit name: reason}` (same unit keys as `harness_defects`). Parse each failure
block of pytest's long traceback (the block starts at the existing
`_TRACEBACK_HEADER_RE` header; frame location lines look like
`<path>:<line>: in <function>` and the block's last location line is
`<path>:<line>: <ExceptionType>`; the `E   <Type>: <message>` line carries the
message). A failure is self-inflicted ONLY when ALL of these hold:

- its exception type is not `AssertionError` (and not `Failed` /
  `pytest.fail`, `XPassed`);
- no frame path in the block is inside the repository being verified but
  outside the spec dir — i.e. every frame is either under `spec_dir` or
  outside the repo (stdlib / site-packages). Resolve paths relative to the
  verifier's cwd before comparing; a frame whose path cannot be resolved counts
  as "inside the repo" (fail safe: not self-inflicted);
- and ONE of:
  1. the type is `NameError`, `SyntaxError`, `IndentationError` or
     `UnboundLocalError`;
  2. the type is `TypeError`, the message matches
     `(\w+)\(\) (missing \d+ required|takes \d+ positional|got an unexpected keyword|got multiple values)`,
     and the named callable is DEFINED in the failing spec file (a
     `def <name>(` line in that file);
  3. the innermost frame located in the spec file belongs to a function whose
     name does not start with `test_` (a helper or fixture defined by the test
     author), and the exception type is one of `FileNotFoundError`,
     `FileExistsError`, `NotADirectoryError`, `IsADirectoryError`,
     `PermissionError`, `KeyError`, `IndexError`, `AttributeError`,
     `TypeError`, `ValueError`.

  Reason text: `"self-inflicted <Type> in <spec file>:<line> (<function>); the
  code under test was never reached"`.

In the existing loop that attaches `harness_defect` to failures (after
`harness = harness_defects(output)`), also attach these reasons for failures
`harness_defects` did not already mark. `result["harness_defects"]` then
includes them, so the existing `spec-test-defect.md` filing logic covers them
unchanged.

**(b) An all-harness-defect suite abstains.** When `all_harness_defects` is
true (the existing variable), the final payload becomes an abstention:
`"pass": false`, `"verdict": "unverified"`, `"status": "unverified"`,
`"failure_kind": "harness"`, plus the existing `harness_defect_report` path.
Keep every other payload key. A suite with at least one failure that is NOT a
harness defect keeps today's `fail` exactly. Read
`docs/architecture/verification-stack.md` §"The canonical abstain contract":
`status: unverified` is the envelope the executor treats as an abstention
whatever the exit code; keep the script's exit code as it is today for a
failing suite (do not invent a new rc).

### 2. Tests

- `tests/unit/test_spec_tests_harness_defects.py`: ADD tests (do not change the
  existing ones) feeding `self_inflicted_faults` realistic pytest long-traceback
  text: the K3 arity case (helper defined in the spec file → self-inflicted);
  the same `TypeError` wording naming a function NOT defined in the spec file
  (e.g. the module under test's `recheck()`) → NOT self-inflicted; the K12b
  `FileNotFoundError` raised under helper `build_run_dir` with only spec-file
  and stdlib frames → self-inflicted; a `FileNotFoundError` raised directly in a
  `test_*` function (the implementation did not write a file) → NOT
  self-inflicted; any frame inside the repo outside the spec dir → NOT
  self-inflicted; `AssertionError` in a helper → NOT self-inflicted; `NameError`
  in a test → self-inflicted.
- Same file: the payload for an all-self-inflicted suite has `verdict ==
  "unverified"`, `status == "unverified"`, `failure_kind == "harness"`; a mixed
  suite keeps `verdict == "fail"`. Drive this through the verifier's
  result/payload functions the way the existing tests in that file do.

### 3. `tests/integration/test_spec_harness_fault_smoke.py` (new) — the smoke test

Real pytest, no model: in `tmp_path`, create a tiny "repo" with a module
`calc.py` and a spec dir containing (1) a test whose helper is called with the
wrong arity, (2) a test whose fixture helper `mkdir()`s under a missing parent,
(3) a correct test that asserts `calc.add(2, 3) == 5` against a correct
`calc.add`. Run pytest exactly the way the verifier does (reuse its argv
builder if importable; otherwise `-rA` with long tracebacks) to capture real
output, feed it to `self_inflicted_faults` and to the payload logic: (1) and (2)
are self-inflicted, (3) passes, the suite is all-harness → `unverified`. Then
break `calc.add` so (3) fails with an `AssertionError`: the suite is mixed →
`fail`.

## Files in scope (touch ONLY these)

- `recipes/framework-edit/verifiers/spec-tests.py`
- `tests/unit/test_spec_tests_harness_defects.py`
- `tests/integration/test_spec_harness_fault_smoke.py` (new)

Do NOT touch `mini_ork/cli/execute.py` (RB-18 already reads the defect report),
`mini_ork/verify/levels.py`, other verifiers, the spec-test-author prompt, or
any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_spec_tests_harness_defects.py tests/unit/test_framework_edit_spec_tests.py tests/unit/test_spec_tests_isolation.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_spec_harness_fault_smoke.py`
- `python3 -m ruff check --select F,E9 recipes/framework-edit/verifiers/spec-tests.py tests/unit/test_spec_tests_harness_defects.py tests/integration/test_spec_harness_fault_smoke.py`

## Done when

1. A spec-test failure whose traceback never leaves the spec file and stdlib —
   a wrong-arity call to the test's own helper, a crash inside a non-`test_*`
   helper, or a NameError/SyntaxError in the test — is recorded as a harness
   defect with a reason naming file, line and function.
2. A failure that touches the code under test, an assertion failure, or a crash
   directly inside a `test_*` body for a missing artefact is never classified
   as a harness defect.
3. A suite whose every failure is a harness defect yields an abstention
   (`verdict`/`status` `unverified`, `failure_kind: harness`), so the run
   withholds and keeps its tree instead of rolling back; a mixed suite still
   fails.
4. The smoke reproduces both 2026-12-05 incident shapes with real pytest.
5. All three verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
