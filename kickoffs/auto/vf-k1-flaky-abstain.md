# VF-K1: a flaky-only replay overlap abstains instead of refuting

## Goal

`mini_ork.certify.oracle.replay_check` re-runs both sides once when the first
fail-to-pass overlap is non-empty (`MO_REPLAY_FLAKE_RERUN`, default on) and keeps
only the tests stable on both runs. When that re-run empties the overlap, the
function today returns `passed: False, unverified: False` with reason
`tests-do-not-exercise-change (flaky: …)`. The code-fix test verifier
(`recipes/code-fix/verifiers/test.py`, the `return emit(False, …)` after
`_run_replay_check()`) emits that as a FAIL, so the run is sent back to the
implementer and finally rolled back — a fix whose proving tests merely flickered
is treated as a wrong fix.

mini-ork's rule is that a measurement that could not settle is an abstention
(UNVERIFIED), never a refutation. This change makes the flaky-only case abstain.
The verifier already routes `unverified: True` to `emit_unverified` (publish
withheld, tree kept, no rollback), so no verifier change is needed.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R2 item 1.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/certify/oracle.py` — `replay_check`

There are two places that build the final "no overlap" result: the pytest path
(the block that computes `flaky = sorted(overlap_1 - (cand_pass & base_fail))`
after `_run(cand_cwd, cand_log + ".2")`) and the structured jest/vitest/go/cargo
adapter path (the block after `_run_once(cand_cwd, cand_log + ".2", …)`). Change
BOTH identically:

- New module-level helper, placed next to `replay_check`:

  ```python
  FLAKY_ABSTAIN_ENV = "MO_REPLAY_FLAKY_ABSTAIN"

  def _flaky_abstain_enabled(environ=None) -> bool:
      """On unless the knob is 0/off/false/no (case-insensitive)."""
  ```

- When `overlap` is empty AND `flaky` is non-empty AND
  `_flaky_abstain_enabled()` is true, return:

  ```python
  {
      "passed": False,
      "reason": "flaky overlap: no fail-to-pass test was stable across the "
                f"flake re-run (flaky: {', '.join(flaky)})",
      "unverified": True,
      "flaky_only": True,
      "replay": info,
  }
  ```

  `info` is the same dict the function already builds (keep every key,
  including `flaky`, `overlap`, `weak_overlap`, `strong_overlap`, and `runner`
  on the structured path).

- Every other outcome is byte-identical to today:
  - overlap empty and `flaky` empty → unchanged `tests-do-not-exercise-change`,
    `unverified: False`;
  - overlap non-empty → unchanged pass (even if `flaky` lists dropped ids);
  - `MO_REPLAY_FLAKE_RERUN=0` → no re-run, `flaky` stays `[]`, unchanged;
  - `MO_REPLAY_FLAKY_ABSTAIN=0` → the old
    `tests-do-not-exercise-change (flaky: …)` refutation, byte-identical.
- Update the `replay_check` docstring: in the "Flake re-run" paragraph, replace
  "If the final overlap is empty the result is ``tests-do-not-exercise-change``
  naming the flaky ids" with the new abstention, name the knob, and say why
  (an unstable overlap measured nothing; abstention withholds the publish and
  keeps the tree).

### 2. `tests/unit/test_replay_antigaming.py`

- `test_flaky_base_failure_empties_overlap`: update to the new contract —
  `passed is False`, `unverified is True`, `flaky_only is True`,
  `replay["flaky"] == ["test_mod.py::test_target"]`, reason contains
  `"flaky overlap"` and the test id.
- Add `test_flaky_abstain_disabled_restores_refutation`: with
  `MO_REPLAY_FLAKY_ABSTAIN=0` and the same `mode="flake"` fake, the result is
  `unverified is False` and the reason starts with
  `"tests-do-not-exercise-change (flaky:"`.
- Add `test_flaky_abstain_knob_parsing`: `_flaky_abstain_enabled` is true for
  unset, `"1"`, `"yes"`, `""`; false for `"0"`, `"off"`, `"FALSE"`, `"no"`.
- Do not change any other test in the file.

### 3. `tests/integration/test_replay_flaky_abstain_smoke.py` (new) — the smoke test

A deterministic end-to-end smoke with REAL `git`, REAL `python -m pytest` and no
fake executable and no model:

- Build two throwaway trees under `tmp_path` (`base/`, `cand/`), each a
  `git init` repo with one committed `calc.py` and one test file
  `test_calc.py::test_target`.
- `base/test_calc.py::test_target` must fail on the FIRST pytest run in that
  tree and pass on every later run. Make that deterministic with a counter file
  OUTSIDE both trees (`tmp_path / "base-runs"`), whose path the test reads from
  an environment variable the smoke sets (e.g. `SMOKE_COUNTER`). `cand/`'s
  `test_target` always passes.
- Call `replay_check(f"{sys.executable} -m pytest -p no:cacheprovider",
  base_cwd=str(base), candidate_cwd=str(cand))` with the real interpreter.
- Assert: `unverified is True`, `flaky_only is True`, `"flaky overlap"` in the
  reason, `replay["flaky"] == ["test_calc.py::test_target"]`.
- Second case in the same file: a base whose `test_target` fails on every run
  → `passed is True` (the stable overlap is unchanged).
- Third case: `MO_REPLAY_FLAKY_ABSTAIN=0` with the flaky base → `unverified is
  False` (old refutation).
- Use `monkeypatch.setenv` for every environment change. Never write outside
  `tmp_path`.

Read the existing fake-pytest fixture and `TEST_CMD` in
`tests/unit/test_replay_antigaming.py` to see how `replay_check` is called and
which pytest output it parses.

## Files in scope (touch ONLY these)

- `mini_ork/certify/oracle.py`
- `tests/unit/test_replay_antigaming.py`
- `tests/integration/test_replay_flaky_abstain_smoke.py` (new)

Do NOT touch `recipes/code-fix/verifiers/test.py`, `mini_ork/verify/levels.py`,
any other module, any recipe, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_replay_antigaming.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_replay_flaky_abstain_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/certify/oracle.py tests/unit/test_replay_antigaming.py tests/integration/test_replay_flaky_abstain_smoke.py`

## Done when

1. A replay whose first-run overlap is emptied by the flake re-run returns
   `unverified: True` and `flaky_only: True`, on both the pytest path and the
   structured-adapter path, with the flaky ids in the reason and in
   `replay["flaky"]`.
2. A replay with no first-run overlap, or with a stable overlap, is
   byte-identical to before this change.
3. `MO_REPLAY_FLAKY_ABSTAIN=0` restores the previous refutation exactly.
4. The integration smoke passes with real git and real pytest: the flaky base
   abstains, the always-failing base passes, the knob-off case refutes.
5. All three verification commands exit 0 and no other test in
   `tests/unit/test_replay_antigaming.py` changed.

## Rules

Edit files directly; do not emit unified diffs. Start new Python files with
`from __future__ import annotations`. Standard library plus pytest only. When the
spec and your preference disagree, the spec wins.
