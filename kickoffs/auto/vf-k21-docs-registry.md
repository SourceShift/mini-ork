# VF-K21: document the 2026-12 verification instruments and register their knobs

## Goal

The 2026-12-05 programme (`docs/research/2026-12-05-verification-oss-comparison.md`,
R1–R11) merged a set of new verification instruments and knobs. The canonical
docs and the controllable-feature registry do not mention any of them yet, so
an operator cannot find, price or switch them. This change documents every
merged instrument in the three canonical docs, registers the operator-facing
knobs in the feature registry, re-renders the wizard skill, and records an
implementation-status table in the research doc.

Ground every statement in the code on `main` — read each module before
describing it. Name ONLY modules and knobs that exist and are read by the
runtime: `tests/unit/test_verification_stack_doc_py.py` checks that every
module path and `MO_*` knob the verification-stack doc names exists and is
read.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## What merged (read these before writing)

| Item | Module(s) | Knobs | Default |
|---|---|---|---|
| Flaky-only overlap abstains | `mini_ork/certify/oracle.py` (`replay_check`) | `MO_REPLAY_FLAKY_ABSTAIN` | on |
| Flake registry | `mini_ork/verify/flake_registry.py`, `recipes/code-fix/verifiers/test.py` | `MO_FLAKE_REGISTRY`, `MO_FLAKE_REGISTRY_MIN` | shadow, 1 |
| Generated-test stability | `mini_ork/certify/codefix_terms.py`, `mini_ork/gates/suite_strengthen.py` | `MO_GENERATED_TEST_RUNS` | 3 |
| Changed-line coverage | `mini_ork/verify/changed_lines.py`, code-fix `test.py`, `mini_ork/verify/levels.py` | `MO_CHANGED_LINES`, `MO_CHANGED_LINES_PYTHON`, `MO_CHANGED_LINES_TIMEOUT_S` | shadow |
| Polyglot suite adequacy | `mini_ork/gates/mutation_engines.py`, `mini_ork/gates/suite_adequacy.py` | `MO_SUITE_ADEQUACY_POLYGLOT` | shadow |
| Edit-time guard hook | `mini_ork/verify/edit_guard.py`, `config/agent-claude-settings.json` | `MO_EDIT_GUARD` | shadow |
| Signed verdicts (the publisher attests from its level report; no verdict file needed) | `mini_ork/certify/attestation.py`, `mini_ork/cli/publisher.py`, `config/attestation.example.yaml` | `MO_ATTEST`, `MO_ATTEST_SIGNER`, `MO_ATTEST_KEY_NAME` | on, local |
| Ledger input digests | `mini_ork/verify/evidence_ledger.py` | (under `MO_EVIDENCE_LEDGER`) | — |
| Recheck | `mini_ork/verify/recheck.py` | — | — |
| Waiver register | `mini_ork/verify/waivers.py`, `mini_ork/cli/publisher.py` | `MO_WAIVER_REQUIRE_SIGNATURE` | off |
| AC graph | `mini_ork/verify/ac_graph.py` | — | — |
| Reviewer facts-only inputs | `mini_ork/review/narrative.py`, `mini_ork/cli/execute.py` | `MO_REVIEWER_NARRATIVE` | full |
| False-rejection audit | `mini_ork/verify/false_reject_audit.py` | — | — |
| Formal-proof checker | `mini_ork/verify/formal_check.py` | — | — |
| Candidate selection | `mini_ork/verify/select.py`, `mini_ork/verify/candidate_matrix.py`, `mini_ork/cli/candidates.py` | `MO_CANDIDATES_RUN_CMD` | — |
| Spec-test harness faults abstain | `recipes/framework-edit/verifiers/spec-tests.py` | — | — |
| Numbered verification commands | `mini_ork/cli/main.py`, `mini_ork/gates/profile_gate.py` | — | — |
| Code-fix candidate.diff (recheck input) | `recipes/code-fix/verifiers/test.py` | `MO_CODEFIX_CANDIDATE_DIFF` | on |
| Abstention propagates to a fixpoint | `mini_ork/cli/execute.py` | — | — |

Before writing, confirm each knob with `git grep -n "<KNOB>" -- mini_ork
recipes`; drop any row whose knob is not read (do not document a knob nothing
reads).

