# VF-K6: signed, portable run verdicts (in-toto Statement in a DSSE envelope)

## Goal

A mini-ork verdict is trustworthy inside mini-ork, but nobody outside can check
it: `verdict.json` and its level vector are unsigned, and the only signature in
the tree (`mini_ork/certify/seal.py`) covers `mini-ork certify` certificates in a
custom format. The standard shape for "this verifier checked this artifact under
this policy" is an in-toto Statement in a DSSE envelope (SLSA's Verification
Summary Attestation, VSA, is one predicate of it). Neither the VSA nor in-toto's
test-result predicate can say "inconclusive", so mini-ork needs its own
three-valued predicate and may emit a VSA only for a run that actually
published.

This slice adds the attestation builder, signer, verifier and CLI. Calling it
automatically from the publisher is the next slice and is out of scope.

Two tiers, chosen by one setting, per the repo's feature-delivery rule:

- **local** (simple tier, default): signs with the existing Ed25519 key under
  `$MINI_ORK_HOME/keys/` (`seal.load_or_create_signing_key`). Works on a laptop
  with no setup.
- **vault** (secure tier): reads a PEM private key from the secret vault
  (`mini_ork.dispatch.vault.vault_environment()`, name
  `MO_ATTEST_SIGNING_KEY` by default), so the key can live in OpenBao, a
  `command` backend, SOPS — anywhere not reachable from an agent's sandbox.
  A missing key is an error, never a fallback to the local key.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R5.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/certify/attestation.py` (new)

Start with `from __future__ import annotations`. Standard library plus
`cryptography` (already an optional extra, `integrations`), imported lazily the
way `seal._crypto()` does. PyYAML may be imported lazily to read the config
file.

**Constants**

```python
STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://miniork.dev/verdict/v1"
VSA_PREDICATE_TYPE = "https://slsa.dev/verification_summary/v1"
PAYLOAD_TYPE = "application/vnd.in-toto+json"
ENVELOPE_FILE = "verdict.intoto.jsonl"     # one DSSE envelope per line
SIGNER_ENV = "MO_ATTEST_SIGNER"            # local | vault
KEY_NAME_ENV = "MO_ATTEST_KEY_NAME"        # vault secret name override
DEFAULT_VAULT_KEY = "MO_ATTEST_SIGNING_KEY"
PATCH_FILES = ("framework-edit.diff", "candidate.diff", "review-diff.patch")
```

`class AttestationError(Exception)` — every refusal raises it with a message
naming the cause.

**`pae(payload_type: str, payload: bytes) -> bytes`** — DSSE pre-authentication
encoding: `b"DSSEv1 " + len(type) + b" " + type + b" " + len(payload) + b" " +
payload`, lengths as ASCII decimal byte counts.

**`build_statement(run_dir, *, target_repo=None, now=None) -> dict`**

- Verdict source: `<run_dir>/run-verdict.json` if it exists, else
  `<run_dir>/verdict.json`. Missing both → `AttestationError`.
- Subjects (at least one, else `AttestationError("no subject")`):
  - `{"name": "git-tree", "digest": {"gitTree": <sha>}}` when `target_repo` is
    given and `mini_ork.verify.evidence_ledger.tree_hash(target_repo)` returns
    a hash;
  - `{"name": <file>, "digest": {"sha256": …}}` for the first existing file in
    `PATCH_FILES`.
- Predicate (`PREDICATE_TYPE`):
  `run_id` (from `run_profile.json` `run_id` if present, else the run dir's
  basename), `recipe` (from `run_profile.json` if present, else `null`),
  `levels`, `levels_required`, `levels_reasons`, `levels_decision` copied from
  the verdict (absent → `null`; values such as `UNVERIFIED` and `n/a` are kept
  verbatim — never coerced to pass/fail), `evidence`: a sorted list of
  `{"name": f, "sha256": …}` for every `verifier_*.json`, `verdict.json`,
  `run-verdict.json` and `run_profile.json` present, `policy`:
  `{"plan_sha256": …}` from `plan.json` when present, `engine`:
  `{"version": mini_ork.version.__version__ (or null on ImportError), "commit": <git HEAD of the engine
  checkout or null>}`, `created_at` (UTC ISO-8601, `now` injectable).

**`build_vsa(statement) -> dict | None`** — `None` unless
`predicate.levels_decision == "publish"`. Otherwise a second Statement with the
same subjects, `predicateType = VSA_PREDICATE_TYPE`, predicate
`{"verifier": {"id": "https://miniork.dev/verifier", "version": {"mini-ork":
…}}, "timeVerified": created_at, "resourceUri": <first subject name>,
"policy": {"digest": {"sha256": plan_sha256}} (omit when null),
"verificationResult": "PASSED", "verifiedLevels": ["MINIORK_" + name.upper() +
"_PROVEN" for each level whose value is "PROVEN"]}`.

**Signers** — each exposes `keyid` (hex sha256 of the raw 32-byte public key),
`public_b64`, and `sign(data: bytes) -> bytes`.

- `LocalSigner(home)` — `seal.load_or_create_signing_key(home)`; `None`
  (cryptography missing) → `AttestationError`.
- `VaultSigner(name, environ=None)` — value from
  `vault_environment(environ).get(name)`; accept a PEM string or base64 of a
  PEM; missing/blank/unparsable → `AttestationError` naming the secret name
  (never the value).
- `select_signer(home, environ=None)` — `MO_ATTEST_SIGNER`, else
  `<home>/config/attestation.yaml` key `signer`, else `"local"`. `"local"` →
  `LocalSigner`; `"vault"` → `VaultSigner(MO_ATTEST_KEY_NAME or the yaml
  `key_name` or DEFAULT_VAULT_KEY)`; anything else → `AttestationError`.

**`envelope(statement, signer) -> dict`** — `{"payloadType": PAYLOAD_TYPE,
"payload": b64(canonical JSON of statement), "signatures": [{"keyid": …, "sig":
b64(signer.sign(pae(...)))}]}`. Canonical JSON = `json.dumps(sort_keys=True,
separators=(",", ":"))`.

**`verify_envelope(env, public_b64, *, run_dir=None) -> tuple[bool, str]`** —
checks payloadType, that one signature verifies over the PAE with the given
Ed25519 public key, decodes the Statement, checks `_type`. With `run_dir`,
also recomputes the sha256 of every `sha256` subject and every `evidence`
entry from the files in `run_dir` and fails on any mismatch or missing file.
Never raises on bad input: returns `(False, reason)`.

**`attest_run(run_dir, *, home, target_repo=None, environ=None) -> Path`** —
builds the statement (and the VSA when applicable), signs both with
`select_signer`, writes `<run_dir>/verdict.intoto.jsonl` (one envelope per line,
the mini-ork predicate first) atomically (temp file + `os.replace`), returns the
path. Nothing is written when any step raises.

**CLI** — `python -m mini_ork.certify.attestation`:

- `attest --run-dir D [--home H] [--target-repo R]` → prints the path. `--home`
  defaults to `$MINI_ORK_HOME`, else `.mini-ork`.
- `verify --envelope F (--pubkey B64 | --pubkey-file P) [--run-dir D]` →
  verifies every line; prints one result per line.
- `pubkey [--home H]` → prints the active signer's public key (base64) so an
  operator can publish it.
- Exit `0` success, `1` verification failed, `2` refusal/usage
  (`AttestationError`).

### 2. `config/attestation.example.yaml` (new)

Commented example: `signer: local` (default; key under
`$MINI_ORK_HOME/keys/`, fine for a laptop, readable by anything that can read
the home), and `signer: vault` + `key_name: MO_ATTEST_SIGNING_KEY` (key held by
a vault backend outside the run's reach; a missing key fails closed). One line
on how to generate the PEM with `openssl genpkey -algorithm ed25519`. Copy target:
`$MINI_ORK_HOME/config/attestation.yaml`.

### 3. `tests/unit/test_certify_attestation_py.py` (new)

`pytest.importorskip("cryptography")` for the signing tests only. Cover: the
DSSE spec's PAE example
(`pae("http://example.com/HelloWorld", b"hello world") ==
b"DSSEv1 29 http://example.com/HelloWorld 11 hello world"`); sign→verify round
trip with the local signer in a `tmp_path` home; a flipped payload byte, a wrong
public key and a changed evidence file under `--run-dir` each fail
verification; UNVERIFIED levels survive verbatim; a VSA is produced only for
`levels_decision == "publish"`; no subject → `AttestationError`; unknown signer
→ error; vault signer with the secret absent → error naming the secret; vault
signer with a PEM supplied through the environment (the vault's first backend
is `env`) → verifies with the matching public key; the local signer with
`seal._crypto` monkeypatched to return `None` → `AttestationError` and no file
written; CLI exit codes 0/1/2.

### 4. `tests/integration/test_attestation_smoke.py` (new) — the smoke test

Real git, real CLI subprocesses, no model, `pytest.importorskip("cryptography")`:

- A scratch git repo (target) and a scratch run dir containing a realistic
  `run-verdict.json` (levels with one `PROVEN`, one `UNVERIFIED`, one `n/a`,
  `levels_decision: "withhold"`), `verifier_test.json`, `run_profile.json`,
  `plan.json` and `framework-edit.diff`.
- `attest` with `MINI_ORK_HOME=<tmp home>` → envelope file with exactly ONE line
  (no VSA for a withheld run); `pubkey` → key; `verify --run-dir` → exit 0.
- Rewrite `run-verdict.json` with `levels_decision: "publish"` → `attest` again
  → TWO lines, the second a VSA listing only the PROVEN level.
- Tamper `verifier_test.json` → `verify --run-dir` exits 1.
- `MO_ATTEST_SIGNER=vault` with no `MO_ATTEST_SIGNING_KEY` anywhere → exit 2 and
  no envelope rewritten (mtime unchanged).
- Every environment change through `monkeypatch`/explicit `env=`; nothing
  written outside `tmp_path`.

## Files in scope (touch ONLY these)

- `mini_ork/certify/attestation.py` (new)
- `config/attestation.example.yaml` (new)
- `tests/unit/test_certify_attestation_py.py` (new)
- `tests/integration/test_attestation_smoke.py` (new)

Do NOT touch `mini_ork/certify/seal.py`, `mini_ork/cli/publisher.py`,
`mini_ork/cli/main.py`, `pyproject.toml`, any recipe, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_certify_attestation_py.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_attestation_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/certify/attestation.py tests/unit/test_certify_attestation_py.py tests/integration/test_attestation_smoke.py`
- `python3 -m mini_ork.certify.attestation --help`

## Done when

1. `attest` writes a DSSE-enveloped in-toto Statement whose predicate carries
   the three-valued level vector verbatim, bound to the patch digest (and the
   git tree when a target repo is given).
2. A SLSA VSA line is added only for a published run and lists only PROVEN
   levels.
3. `verify` accepts an untouched envelope and rejects a tampered payload, a
   wrong key and a changed evidence file.
4. The vault tier signs with a key from the vault and fails closed (exit 2,
   nothing written) when the key is missing; the local tier works with no setup.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
