# VF-K9: the fail-to-pass proof must execute the changed lines (shadow, then gate)

## Goal

`mini_ork/verify/changed_lines.py` (merged) reports which changed Python
statements a set of tests executed and which tests executed them, and never
returns a vacuous 100%. The code-fix test verifier proves the `target` level from
per-test OUTCOME overlap (a test passes on the candidate, fails on the base). An
overlap test can fail on the base for a reason unrelated to the change and still
"prove" the fix. TDD-Bench scores a reproduction test as fail-to-pass ×
coverage of the patch's changed lines; this change brings that second factor into
mini-ork.

After a replay pass, the verifier measures the overlap tests with
`changed_lines.measure` and records whether at least one of them executed a
changed statement. It lands in **shadow** (record `would_block`, change
nothing). `MO_CHANGED_LINES=gate` makes the level vector downgrade `target` from
PROVEN to UNVERIFIED (withhold, keep the tree — never REFUTED) when the
measurement is MEASURED and no overlap test touched the change. The mode
recorded in the evidence decides, exactly like the certify terms' gate
(`MO_CODEFIX_CERTIFY`, see `levels.certify_vetoes`).

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R3.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `recipes/code-fix/verifiers/test.py`

- Env comment block at the top: document `MO_CHANGED_LINES` (`shadow` default
  | `gate` | `0`/`off`), `MO_CHANGED_LINES_PYTHON` (interpreter to measure
  with; default: the verifier's own `sys.executable`) and
  `MO_CHANGED_LINES_TIMEOUT_S` (default 300).
- A helper `_measure_changed_lines(rep)` called right after a replay PASS (in
  the `post_rc == 0` branch, after `_run_replay_check()` returns
  `passed: True` and after the flake-registry block), only when the test
  command is a pytest command (the same detection `_replay_applies`/
  `replay_check` use for the pytest path) and the mode is not off:
  `changed_lines.measure(os.getcwd(), <the run's base ref — the same ref the
  replay compares against: `_run_dir_base_ref()`>, sorted(rep["overlap"]),
  python=…, timeout_s=…)`.
- It returns the payload block `{"mode", "status", "reason",
  "statements_changed", "executed_changed", "coverage_ratio",
  "overlap_touching": sorted(set(overlap) & set(tests_touching_change)),
  "would_block": <status == "MEASURED" and statements_changed > 0 and
  overlap_touching is empty>}`. Any exception → `{"mode": <mode>, "status":
  "UNVERIFIED", "reason": "<Type>: <msg>", "would_block": false}`; it never
  fails the verifier.
- Thread the block into the payload as key `changed_lines` through the same
  optional-key path used for `suite_adequacy` / `certify` / `flake_registry`,
  appended after the existing keys. Off mode → key absent, payload byte-identical.
- The verifier's own `pass` and exit code NEVER change because of this block
  (the gate acts in `levels.py`, below).

### 2. `mini_ork/verify/levels.py`

In `derive_levels`, where the `target` level is set PROVEN from
`verifier_test.json`, read `T.get("changed_lines")`: when it is a dict with
`mode == "gate"` and `would_block is True`, set `target` to UNVERIFIED with
reason `"changed-lines: no fail-to-pass test executed a changed statement"`.
Nothing else changes; any other mode or shape leaves `target` as today. A
`REFUTED` is never produced by this rule.

### 3. Tests

- `tests/unit/test_codefix_changed_lines_verifier.py` (new): drive the verifier
  in-process the way `tests/unit/test_replay_antigaming.py` and
  `tests/unit/test_codefix_flake_registry_verifier.py` do, stubbing
  `_run_replay_check` (a passing replay with an overlap) and
  `changed_lines.measure`: shadow + overlap touching → `would_block` false;
  shadow + no overlap test touching → `would_block` true and `pass` unchanged;
  UNVERIFIED measurement → `would_block` false; measure raising → recorded,
  verifier still passes; off → no key; non-pytest command → no measurement.
- `tests/unit/test_levels_changed_lines.py` (new): `derive_levels` on a
  `tmp_path` run dir whose `verifier_test.json` proves `target` — gate +
  would_block → target UNVERIFIED with the reason; shadow + would_block →
  PROVEN; gate + not would_block → PROVEN; malformed `changed_lines` → PROVEN.
  Do NOT edit `tests/unit/test_verify_levels.py`.

### 4. `tests/integration/test_codefix_changed_lines_smoke.py` (new) — the smoke test

Run the REAL code-fix test verifier as a subprocess against a scratch git repo
(copy the pattern of `test_verifier_strong_overlap_passes_as_before` in
`tests/unit/test_replay_antigaming.py`): a committed buggy `calc.add` and a
fail-to-pass test; the fix applied in the working tree;
`MINI_ORK_TEST_CMD="<sys.executable> -m pytest -p no:cacheprovider"`. Assert
the payload has a `changed_lines` block. If `coverage` is importable in
`sys.executable`: `status == "MEASURED"`, `overlap_touching` contains the
fail-to-pass test, `would_block is False`. If not: `status == "UNVERIFIED"`,
`would_block is False`, and the verifier still passes. In both cases the
verifier's `pass` equals the run without the block (`MO_CHANGED_LINES=0`).

## Files in scope (touch ONLY these)

- `recipes/code-fix/verifiers/test.py`
- `mini_ork/verify/levels.py`
- `tests/unit/test_codefix_changed_lines_verifier.py` (new)
- `tests/unit/test_levels_changed_lines.py` (new)
- `tests/integration/test_codefix_changed_lines_smoke.py` (new)

Do NOT touch `mini_ork/verify/changed_lines.py`, `mini_ork/certify/oracle.py`,
`tests/unit/test_verify_levels.py`, any other recipe, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_codefix_changed_lines_verifier.py tests/unit/test_levels_changed_lines.py tests/unit/test_replay_antigaming.py tests/unit/test_codefix_flake_registry_verifier.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_codefix_changed_lines_smoke.py`
- `python3 -m ruff check --select F,E9 recipes/code-fix/verifiers/test.py mini_ork/verify/levels.py tests/unit/test_codefix_changed_lines_verifier.py tests/unit/test_levels_changed_lines.py tests/integration/test_codefix_changed_lines_smoke.py`

## Done when

1. Every code-fix replay pass on a pytest suite records whether its overlap
   tests executed a changed statement, under `changed_lines` in
   `verifier_test.json`.
2. Shadow never changes the verifier's result or the level vector; gate
   downgrades `target` to UNVERIFIED only when the measurement is MEASURED and
   no overlap test touched the change.
3. A missing coverage toolchain, a timeout, or an error is recorded and never
   blocks; off mode is byte-identical.
4. The smoke passes with the real verifier subprocess, with and without
   `coverage` installed.
5. All three verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