## Mechanism (exact spec)

### 1. `docs/architecture/verification-stack.md`

- Add rows to the "Where each instrument runs today" table for each item
  above that is an instrument (runs in / state), numbering them after the last
  existing one (⑰ onward), in the same style.
- Add one section per instrument, after the last existing section and before
  "Fixes the live runs found", in the same shape as ③/④: **What it checks**,
  **How it decides** (including what abstains and why it is never a pass),
  **Knobs**, **Evidence** (the file or payload key it writes), and **Source**
  (the R-number in the research doc). Keep each section short (≤ 25 lines).
- In "Turning a feature off", add the new master switches to the example
  block.

### 2. `docs/INTERNALS.md`

- §4.4 "Instruments that grade the apparatus": add rows for the flake registry,
  changed-line coverage, polyglot adequacy, generated-test stability and the
  false-rejection audit.
- §4.5 "What is enforced versus what is merely measured": add the new
  instruments to the right bullet (live / shadow / opt-in / manual).

### 3. `docs/operator/feature-flags.md`

Add a row per knob to the "Verification stack" table (variable, default,
effect), and a short "Candidate selection (`mini-ork candidates`)" subsection
naming `MO_CANDIDATES_RUN_CMD` as the test seam.

### 4. `mini_ork/features/registry.py` + the wizard skill

Register these as `Feature` entries next to the existing verification features
(non-premium, `cost_multiplier` honest: shadow instruments that only record cost
≈ 1.0; changed-line coverage and polyglot adequacy add one extra test pass —
use the existing additive/fixed cost models the way `assay_differential` does,
with a conservative `cost_multiplier` ≤ 1.2):

- `flake_registry` — `MO_FLAKE_REGISTRY`
- `changed_lines` — `MO_CHANGED_LINES`
- `polyglot_adequacy` — `MO_SUITE_ADEQUACY_POLYGLOT`
- `edit_guard` — `MO_EDIT_GUARD`
- `attest_verdicts` — `MO_ATTEST`
- `reviewer_facts_only` — `MO_REVIEWER_NARRATIVE` (enabled value `facts`)

Each needs a correct "off" value (read the module's mode parser: e.g. `0`).
Then run `python3 -m mini_ork.cli.features render-skill` so
`skills/wizard/SKILL.md`'s generated block matches; never hand-edit inside the
generated markers.

### 5. `docs/research/2026-12-05-verification-oss-comparison.md`

Append a section `## Implementation status (2026-12-05)` with one row per R-item:
what shipped, the module, its default (live / shadow / opt-in), and what is
still open (e.g. Lean/Dafny/Verus toolchains are not installed so the formal
checker's live path is z3-only here; the ledger binds inputs only under
`MO_EVIDENCE_LEDGER=enforce`; polyglot adequacy is not yet passed a base ref by
the code-fix verifier). Use `git log --oneline origin/main` to cite the commit
for each row.

## Files in scope (touch ONLY these)

- `docs/architecture/verification-stack.md`
- `docs/INTERNALS.md`
- `docs/operator/feature-flags.md`
- `docs/research/2026-12-05-verification-oss-comparison.md`
- `mini_ork/features/registry.py`
- `skills/wizard/SKILL.md` (generated block only, via `render-skill`)

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verification_stack_doc_py.py tests/unit/test_features_registry.py tests/unit/test_cli_features_set.py tests/unit/test_cli_main_feature_defaults.py tests/unit/test_features_store.py tests/unit/test_ide_pages_features.py tests/unit/test_web_features_route.py tests/unit/test_run_feature_flag.py tests/unit/test_settings_catalogue.py`
- `python3 -m mini_ork.cli.features check-skill`
- `python3 scripts/readme_claim_check.py`
- `python3 -m ruff check --select F,E9 mini_ork/features/registry.py`

## Done when

1. Every merged instrument has a section and a "runs today" row in
   verification-stack.md, an INTERNALS §4.4/§4.5 entry where it applies, and
   its knobs in feature-flags.md — naming only knobs the runtime reads.
2. The six operator-facing knobs are registered features with correct off
   values, and the wizard skill's generated block is re-rendered.
3. The research doc carries an implementation-status table with a commit per
   R-item and the honest open items.
4. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
