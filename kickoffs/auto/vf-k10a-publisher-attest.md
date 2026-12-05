# VF-K10a: the publisher signs every finished run's verdict

## Goal

`mini_ork/certify/attestation.py` (merged) builds an in-toto Statement whose
predicate carries a run's three-valued level vector, bound to the patch digest
and the git tree, signs it in a DSSE envelope (local Ed25519 key by default,
vault key in the secure tier), and adds a SLSA VSA line only for a published
run. Nothing calls it yet, so no run is attested. This change makes the
publisher attest every run it decides on — published AND withheld — after the
decision, without ever changing that decision.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R5.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/cli/publisher.py`

```python
ATTEST_ENV = "MO_ATTEST"   # on (default) | 0/off/false/no
ATTEST_ERROR_FILE = "attest-error.json"
```

- Add `_attest(run_dir, target, decision) -> None`: when `MO_ATTEST` is not
  off and `run_dir` is set, call
  `attestation.attest_run(run_dir, home=<MINI_ORK_HOME via context_env,
  default ".mini-ork">, target_repo=target or None)`. Print one line:
  `  [ok] publisher: verdict attested → <path>` on success. ANY exception
  (including `AttestationError` for a missing vault key or missing
  `cryptography`) is caught: write `<run_dir>/attest-error.json` `{"error":
  "<Type>: <msg>", "decision": decision, "signer": <MO_ATTEST_SIGNER or
  "local">}` and print `  [warn] publisher: attestation failed (<msg>) —
  decision unchanged`. It never raises and never changes a return value.
- Call `_attest` at exactly two points in `publisher_node`:
  1. the level-vector `abstain` withhold path (the branch that returns
     `0, "levels_unverified"` after `_record_publish_abstain`) — call it
     immediately BEFORE that return, with `decision="withhold"`;
  2. the successful publish path — immediately before the function returns its
     success tuple after the commit/delivery has completed (find the final
     success return of `publisher_node`), with `decision="publish"`.
  Do not attest the `refute` path (it rolls back; there is no tree to bind) or
  the early toolchain-abstention return.
- `target` is the same target root the publisher already resolves for probe
  validity (`load_run_roots(run_dir).target` or `MO_TARGET_CWD`); reuse that
  logic, do not invent a new one.

### 2. Tests

`tests/unit/test_publisher_attest.py` (new), using the publisher test harness
the existing tests use (`git grep -n "levels_unverified" tests/unit | head`):

- withheld run with `MO_ATTEST` unset → `verdict.intoto.jsonl` exists in the
  run dir with exactly one line, the return value is unchanged;
- `MO_ATTEST=0` → no envelope, no error file, return value unchanged;
- `attest_run` monkeypatched to raise → `attest-error.json` written, return
  value unchanged, nothing raised;
- `pytest.importorskip("cryptography")` for the tests that really sign.

### 3. `tests/integration/test_publisher_attest_smoke.py` (new) — the smoke test

Drive `publisher_node` (or the narrowest public entry the existing publisher
tests use) on a realistic `tmp_path` run dir whose level vector abstains
(`target` UNVERIFIED), with `MINI_ORK_HOME` in `tmp_path` and a real git target
repo: the run is withheld exactly as before, and `python -m
mini_ork.certify.attestation verify --envelope <run_dir>/verdict.intoto.jsonl
--pubkey-file <home>/keys/certify-ed25519.pub --run-dir <run_dir>` exits 0.
Then `MO_ATTEST_SIGNER=vault` with no key → the run is still withheld exactly as
before and `attest-error.json` names the missing secret.

## Files in scope (touch ONLY these)

- `mini_ork/cli/publisher.py`
- `tests/unit/test_publisher_attest.py` (new)
- `tests/integration/test_publisher_attest_smoke.py` (new)

Do NOT touch `mini_ork/certify/attestation.py`, `mini_ork/verify/levels.py`,
`mini_ork/cli/main.py`, any recipe, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_publisher_attest.py tests/unit/test_publisher_waivers.py tests/unit/test_certify_attestation_py.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_publisher_attest_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/cli/publisher.py tests/unit/test_publisher_attest.py tests/integration/test_publisher_attest_smoke.py`

## Done when

1. Every run the publisher publishes or withholds on the level gate ends with a
   signed `verdict.intoto.jsonl` in its run dir that `attestation verify`
   accepts.
2. Attestation never changes the publisher's decision or return value; any
   failure is recorded in `attest-error.json` and printed as a warning.
3. `MO_ATTEST=0` turns it off completely.
4. The smoke verifies a real envelope from a real withheld run dir.
5. All three verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
