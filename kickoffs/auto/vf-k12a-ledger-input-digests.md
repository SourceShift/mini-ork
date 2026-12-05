# VF-K12a: evidence-ledger rows bind the inputs, not only the git tree

## Goal

`mini_ork/verify/evidence_ledger.py` voids a verdict row whose `tree` (a
`git write-tree` hash of the working tree) differs from the tree being
published. That catches edited code, but not a changed toolchain or a changed
lockfile: the same tree verified under a different Python, a different
`uv.lock`, or a different sandbox image is a different experiment. Bazel reports
`NO STATUS` when a cached test result's inputs changed; mini-ork should treat
such a row the same way — void, never valid.

This change adds an `inputs` digest to every ledger row and makes
`valid_rows`/`publish_gate` void rows whose inputs differ from the current ones.
It changes nothing while `MO_EVIDENCE_LEDGER` is `0` (the default).

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R6 item 1.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/evidence_ledger.py`

```python
LOCKFILE_NAMES = ("uv.lock", "poetry.lock", "Pipfile.lock", "requirements.txt",
                  "requirements-dev.txt", "package-lock.json", "pnpm-lock.yaml",
                  "yarn.lock", "Cargo.lock", "go.sum", "Gemfile.lock")
INPUTS_UNAVAILABLE = "inputs_unavailable"
```

- `input_digests(target_repo: str, *, environ=None, python=None) -> dict` —
  deterministic, never raises:
  `{"python": "<major.minor.micro of the interpreter that will run the tests:
  `python` arg or sys.executable>", "lockfiles": {"<name>": "<sha256>"} for each
  name in LOCKFILE_NAMES present at the repo root, "sandbox_image": the value of
  `MO_SANDBOX_IMAGE` or null, "sandbox_backend": the value of
  `MO_SANDBOX_BACKEND` or null}`.
- `inputs_digest(inputs: dict) -> str` — sha256 hex of the canonical JSON
  (`sort_keys=True, separators=(",", ":")`).
- `append_row(...)` gains a keyword-only `inputs: dict | None = None`. When
  given, the row stores `"inputs": inputs` and `"inputs_digest":
  inputs_digest(inputs)`. When `None`, the row is byte-identical to today's.
- `valid_rows(rows, tree, inputs_digest=None)` — unchanged when
  `inputs_digest is None`. Otherwise a row is valid only when its `tree`
  matches AND (it has no `inputs_digest` key — a legacy row — OR its
  `inputs_digest` equals the argument).
- `publish_gate(...)`: compute the current `input_digests(target_repo)` once,
  pass its digest to `valid_rows`, and when rows were voided ONLY because their
  inputs differ (their tree matched), report the reason `inputs_changed` (a new
  constant) in the gate report alongside the existing reasons. The gate's
  pass/fail rules are otherwise unchanged.

### 2. `mini_ork/cli/execute_handlers.py`

At the single `_el.append_row(...)` call site (search for
`_el.append_row(ctx.run_dir_eff or ctx.run_dir, ac_id=ac_id, probe=script,`),
pass `inputs=_el.input_digests(<the same target repo the tree hash was computed
from>)`. Compute it once per call; wrap it so any exception yields
`inputs=None` (the row then stays legacy-shaped). Change nothing else in the
file.

### 3. Tests

- `tests/unit/test_evidence_ledger_inputs.py` (new): `input_digests` on a
  `tmp_path` repo with and without lockfiles; digest stability under key order;
  `append_row` with and without `inputs` (without → byte-identical keys to
  today); `valid_rows` with matching / differing / absent `inputs_digest`;
  `publish_gate` reporting `inputs_changed` when a lockfile changed between the
  row and the gate (tree unchanged) — build the run dir and repo in `tmp_path`.
- Do not edit existing evidence-ledger tests; run them (see verification).

### 4. `tests/integration/test_ledger_inputs_smoke.py` (new) — the smoke test

Real git, real files, no model: in a `tmp_path` repo with a committed `uv.lock`,
append a row via `append_row(..., tree=tree_hash(repo), inputs=input_digests(repo))`,
assert `publish_gate` (with `MO_EVIDENCE_LEDGER=1`) accepts the row; then
modify `uv.lock` in a way that leaves the tree identical (commit the new lockfile
content AND set the row's tree to the new tree hash, but keep the old inputs
digest) — assert the row is now void with reason `inputs_changed`.

## Files in scope (touch ONLY these)

- `mini_ork/verify/evidence_ledger.py`
- `mini_ork/cli/execute_handlers.py`
- `tests/unit/test_evidence_ledger_inputs.py` (new)
- `tests/integration/test_ledger_inputs_smoke.py` (new)

Do NOT touch `mini_ork/cli/publisher.py`, `recipes/`, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_evidence_ledger_inputs.py tests/unit/test_evidence_ledger.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_ledger_inputs_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/evidence_ledger.py mini_ork/cli/execute_handlers.py tests/unit/test_evidence_ledger_inputs.py tests/integration/test_ledger_inputs_smoke.py`

## Done when

1. Every ledger row written by the executor records the toolchain, lockfile and
   sandbox inputs and their digest.
2. A row whose tree matches but whose inputs differ is void, and the gate
   reports `inputs_changed`.
3. Legacy rows without `inputs_digest` keep today's validity, and with
   `MO_EVIDENCE_LEDGER=0` nothing changes.
4. The smoke passes with a real git repo.
5. All three verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
