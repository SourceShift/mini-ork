# VF-K7b: close five soundness holes in the formal checker's trust rules

## Goal

`mini_ork/verify/formal_check.py` (this worktree, commit "feat(verify):
formal-proof checker…") decides whether a model-proposed proof candidate is
allowed to reach a proof checker. Its escape-token bans, spec freeze and
annotation allow-list ARE the trust base: if a candidate can postulate the goal
or weaken the spec without tripping them, the checker "proves" anything. The
pre-push review (review 634) blocked the merge on five findings, all of which
are real:

1. **critical** — the Lean escape ban omits `constant` (and the other ways to
   postulate a term), so a frozen theorem can be stated as a `constant` and
   "proved".
2. **high** — the Lean spec freeze truncates a statement at the FIRST `:=`,
   so anything after an inner `:=` (a default argument, a `let`) is mutable.
3. **high** — the `axiom` ban is `^`-anchored and line-local, so `axiom`
   after a same-line comment or behind a prefix (`noncomputable`, `private`,
   `in` chains) is not seen.
4. **high** — Rust raw strings (`r"…"`, `r#"…"#`) break `_strip_comments`, so
   executable code can ride on a line the allow-list accepts as an annotation.
5. **high** — Lean `code_may_change=True` lets the candidate rewrite the
   `def`s a frozen theorem depends on (prove `f x = 0` by redefining `f`).

This change fixes all five without loosening anything else. Every existing test
must keep passing; tests that assumed the old, weaker behaviour may be updated
only where the new behaviour is strictly stricter.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. Escape tokens: anywhere, counted

- Match escape tokens on the RAW text (comments included, as today) with no
  `^` anchor and no line-locality: `\baxiom\b`, not `^\s*axiom\b`.
- Compare COUNTS, not presence: a violation is any token whose count in the
  candidate exceeds its count in the original (so an `axiom` mentioned in an
  original comment cannot mask a real new one).
- Lean escape list becomes: `sorry`, `admit`, `axiom`, `constant`, `opaque`,
  `native_decide`, `implemented_by`, `@[extern`, `unsafe`,
  `decreasing_by sorry` (covered by `sorry`), `debug.skipKernelTC`. Dafny adds
  `{:extern`. Verus adds `#[verifier::external`. Keep the existing entries.

### 2. Lean: declaration-level freeze (fixes 2 and 5)

Replace the Lean spec-line regex and `code_may_change=True` with a
declaration-level comparison, implemented as a pure function
`_lean_decls(text) -> list[tuple[kind, name, signature, body]]`:

- A declaration starts at a line whose first token (after optional attributes
  `@[…]` and modifiers `private`, `protected`, `noncomputable`, `partial`,
  `unsafe`) is one of `theorem`, `lemma`, `def`, `abbrev`, `instance`,
  `structure`, `inductive`, `class`, `axiom`, `constant`, `opaque`,
  `example`; it ends where the next declaration starts or at end of file.
- The SIGNATURE of a `theorem`/`lemma`/`example` is the text from the keyword
  to the `:=` (or the ` by` that begins a tactic proof) at bracket depth 0
  (count `(` `)` `[` `]` `{` `}` `⟨` `⟩`), across lines — never the first
  `:=` on the line. The BODY is the rest.
- Rules (each violation is `REFUTED` before any checker runs):
  - every declaration in the original must exist in the candidate with the same
    kind and name (`decl-removed`);
  - a `theorem`/`lemma`/`example` keeps its whitespace-normalised SIGNATURE
    (`spec-changed`); its BODY may change;
  - every other kind (`def`, `abbrev`, `instance`, `structure`, `inductive`,
    `class`) keeps its whole whitespace-normalised text (`code-changed`);
  - a declaration ADDED by the candidate is allowed only if it is a `theorem`
    or `lemma` (a helper lemma); anything else is `code-added`.
- Lean's `code_may_change` becomes irrelevant: the declaration rules above
  replace it. Keep the field on the dataclass for the other adapters.

### 3. Dafny / Verus annotation lines: no strings (fix 4)

- An ADDED line counts as an allowed annotation only when it contains no string
  literal at all: if the line contains `"` (which also catches every Rust raw
  string), it is never an annotation unless the line, stripped, STARTS with
  `//` (a pure comment line).
- Delete or bypass `_strip_comments` for the allow-list decision; the
  allow-list regex is matched on the line with leading whitespace removed and a
  trailing `//…` comment removed ONLY when the line contains no `"`.

### 4. Tests

In `tests/unit/test_verify_formal_check_py.py` add one regression test per
finding, each a candidate that must now be `REFUTED` with the named rule:

1. a Lean candidate that adds `constant foo : 2 + 2 = 5` and `theorem t := foo`
   → `escape-token` (`constant`);
2. a Lean theorem `theorem t (x : Nat := 0) : x = x := by rfl` whose candidate
   changes `x = x` to `True` after the inner `:=` → `spec-changed`;
3. `/- note -/ axiom cheat : False` on one line, and `private axiom cheat :
   False` → `escape-token`; an original whose comment mentions "axiom" and a
   candidate that adds one real `axiom` → `escape-token` (count rule);
4. a Verus candidate adding `assert(x == r#"a//b"#.len()); x = 0;` and a Dafny
   candidate adding `assert s == "//"; x := 0;` → `code-changed`;
5. a Lean candidate that rewrites `def f (x : Nat) := x` to `def f (x : Nat)
   := 0` while proving `theorem t : f 3 = 0` → `code-changed`; a Lean candidate
   that only changes a theorem's proof body and adds a helper `lemma` →
   not refuted by the rules (the checker then decides).

Existing tests: keep them passing; if one asserted the old weaker behaviour
(e.g. that a non-theorem Lean change was allowed), update only that assertion
and say why in a comment.

`tests/integration/test_formal_check_smoke.py`: add the five rule cases as CLI
subprocess runs asserting exit code 1 (`REFUTED`) — they are decided before any
toolchain is needed, so they run everywhere.

## Files in scope (touch ONLY these)

- `mini_ork/verify/formal_check.py`
- `tests/unit/test_verify_formal_check_py.py`
- `tests/integration/test_formal_check_smoke.py`

Do NOT touch any other file.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_formal_check_py.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_formal_check_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/formal_check.py tests/unit/test_verify_formal_check_py.py tests/integration/test_formal_check_smoke.py`

## Done when

1. All five review findings have a regression test that is `REFUTED` with the
   named rule.
2. Lean candidates may change only theorem/lemma proof bodies and add helper
   theorems/lemmas; any other change is refused before the checker runs.
3. Escape tokens are found anywhere on the raw text and compared by count.
4. A Dafny/Verus line containing a string literal is never accepted as an
   annotation.
5. All three verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
