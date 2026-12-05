# VF-K23: three integration bugs a real code-fix run exposed

## Goal

A real `mini-ork run code-fix` (`run-vf-e2e-20261205224617`, level gate
pass, reviewer approved) exercised the new instruments end to end and exposed
three bugs their unit/smoke fixtures hid, because the fixtures used idealised
shapes instead of the real ones:

1. **Attestation on the publish path never works.** The publisher calls
   `attestation.attest_run(run_dir, …)` before the run-level `verdict.json` /
   `run-verdict.json` exists, so it fails with `AttestationError: no verdict in
   <run_dir>: expected run-verdict.json or verdict.json` (written to
   `attest-error.json`). The publisher already HOLDS the level report it just
   gated on (`rep = _levels.level_report(run_dir, task_class)` — keys `levels`,
   `levels_required`, `levels_reasons`, `levels_decision`, …).
2. **`recheck` cannot read a real `verifier_test.json`.** Real code-fix
   verifier files start with log lines (`[test] cmd: …`) and end with one JSON
   object line; `recheck` does a plain `json.load` and returns UNVERIFIED
   "unreadable verifier_test.json".
3. **Facts-only reviewer inputs drop real facts.** The engine-normalised
   `implementer-summary.json` has keys `status`, `worktree_path`,
   `files_changed`, `implementation_log` (a PATH to the implementer's narrative
   log), `touched_files`, `ready_for_tier1`. `narrative.FACT_KEYS` does not
   list `touched_files` or `worktree_path`, so facts mode redacted those facts.
   Redacting `implementation_log` (the pointer to the narrative) is correct and
   must stay.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/certify/attestation.py` + `mini_ork/cli/publisher.py`

- `build_statement(run_dir, *, target_repo=None, now=None, verdict=None)` and
  `attest_run(run_dir, *, home, target_repo=None, environ=None, verdict=None)`:
  when `verdict` (a dict) is given, use it as the verdict source instead of
  reading `run-verdict.json` / `verdict.json`; the predicate's level fields are
  copied from it exactly as from the file. When it is `None`, behaviour is
  unchanged (file required).
- `publisher._attest(run_dir, target, decision)` gains a `verdict` argument and
  passes it through. At both call sites pass the publisher's level report
  (`rep`) — the same dict the level gate decided on. Where `rep` is not in
  scope at a call site, compute it with `_levels.level_report(run_dir,
  task_class)` inside the existing try/except.

### 2. `mini_ork/verify/recheck.py`

Read `verifier_test.json` (and `run_profile.json`, for safety) with a tolerant
reader: the LAST line that parses as a JSON object wins; a whole-file JSON
object is also accepted. Reuse `mini_ork.verify.select.read_tolerant_json` if
it fits; otherwise add an equivalent private helper. Unreadable after that →
the existing UNVERIFIED reason.

### 3. `mini_ork/review/narrative.py`

Add `"touched_files"` and `"worktree_path"` to `FACT_KEYS` (after
`files_changed`). Leave `implementation_log` out on purpose and say why in a
comment (it points at the implementer's own narrative log).

### 4. Tests — reproduce the REAL shapes

- `tests/unit/test_publisher_attest.py`: ADD a test where the run dir has NO
  `verdict.json`/`run-verdict.json` and the publisher publishes on the level
  gate → `verdict.intoto.jsonl` exists and `attestation verify` accepts it, and
  no `attest-error.json` is written (`pytest.importorskip("cryptography")`).
- `tests/unit/test_certify_attestation_py.py`: ADD `build_statement(…,
  verdict={…})` with no verdict file uses the dict's levels verbatim.
- `tests/unit/test_verify_recheck_py.py`: ADD a `verifier_test.json` whose
  content is two `[test] …` log lines followed by the JSON object → the
  original verdict is read (not UNVERIFIED).
- `tests/unit/test_review_narrative.py`: ADD the real summary shape above →
  facts keep `status`, `files_changed`, `touched_files`, `worktree_path`,
  `ready_for_tier1`; `_redacted == ["implementation_log"]`.
- Do not edit existing assertions.

### 5. `tests/integration/test_realrun_shapes_smoke.py` (new) — the smoke test

One file, three cases, all built from the real shapes quoted above (no model):
the publisher attests a run dir with no verdict file and the envelope verifies;
`recheck` on a scratch repo whose `verifier_test.json` has leading log lines
returns `REPRODUCED`; facts mode on the real implementer-summary keeps
`touched_files`.

## Files in scope (touch ONLY these)

- `mini_ork/certify/attestation.py`
- `mini_ork/cli/publisher.py`
- `mini_ork/verify/recheck.py`
- `mini_ork/review/narrative.py`
- `tests/unit/test_publisher_attest.py`
- `tests/unit/test_certify_attestation_py.py`
- `tests/unit/test_verify_recheck_py.py`
- `tests/unit/test_review_narrative.py`
- `tests/integration/test_realrun_shapes_smoke.py` (new)

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_publisher_attest.py tests/unit/test_certify_attestation_py.py tests/unit/test_verify_recheck_py.py tests/unit/test_review_narrative.py tests/unit/test_reviewer_inputs_facts_mode.py tests/unit/test_publisher_waivers.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_realrun_shapes_smoke.py tests/integration/test_publisher_attest_smoke.py tests/integration/test_recheck_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/certify/attestation.py mini_ork/cli/publisher.py mini_ork/verify/recheck.py mini_ork/review/narrative.py tests/integration/test_realrun_shapes_smoke.py`

## Done when

1. A run that publishes on the level gate ends with a valid signed envelope even
   though no verdict file exists yet.
2. `recheck` reads real `verifier_test.json` files with leading log lines.
3. Facts-only reviewer inputs keep every engine-written fact and withhold only
   the narrative pointer.
4. All three verification commands exit 0 and no existing assertion changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
