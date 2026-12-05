# VF-K11: waivers as recorded data, kept apart from the verdict

## Goal

The only way to publish a run whose required level is not PROVEN is an
environment variable, `MO_ALLOW_UNPROVEN_TARGET=1`
(`mini_ork/verify/levels.py::target_waiver_allowed`). It names no approver,
never expires, records no reason and no remediation date, and applies to
whatever runs while it is set. BMAD's test-architect gate shows the better
shape: a waiver never changes the computed verdict; it is a separate record
with a named approver, an expiry, a rationale and a remediation due date; and
some failures can never be waived.

This change adds a waiver register and lets the publisher's level gate honour
a VALID waiver for an `abstain` decision, recording the publish as
"published with waiver" and leaving the level vector untouched. A `refute` is
never waivable, and neither is a verifier that could not run its tool (that
gate runs before the level gate and is not touched).

Two tiers, one switch:

- **simple** (default): waiver records are JSON files under
  `$MINI_ORK_HOME/waivers/`; `approver` is a name the operator types.
- **secure** (`MO_WAIVER_REQUIRE_SIGNATURE=1`): a waiver counts only if it
  carries an Ed25519 signature that verifies against a public key listed for
  its approver in `$MINI_ORK_HOME/config/waiver-approvers.yaml`; an unsigned or
  badly signed waiver is ignored (fail closed) and the run stays withheld.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R7.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/waivers.py` (new)

`from __future__ import annotations`; standard library plus lazily imported
`cryptography` (secure tier only) and PyYAML (approver file only).

```python
SCHEMA = "mini-ork.waiver/v1"
REQUIRE_SIG_ENV = "MO_WAIVER_REQUIRE_SIGNATURE"
WAIVABLE_VALUES = ("UNVERIFIED",)       # a REFUTED or n/a level is never waivable
```

A waiver record:
`{"schema", "id", "scope": {"run_id": …} | {"kickoff_sha256": …}, "level",
"approver", "rationale", "created_at", "expires_at", "remediation_due",
"owner", "revoked_at": null, "signature": null | {"alg": "ed25519", "sig":
<b64 over the canonical JSON of the record minus "signature">}}`. Timestamps
are UTC ISO-8601.

- `add(home, *, scope, level, approver, rationale, expires_at,
  remediation_due, owner=None, now=None, sign_key_pem=None) -> dict` — refuses
  (raises `WaiverError`) a blank approver, a blank rationale, an `expires_at`
  not after `now`, a `remediation_due` missing, or a `level` that is not one of
  the level names `levels.py` uses (`applies`, `executes`, `target`,
  `preserve`, `contract`). Signs when `sign_key_pem` is given. Writes
  `$MINI_ORK_HOME/waivers/<id>.json` atomically (id = 12 hex chars of a uuid4).
- `revoke(home, waiver_id, *, now=None) -> dict` — sets `revoked_at`.
- `load_all(home) -> list[dict]` — every readable record; unreadable files are
  skipped and counted.
- `valid_for(home, *, run_id, kickoff_sha256, vector, required, now=None,
  environ=None) -> tuple[list[dict], list[dict]]` — `(covering, rejected)`.
  A waiver covers a level when: its scope matches the run (`run_id` equal, or
  `kickoff_sha256` equal and non-empty); not revoked; `now < expires_at`; the
  level is in `required`; `vector[level]` is in `WAIVABLE_VALUES`; and, when the
  secure tier is on, its signature verifies against a key listed for its
  approver. Every waiver that matched the scope but failed a rule goes to
  `rejected` with a `why`.
- `covers_all(...) -> tuple[bool, list[dict], list[dict]]` — true only when
  EVERY required level whose value is not `PROVEN`/`n/a` is covered.

**CLI** — `python -m mini_ork.verify.waivers add --run RUN | --kickoff-sha SHA
--level L --approver NAME --rationale TEXT --expires ISO --remediation-due ISO
[--owner NAME] [--sign-key PEM_FILE]`, `list [--json]`, `revoke ID`. Exit 0 /
2 on refusal.

### 2. `mini_ork/cli/publisher.py` — the level gate

In the `if decision == "abstain":` branch of the level-vector gate (after
`rep = _levels.level_report(run_dir, task_class)`), BEFORE the existing
withhold: call `waivers.covers_all(home, run_id=run_id, kickoff_sha256=<the
run's kickoff sha from the task_runs row or run dir, None if unknown>,
vector=rep["levels"], required=rep["levels_required"])` inside a `try` (any
exception → treat as not covered, print one warning line). When covered:

- print `  [ok] publisher: level vector not proven (<detail>) — published with
  waiver(s) <ids> (approver <names>)`;
- write `<run_dir>/waivers-applied.json` `{"waivers": [...], "levels":
  rep["levels"], "decision": "publish_with_waiver"}`;
- add a note to the run (`_note(db, run_id, …)`) naming the waiver ids;
- fall through to the rest of the publisher exactly as a `publish` decision
  does (do NOT return).

When not covered, the existing withhold runs unchanged, and if any waiver was
`rejected`, its ids and `why` are appended to the existing withhold note.
`decision == "refute"` is never touched. The `verdict.json` level fields are
never rewritten.

### 3. Tests

- `tests/unit/test_verify_waivers.py` (new): `add` refusals (each rule);
  `valid_for` per rule (expired, revoked, wrong scope, level not required,
  level REFUTED, level n/a, level PROVEN needs nothing); `covers_all` partial vs
  full; secure tier: unsigned ignored, wrong key ignored, valid signature
  accepted (`pytest.importorskip("cryptography")` for signing tests); CLI exit
  codes; `kickoff_sha256` scope.
- `tests/unit/test_publisher_waivers.py` (new): drive the publisher's level gate
  the way existing publisher tests do (`git grep -n "levels_unverified"
  tests/unit | head` to find the harness): abstain + covering waiver → publish
  proceeds and `waivers-applied.json` exists; abstain + expired waiver →
  withheld with the rejection named in the note; refute + a waiver for that
  level → still refuted.

### 4. `tests/integration/test_waivers_smoke.py` (new) — the smoke test

Real files, no model: a `MINI_ORK_HOME` in `tmp_path`; add a waiver with the
CLI for run `run-x` level `target` (expires tomorrow); assert `covers_all`
covers a vector `{"applies": "PROVEN", "executes": "PROVEN", "target":
"UNVERIFIED", "preserve": "PROVEN"}` with required = those four; revoke it via
the CLI → no longer covers; add one that expired yesterday → refused by `add`;
add one for `preserve` while `preserve` is `REFUTED` → `valid_for` rejects it
with a `why`. Secure tier (skip if `cryptography` absent): generate an Ed25519
key, write `waiver-approvers.yaml`, add a signed waiver → covers with
`MO_WAIVER_REQUIRE_SIGNATURE=1`; an unsigned one → does not.

## Files in scope (touch ONLY these)

- `mini_ork/verify/waivers.py` (new)
- `mini_ork/cli/publisher.py`
- `tests/unit/test_verify_waivers.py` (new)
- `tests/unit/test_publisher_waivers.py` (new)
- `tests/integration/test_waivers_smoke.py` (new)

Do NOT touch `mini_ork/verify/levels.py`, `mini_ork/cli/main.py`, any recipe, or
any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_waivers.py tests/unit/test_publisher_waivers.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_waivers_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/waivers.py mini_ork/cli/publisher.py tests/unit/test_verify_waivers.py tests/unit/test_publisher_waivers.py tests/integration/test_waivers_smoke.py`
- `python3 -m mini_ork.verify.waivers --help`

## Done when

1. A waiver is a recorded object with approver, rationale, expiry, remediation
   date and scope; the CLI refuses an incomplete or already-expired one.
2. The publisher publishes an `abstain` run only when every non-PROVEN required
   level is covered by a valid waiver, records `publish_with_waiver`, and never
   rewrites the level vector.
3. A REFUTED level, an expired or revoked waiver, a scope mismatch, or (secure
   tier) a missing/invalid signature never lets a run publish; rejected waivers
   are named in the withhold note.
4. The smoke passes in both tiers.
5. All four verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
