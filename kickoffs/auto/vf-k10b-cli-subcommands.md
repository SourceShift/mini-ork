# VF-K10b: expose the new verification instruments as `mini-ork` subcommands

## Goal

The 2026-12-05 programme merged eleven verification tools that are reachable
today only as `python -m <module>`. An operator using `bin/mini-ork` cannot find
them. This change registers each as a `mini-ork` subcommand and lists them in
the top-level help. No behaviour of any tool changes.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/cli/main.py`

In `_build_default_registry()` — NOT in `_NATIVE_MODULE_SUBS` (its exact
mapping is pinned by `tests/unit/test_native_dispatch_py.py`) and NOT in
`_NATIVE_SUBS` (that set maps names to `mini_ork.cli.<name>`) — register each
name with `_native_module_handler(<module>)`, the same way `recipe-eval` and
`db-parity` are registered:

| subcommand | module |
|---|---|
| `attest` | `mini_ork.certify.attestation` |
| `recheck` | `mini_ork.verify.recheck` |
| `select` | `mini_ork.verify.select` |
| `candidate-matrix` | `mini_ork.verify.candidate_matrix` |
| `candidates` | `mini_ork.cli.candidates` |
| `waivers` | `mini_ork.verify.waivers` |
| `flakes` | `mini_ork.verify.flake_registry` |
| `changed-lines` | `mini_ork.verify.changed_lines` |
| `formal-check` | `mini_ork.verify.formal_check` |
| `false-rejects` | `mini_ork.verify.false_reject_audit` |
| `ac-graph` | `mini_ork.verify.ac_graph` |

Before adding a name, confirm it does not already exist in the registry (a
collision is a refusal: pick nothing, leave the existing one, and record it in
the test). Read `_native_module_handler` first to confirm it runs the module
with the remaining argv the way these modules' own `python -m` CLIs expect.

Add a "Verification instruments:" block to `_HELP` (one line per subcommand,
the same column layout the existing blocks use), placed after the block that
lists `certify` / `instruments` if there is one, else before "Recipe runner:".

### 2. Tests

- `tests/unit/test_cli_verification_subcommands.py` (new): every name above is
  in `SUBCOMMAND_REGISTRY`; none of them is in `_NATIVE_MODULE_SUBS`; every
  module imports; `_HELP` mentions every name.
- `tests/integration/test_cli_verification_subcommands_smoke.py` (new): for
  every name, `subprocess.run([<repo>/bin/mini-ork, name, "--help"], env with
  MINI_ORK_HOME=<tmp_path home>, MINI_ORK_ENGINE_ROOT=<repo>)` exits 0 and its
  stdout mentions `usage`. Then one real call:
  `bin/mini-ork formal-check --lang lean --original <a.lean> --candidate
  <b.lean>` where `b.lean` adds `sorry` → exit 1 and `"REFUTED"` in stdout
  (decided before any prover is needed).

## Files in scope (touch ONLY these)

- `mini_ork/cli/main.py`
- `tests/unit/test_cli_verification_subcommands.py` (new)
- `tests/integration/test_cli_verification_subcommands_smoke.py` (new)

Do NOT touch any instrument module, `tests/unit/test_native_dispatch_py.py`, or
any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_cli_verification_subcommands.py tests/unit/test_native_dispatch_py.py tests/unit/test_mini_ork_cli_py.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_cli_verification_subcommands_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/cli/main.py tests/unit/test_cli_verification_subcommands.py tests/integration/test_cli_verification_subcommands_smoke.py`

## Done when

1. `mini-ork <name> --help` works for all eleven names through `bin/mini-ork`.
2. The top-level help lists them in a "Verification instruments" block.
3. The pinned `_NATIVE_MODULE_SUBS` mapping is unchanged.
4. All three verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
