# VF-K2: a flake registry so a known-flaky test cannot be sole proof

## Goal

The code-fix replay (`mini_ork.certify.oracle.replay_check`) re-runs both sides
once and lists tests that were not stable as `replay["flaky"]`. That knowledge
dies with the run: the next run on the same repo judges the same test fresh, and
two runs is a weak stability check (FlakeFlagger: 10 reruns find about a quarter
of flaky tests). A test that has flickered before should not, on its own, prove
that a patch fixes anything.

This change adds a per-repo flake registry the code-fix test verifier writes
after every replay and reads before it accepts a replay pass. The blocking half
lands in **shadow** by default (records `would_block`, changes nothing), per the
verification stack's rule that a new veto is measured before it is enforced.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R2 item 3.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/flake_registry.py` (new)

Standard library only (`fcntl`, `hashlib`, `json`, `os`, `subprocess`, `tempfile`,
`time`, `typing`). Start with `from __future__ import annotations`.

```python
SCHEMA = "mini-ork.flake-registry/v1"
MODE_ENV = "MO_FLAKE_REGISTRY"          # shadow (default) | 1/enforce | 0/off
MIN_ENV = "MO_FLAKE_REGISTRY_MIN"       # flaky observations before a test counts (default 1, clamp 1..100)
MAX_RUNS_KEPT = 20                      # run ids remembered per test
```

- `mode(environ=None) -> str` → `"shadow"`, `"enforce"` or `"off"`. Unset/blank
  → shadow; `1`/`enforce`/`on`/`true` → enforce; `0`/`off`/`false`/`no` → off;
  anything else → shadow (a typo never enforces).
- `repo_key(repo_dir) -> tuple[str, str]` → `(key, identity)`: identity is
  `git -C repo_dir config --get remote.origin.url` when non-empty, else the
  realpath of `git rev-parse --show-toplevel`, else the realpath of `repo_dir`;
  key is the first 16 hex chars of its sha256.
- `registry_path(repo_dir, environ=None) -> str | None` →
  `$MINI_ORK_HOME/flake-registry/<key>.json`; `None` when `MINI_ORK_HOME` is
  unset or blank (the registry is then unconfigured, never an error).
- `load(path) -> dict` → the record, or an empty
  `{"schema": SCHEMA, "repo": identity, "tests": {}}` when absent or unreadable
  (unreadable is reported in the returned dict as `"load_error": "<msg>"`).
- `record(repo_dir, *, flaky, observed, run_id, environ=None) -> dict | None`:
  under an exclusive `fcntl.flock` on `<path>.lock`, load, then for every id in
  `observed` increment `tests[id]["observed"]`, for every id in `flaky`
  increment `tests[id]["flaky_count"]`, set `last_flaky` (UTC ISO-8601) and
  append `run_id` to `runs` (keep the last `MAX_RUNS_KEPT`); write atomically
  (temp file in the same dir + `os.replace`). Returns the written record, or
  `None` when unconfigured or `mode == "off"`. Never raises: an OSError is
  returned as `{"error": "<msg>"}`.
- `known_flaky(repo_dir, test_ids, *, environ=None) -> list[str]` → the sorted
  subset of `test_ids` whose `flaky_count >= MIN`.

### 2. `recipes/code-fix/verifiers/test.py` — record and consult

Anchor: the block that does `replay_result = _run_replay_check()` in the
`post_rc == 0` branch. Immediately after that call returns a non-`None`
result, and BEFORE any of the existing branches:

- `rep = replay_result.get("replay") or {}`. When `flake_registry.mode()` is not
  `"off"`, call `flake_registry.record(os.getcwd(), flaky=rep.get("flaky") or
  [], observed=sorted(set(rep.get("overlap") or []) | set(rep.get("flaky") or
  [])), run_id=MINI_ORK_RUN_ID)`. Wrap the import and the call so that any
  exception is swallowed into the evidence (never fails the verifier).
- When `replay_result["passed"]` is true and the mode is not `"off"`: compute
  `hits = flake_registry.known_flaky(os.getcwd(), rep.get("overlap") or [])`.
  If `hits` covers EVERY id in `rep["overlap"]`:
  - mode `enforce` → `return emit_unverified(post_rc, "overlap rests only on
    tests with a flake history: " + ", ".join(hits), replay=rep,
    flag="flake_registry_unverified")`;
  - mode `shadow` → continue exactly as today.
