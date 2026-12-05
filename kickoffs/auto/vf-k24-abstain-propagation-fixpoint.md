# VF-K24: abstention must propagate to a fixpoint before "unresolved parents" counts a failure

## Goal

`mini_ork/cli/execute.py`'s scheduling loop (`while pending:` — the block that
builds `blocked = []` from parents whose status is in `{"failed", "blocked",
"abstained", "paused"}`) propagates a parent's terminal state to its children
in ONE pass over `pending`, using the statuses as they were at the start of
the pass. A grandchild whose parent is marked `abstained` DURING that pass is
not reconsidered; if nothing else is runnable, the loop then reaches the
defensive `if not ready:` branch, which marks every remaining node `blocked`,
increments `fail_count` with reason "unresolved workflow parents", and the run
ends `fail` and rolls back.

Live incident (2026-12-05, `run-vf-k17c-candidates-driver-20261205223444`,
framework-edit): `spec_test_verifier` correctly abstained → `reviewer` was
skipped as "unverified: parent(s) abstained" → `publisher` fell into
"has unresolved workflow parents" → `execute: 1 node(s) failed`, rollback of a
tree no verifier had refuted. A code-fix run with the same shape did not hit
it only because other runnable nodes kept the outer loop turning.

The comment above the pause-drain block already documents the identical defect
for paused chains ("Pause drain must come BEFORE the `if not ready:` fallback
so a parked node's deep descendants … propagate … instead of falling into the
defensive branch"). Apply the same cure to abstained and failed chains.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

In that loop, make the "blocked" propagation iterate to a fixpoint: repeat the
compute-`blocked` → classify (paused / abstained / blocked-by-failure, exactly
the existing per-node rules and messages) step until a pass adds nothing, and
only then evaluate `if not pending: break`, the pause drain, `ready`, and the
defensive fallback. Classification rules are unchanged: a node whose blockers
are all paused → paused; all abstained → abstained (counts toward
`abstain_count`); any real failure among blockers → blocked (counts toward
`fail_count`). Keep each node's printed line identical to today.

The defensive `if not ready:` fallback stays, unchanged, for genuinely
inconsistent graphs.

## Tests

`tests/unit/test_execute_abstain_propagation.py` (new): drive the executor's
scheduling (find how existing tests exercise it: `git grep -n "parent(s)
abstained" tests/ | head`, and reuse that harness — a compiled workflow with
stubbed node dispatch is the expected shape) with a chain
`implementer → verifier → reviewer → publisher` (plus `rollback` reachable via
`escalates_to`) where the verifier returns the abstain outcome:

- the run ends with `abstain_count == 3` (verifier, reviewer, publisher —
  match whatever the existing counting includes for the abstaining node
  itself), `fail_count == 0`, return code 0, and rollback is NOT run;
- a 4-deep chain behaves the same;
- a verifier that FAILS (real failure) still makes the chain `blocked` with
  `fail_count >= 1` and rc 1 (unchanged);
- a mixed case (one parent abstained, one failed) is blocked (fail-closed,
  unchanged).

## `tests/integration/test_abstain_chain_smoke.py` (new) — the smoke test

Run the real executor entry (`mini_ork.cli.execute` main or the narrowest
public function the existing integration tests use) on a tiny workflow in
`tmp_path` whose verifier node is a script that prints `{"pass": false,
"status": "unverified", "failure_kind": "toolchain"}` and exits 0, followed by a
reviewer and a publisher; assert the run ends abstained (rc 0, no
"unresolved workflow parents" in output, no rollback line).

## Files in scope (touch ONLY these)

- `mini_ork/cli/execute.py`
- `tests/unit/test_execute_abstain_propagation.py` (new)
- `tests/integration/test_abstain_chain_smoke.py` (new)

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_execute_abstain_propagation.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_abstain_chain_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/cli/execute.py tests/unit/test_execute_abstain_propagation.py tests/integration/test_abstain_chain_smoke.py`

## Done when

1. An abstention propagates through any depth of skipped descendants as
   abstention; the run ends abstained (rc 0, edit kept, no rollback).
2. Real failures and mixed failure/abstention blockers behave exactly as
   before.
3. The defensive fallback still fires only for genuinely inconsistent graphs.
4. All three verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
