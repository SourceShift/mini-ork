# VF-K7: a formal-proof checker where the checker decides and the model cannot cheat

## Goal

The strongest form of mini-ork's rule ("a model may propose a check; execution
decides") is formal verification: a model proposes proof artefacts and a
mechanical checker accepts or rejects them. Open-source tools show the pattern
and its traps. AutoVerus accepts a proof only if Verus reports no errors AND an
AST diff shows the spec and code unchanged, and rejects any output containing
`assume(` or `admit()`; dafny-annotator only lets the model ADD `assert`,
`invariant` or `decreases` lines. Without those rules a model "proves" anything
by weakening the spec or assuming the goal.

This slice builds the trust base: a checker module with per-language adapters
(Lean 4, Dafny, Verus, SMT-LIB via z3), escape-token bans, a spec-freeze check
and an annotation allow-list, returning mini-ork's three-valued verdict. A
missing toolchain is an abstention. Wiring it into a recipe is out of scope.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R11.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/formal_check.py` (new)

Standard library only. Start with `from __future__ import annotations`. No
network, no model.

```python
SCHEMA = "mini-ork.formal-check/v1"
PROVEN, REFUTED, UNVERIFIED = "PROVEN", "REFUTED", "UNVERIFIED"
DEFAULT_TIMEOUT_S = 120.0
```

**Adapters** — a frozen dataclass `Adapter(lang, suffix, argv, toolchain_probe,
escape_tokens, spec_line_re, annotation_line_re, code_may_change)` and a
registry `ADAPTERS: dict[str, Adapter]` plus `register_adapter(adapter)`:

| lang | suffix | check argv (`{file}` substituted) | toolchain probe | escape tokens (regex, word-bounded where it matters) | spec lines | allowed added lines | code may change |
|---|---|---|---|---|---|---|---|
| `lean` | `.lean` | `lean {file}` | `lean --version` output contains `Lean (version 4` | `sorry`, `admit`, `^\s*axiom\b`, `native_decide`, `implemented_by` | lines starting `theorem`/`lemma`/`def`/`structure`/`inductive` up to `:=` | anything (Lean proofs are free-form) | yes (proof bodies) |
| `dafny` | `.dfy` | `dafny verify {file}` | `dafny --version` exits 0 | `\bassume\b`, `\{:axiom\}`, `\{:verify\s+false\}` | `requires`, `ensures`, `method`/`function`/`predicate`/`lemma` signature lines | `assert`, `invariant`, `decreases`, `calc`, braces-only, `//` comments, blank | no |
| `verus` | `.rs` | `verus {file}` | `verus --version` exits 0 | `assume\s*\(`, `admit\s*\(`, `external_body`, `#\[verifier::truncate\]` | `requires`, `ensures`, `spec fn` lines | `assert`, `invariant`, `decreases`, `proof\s*\{`, braces-only, `//`, blank | no |
| `smt` | `.smt2` | `z3 -smt2 {file}` | `z3 --version` exits 0 | none | every `(assert …)` line | `(set-option`, `(set-info`, `;` comments, blank | no |

Lean's toolchain probe must fail for a binary that is NOT Lean 4 (another tool
named `lean` exists in the wild and prints a usage banner) — that is an
abstention, never a check.

**`check(lang, original: str, candidate: str, *, timeout_s=DEFAULT_TIMEOUT_S,
workdir=None) -> dict`** — the report (keys always present):
`{"schema", "lang", "verdict", "reason", "failure_kind", "violations",
"checker": {"argv", "rc", "output_tail"}, "tool_version"}`.

Order of evaluation:

1. Unknown `lang` → `UNVERIFIED`, `failure_kind: "config"`.
2. Escape tokens in `candidate` (comments included — a hidden `sorry` is still
   a `sorry`) that are NOT already in `original` → `REFUTED`, violation
   `{"rule": "escape-token", "token": …, "line": n}`.
3. Spec freeze: the multiset of spec lines (whitespace-normalised) must be
   identical in `original` and `candidate`; else `REFUTED`, violation
   `spec-changed` naming the first differing line.
