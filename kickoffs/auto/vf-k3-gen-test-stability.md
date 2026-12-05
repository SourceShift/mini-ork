# VF-K3: generated tests must be stable before they count as evidence

## Goal

Two places in the code-fix path admit a test a model wrote after running it ONCE
per side:

- `mini_ork/gates/suite_strengthen.py::strengthen` runs each admissible
  generated test once on the candidate (`runner.run_in(candidate_dir, src)`) and
  once on the base, then classifies it `target` / `preserve` / `candidate_red`.
- `mini_ork/certify/codefix_terms.py::_discrimination_slot` runs the sealed
  independent check once on the base and once on the candidate and can return
  `REFUTED` ("still fails on the patch") from that single pair.

A flaky generated test can therefore be admitted as evidence, or refute a correct
patch, on one unlucky run. TestGen-LLM admits a generated test only after 5
stable runs; FlakeFlagger shows a handful of reruns finds only a fraction of
flaky tests. This change requires the same outcome on `k` repeated runs per side
before either function counts the result, and records instability as its own
outcome — never as a pass, never as a refutation.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R2 item 2.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. Shared knob — in `mini_ork/certify/codefix_terms.py`

```python
GENERATED_TEST_RUNS_ENV = "MO_GENERATED_TEST_RUNS"
GENERATED_TEST_RUNS_DEFAULT = 3

def generated_test_runs(environ=None) -> int:
    """Repeated runs per side for a model-written test; clamp 1..10.

    Unset or blank → 3. A non-integer → 3 (never raise: this runs inside a
    verifier). 1 restores the single-run behaviour exactly.
    """

def stable_status(statuses: list[str]) -> str | None:
    """The common status when every run agrees, else None."""
```

`suite_strengthen.py` imports both from `codefix_terms` (it already imports that
module). Do not add a second knob.

### 2. `codefix_terms._discrimination_slot`

Keep its contract and docstring rules; add repetition:

- Run the PoC on the base `k = generated_test_runs()` times. If the runs
  disagree (`stable_status(...) is None`), return
  `{"verdict": None, "state": "unmeasured", "reason": "check unstable on base",
  "base": "unstable", "base_statuses": [...], "runs": k}`.
- A harness outcome on ANY base run (`evidence.broken_probe` non-None, or a
  status that is not `passed`/`failed`) keeps today's `unmeasured` result.
- The existing "base passed" branches apply only when all `k` base runs passed.
- Run the candidate `k` times the same way. Disagreement → `unmeasured`,
  reason `"check unstable on candidate"`, `"candidate": "unstable"`,
  `"candidate_statuses": [...]`. `REFUTED` (`_DISC_STILL_FAILS`) is returned
  only when all `k` candidate runs failed and none is a harness fact. The
  "fails on base, passes on the patch" success needs all `k` candidate runs to
  pass coherently.
- Every returned dict gains `"runs": k`. With `k == 1` every key except `runs`
  is identical to today's output.

### 3. `suite_strengthen.strengthen`

In the classification loop, for each admissible block:

- Run on the candidate `k` times. Disagreement → `rec["kind"] = "unstable"`,
  `rec["candidate_statuses"] = [...]`, not added to `pending`, `continue`.
- Run on the base `k` times. Disagreement → `rec["kind"] = "unstable"`,
  `rec["base_statuses"] = [...]`, not added to `pending`, `continue`.
- Otherwise `rec["on_candidate"]` / `rec["on_base"]` are the stable statuses and
  the rest of the loop is unchanged.
- `unstable` is never admitted (it is not in `("target", "preserve")`).
- Add `"runs": k` to the record `strengthen` returns (beside the existing twelve
  keys) and document `unstable` in the module docstring's list of kinds.
- The existing wall budget still bounds everything: the runner's `deadline`
  makes extra runs return `no_run` once the budget is spent, which is a harness
  status and therefore `abstained`, not `unstable`.