- Every verifier payload produced after the replay carries a
  `flake_registry` key: `{"mode": …, "recorded": <bool>, "known_flaky": hits or
  [], "would_block": <bool>}`. Add the key via the existing payload path the
  verifier uses for `suite_adequacy`/`certify` (follow how those optional keys
  are threaded into `_green_pass`/`emit`), appended so existing keys keep their
  order. When the mode is `"off"` the key is absent and the payload is
  byte-identical to today.
- Document `MO_FLAKE_REGISTRY` and `MO_FLAKE_REGISTRY_MIN` in the env-var
  comment block at the top of the file.

### 3. Tests

- `tests/unit/test_verify_flake_registry_py.py` (new): mode parsing; repo key
  from origin URL vs path (real `git init` in `tmp_path`); unconfigured without
  `MINI_ORK_HOME`; `record` increments and caps `runs` at 20; `known_flaky`
  respects `MO_FLAKE_REGISTRY_MIN`; a corrupt JSON file is reported and replaced
  on the next write; `mode == "off"` writes nothing; two processes recording
  concurrently (use `multiprocessing` with 2 workers × 20 records) lose no
  increment.
- `tests/unit/test_codefix_flake_registry_verifier.py` (new): drive the code-fix
  verifier in-process the same way `tests/unit/test_replay_antigaming.py` does
  (stub `_run_replay_check` to return a passing replay), with `MINI_ORK_HOME`
  in `tmp_path`: shadow mode with every overlap id pre-registered as flaky →
  pass unchanged, `flake_registry.would_block is True`; enforce mode → the
  verifier abstains with `flake_registry_unverified`; a partly-flaky overlap
  never blocks; `MO_FLAKE_REGISTRY=0` → no `flake_registry` key and no file
  written; a replay that lists `flaky` ids records them.

### 4. `tests/integration/test_flake_registry_smoke.py` (new) — the smoke test

Real git, real files, no model: a scratch git repo (with an `origin` remote
configured to a fake URL) and a `MINI_ORK_HOME` in `tmp_path`. Simulate three
consecutive runs by calling `flake_registry.record` exactly as the verifier
does (run 1 flaky `t::a`, run 2 observed `t::a` stable, run 3 flaky `t::a`
again); assert the JSON file on disk, `flaky_count == 2`, `observed == 3`,
`known_flaky` with `MO_FLAKE_REGISTRY_MIN=2` returns `["t::a"]` and with 3
returns `[]`. Then run `python -m mini_ork.verify.flake_registry --repo <dir>
--json` (add this small CLI: prints the record for the repo; exit 0, exit 3
when unconfigured) and assert it prints the same record.

## Files in scope (touch ONLY these)

- `mini_ork/verify/flake_registry.py` (new)
- `recipes/code-fix/verifiers/test.py`
- `tests/unit/test_verify_flake_registry_py.py` (new)
- `tests/unit/test_codefix_flake_registry_verifier.py` (new)
- `tests/integration/test_flake_registry_smoke.py` (new)

Do NOT touch `mini_ork/certify/oracle.py`, `mini_ork/verify/levels.py`, any other
recipe, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_flake_registry_py.py tests/unit/test_codefix_flake_registry_verifier.py tests/unit/test_replay_antigaming.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_flake_registry_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/flake_registry.py recipes/code-fix/verifiers/test.py tests/unit/test_verify_flake_registry_py.py tests/unit/test_codefix_flake_registry_verifier.py tests/integration/test_flake_registry_smoke.py`

## Done when

1. Every code-fix replay records its flaky and observed overlap ids in a
   per-repo registry under `$MINI_ORK_HOME/flake-registry/`, safely under
   concurrent runs.
2. A replay pass whose whole overlap has a flake history is recorded
   `would_block` in shadow and abstains under `MO_FLAKE_REGISTRY=enforce`; a
   partly-flaky overlap never blocks.
3. `MO_FLAKE_REGISTRY=0` leaves the verifier payload byte-identical and writes
   nothing; an unconfigured home is never an error.
4. The smoke passes with a real git repo and real files.
5. All three verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