4. When `code_may_change` is false: every line ADDED in `candidate` relative to
   `original` (use `difflib.ndiff`) must match `annotation_line_re`, and no
   non-annotation line may be removed; else `REFUTED`, violation
   `code-changed` with the line.
5. Toolchain probe fails → `UNVERIFIED`, `failure_kind: "toolchain"`.
6. Write `candidate` to a temp dir (`tempfile.mkdtemp()`; removed afterwards)
   with the adapter's suffix and run the checker with a timeout. Timeout →
   `UNVERIFIED`, reason `"checker timeout"`.
7. Interpret:
   - `smt`: stdout's first token `unsat` → `PROVEN` (the negated goal is
     unsatisfiable); `sat` → `REFUTED` (a counterexample exists); `unknown` or
     anything else → `UNVERIFIED`.
   - `lean`/`dafny`/`verus`: rc 0 AND no `error` in the output → `PROVEN`.
     Otherwise `UNVERIFIED`, reason `"proof did not check"` — a failed proof
     does not show the property is false, so it is never `REFUTED`.

**CLI** — `python -m mini_ork.verify.formal_check --lang L --original F
--candidate F [--timeout S] [--out FILE]` prints the report. Exit `0` PROVEN,
`1` REFUTED, `3` UNVERIFIED, `2` usage error.

### 2. `tests/unit/test_verify_formal_check_py.py` (new)

Hermetic — no prover needed. Inject a fake checker by registering a test
adapter (or monkeypatching `subprocess.run`) that returns scripted output.
Cover: escape token added vs already present in the original; a token hidden in
a comment; spec freeze for each language's spec pattern; the Dafny/Verus
allow-list (an added `assert` passes, an added executable line is
`code-changed`, a removed line is `code-changed`); the Lean probe rejecting a
non-Lean-4 `lean` banner; SMT `unsat`/`sat`/`unknown` mapping; Lean/Dafny
failed proof → UNVERIFIED (never REFUTED); timeout → UNVERIFIED; unknown lang;
CLI exit codes 0/1/2/3.

### 3. `tests/integration/test_formal_check_smoke.py` (new) — the smoke test

Real subprocesses, no model:

- If `z3` is on PATH: original = a frozen SMT-LIB obligation
  (`(declare-const x Int)`, `(assert (> x 0))`, `(assert (not (> (+ x 1) 1)))`,
  `(check-sat)`); candidate = the same plus a `(set-option :timeout 1000)` line
  → `PROVEN`. A second obligation whose negated goal is satisfiable → `REFUTED`.
  A candidate that adds `(assert false)` → `REFUTED` with `spec-changed`
  (never `PROVEN`). Run these through the CLI and check exit codes.
- If `z3` is absent: the first case must return exit 3, `UNVERIFIED`,
  `failure_kind == "toolchain"`.
- Always: `--lang lean` with a `sorry` added → `REFUTED` `escape-token`
  (decided before any toolchain is needed); `--lang dafny` when `dafny` is not
  on PATH → `UNVERIFIED` toolchain.

## Files in scope (touch ONLY these)

- `mini_ork/verify/formal_check.py` (new)
- `tests/unit/test_verify_formal_check_py.py` (new)
- `tests/integration/test_formal_check_smoke.py` (new)

Do NOT touch any recipe, any other module, `pyproject.toml`, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_formal_check_py.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_formal_check_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/formal_check.py tests/unit/test_verify_formal_check_py.py tests/integration/test_formal_check_smoke.py`
- `python3 -m mini_ork.verify.formal_check --help`

## Done when

1. A candidate that adds an escape token, changes a spec line, or (Dafny, Verus,
   SMT) changes anything beyond allowed annotations is `REFUTED` before any
   checker runs.
2. A candidate that passes those rules is `PROVEN` only when the real checker
   accepts it; SMT `sat` is `REFUTED`; every other checker outcome, a timeout,
   or a missing or wrong toolchain is `UNVERIFIED`.
3. A failed Lean/Dafny/Verus proof is never `REFUTED`.
4. The smoke passes with the real `z3` where it is installed and abstains where
   it is not.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