### 4. Tests

- `tests/unit/test_codefix_terms_stability.py` (new): a fake runner whose
  `run_test` returns scripted `ExecOutcome`s per call. Cover: `k=3` base
  `[failed, passed, failed]` → unmeasured `check unstable on base`; base all
  failed and candidate `[passed, failed, passed]` → unmeasured `check unstable
  on candidate` (NOT `REFUTED`); base all failed and candidate all failed →
  `REFUTED`; base all failed and candidate all passed → success; `k=1`
  reproduces the previous single-run outputs (plus `runs`);
  `generated_test_runs` parsing (unset→3, `"5"`→5, `"0"`→1, `"99"`→10,
  `"x"`→3); `stable_status`.
- `tests/unit/test_suite_strengthen.py`: add tests that an admissible block
  whose candidate runs disagree is `unstable` and not admitted, the same for
  base disagreement, and that `MO_GENERATED_TEST_RUNS=1` leaves the existing
  tests' expectations untouched. Do not edit existing assertions; if an
  existing test now runs a fake runner `k` times, set
  `MO_GENERATED_TEST_RUNS=1` in that test rather than changing its assertions.

### 5. `tests/integration/test_generated_test_stability_smoke.py` (new) — the smoke test

Deterministic, real `python -m pytest`, no model, no fake runner:

- Two scratch trees under `tmp_path` (`base/`, `cand/`) holding a `calc.py`;
  `cand/` has the fix.
- Use the real `codefix_terms.LocalTreeRunner(str(base), str(cand))`.
- A flaky PoC: a test whose outcome alternates per run using a counter file in
  `tmp_path` whose path comes from an environment variable. NOTE:
  `LocalTreeRunner.run_in` strips `MO_*` variables, so name it without that
  prefix (e.g. `SMOKE_COUNTER`). Assert `_discrimination_slot` returns
  `state == "unmeasured"` with an `unstable` reason under `k=3`.
- A stable PoC (fails on base, passes on candidate every time) → the success
  result (`verdict is None`, no `state` key, reason
  `"check fails on base and passes on the patch"`).
- `monkeypatch.setenv` for every environment change; nothing written outside
  `tmp_path`.

## Files in scope (touch ONLY these)

- `mini_ork/certify/codefix_terms.py`
- `mini_ork/gates/suite_strengthen.py`
- `tests/unit/test_codefix_terms_stability.py` (new)
- `tests/unit/test_suite_strengthen.py`
- `tests/unit/test_codefix_strengthen_verifier.py` (only to set
  `MO_GENERATED_TEST_RUNS=1` in a test whose fake runner now runs `k` times;
  never change an assertion)
- `tests/integration/test_generated_test_stability_smoke.py` (new)

Do NOT touch `recipes/code-fix/verifiers/test.py`, `mini_ork/certify/oracle.py`,
`mini_ork/verify/levels.py`, any recipe, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_codefix_terms_stability.py tests/unit/test_suite_strengthen.py tests/unit/test_codefix_strengthen_verifier.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_generated_test_stability_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/certify/codefix_terms.py mini_ork/gates/suite_strengthen.py tests/unit/test_codefix_terms_stability.py tests/unit/test_suite_strengthen.py tests/integration/test_generated_test_stability_smoke.py`

## Done when

1. An independent check whose base or candidate runs disagree across `k` runs is
   `unmeasured` with an `unstable` reason; it is never `REFUTED` and never a
   success.
2. A generated strengthening test whose runs disagree on either side is
   recorded `unstable` and is never admitted.
3. `MO_GENERATED_TEST_RUNS=1` reproduces today's results (only the added `runs`
   key differs).
4. The integration smoke passes with real pytest: the flaky PoC is unmeasured,
   the stable PoC succeeds.
5. All three verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. Start new Python files with
`from __future__ import annotations`. Standard library plus pytest only. When the
spec and your preference disagree, the spec wins.
