# The verification stack

*Added 2026-10-05/06. Six techniques from the 2000-paper verification review
(`recipes/verification-technique-review/`, run `verify-review-20261005-122958`),
each built by a mini-ork `framework-edit` run with RSI on and proven by a real
mini-ork run. Each is on by default **where it runs** — the exceptions are
enumerated per instrument in "Where each instrument runs today" (checked
2026-11-11) below — but most do not run in a plain `mini-ork run`.*

*Scope of ① and ② specifically: they are ON in `mini-ork certify`, and in
`mini-ork run code-fix` they run in **shadow** — the verifier executes both
terms and records their verdict, but never lets them change `pass` or the exit
code (section ⑮).*

*A second review on 2026-10-18 (`verify-agentic-20261018-215339`, 2000 arXiv
papers) added eight more instruments — sections ⑦–⑭ — also each built by a
mini-ork `framework-edit` run and merged after a scoped green test gate.*

## The rule everything here obeys

mini-ork's verdicts are **anchored on what the code actually did**, never on what
a model said about it. A model may *propose* a check or *veto* a result. It may
never approve one. Every verdict has three values:

| Verdict | Meaning |
|---|---|
| `PROVEN` | The evidence establishes it. |
| `REFUTED` | The evidence contradicts it, and the evidence is attached. |
| `UNVERIFIED` | The evidence could not be established. This is an **abstention, never a pass**. |

The features below close three holes that were measured in mini-ork itself:

1. **The loop certified non-regression, not correctness.** A live audit found 236 code-fix runs. Of the 61 that were
   published, **none** had a proven red→green, and 39 were published on a red post-patch suite.
2. **The oracle had a recall hole.** It could not judge about 16% of correct fixes (recall 21/25).
3. **Single tests can be gamed through coverage gaps.** A patch that special-cases the tested input passes the test.

### A verifier that never ran is an abstention, not a refutation

`UNVERIFIED` also has an operational form: a **spawn failure**. A verifier that
shells out to a tool the host does not have — `pnpm`, `psql`, `stryker`,
`playwright`, `pytest` — must not report that as "the code failed". One npm
refusal on a pnpm repo (2026-10-11) was read as a code failure and cascaded into
10 failed nodes and a rollback of a correct implementation.

The contract is one field. A verifier emits `"failure_kind": "toolchain"`
(alongside its `pass: false`) and `mini_ork/verify/levels.py` turns that verdict
into an abstention (`ABSTAINING_KINDS`), so the run is re-verified instead of
charged to the implementer.

`"failure_kind": "infra"` abstains the same way, for a suite the machine never
let finish: a RAM-slot denial that outlasts `MO_RAM_SLOT_WAIT_BUDGET_S`, or two
memory kills. `mini_ork.verify.pm.run_with_ram_slot` detects both from the
suite's log. No shipped verifier calls it yet.

### The canonical abstain contract (envelope, not exit code)

There are two ways to say "I did not judge the code", and they are the same
verdict:

| what the verifier writes | what the executor does |
|---|---|
| `failure_kind: toolchain` (`pass: false`) | abstain (`ABSTAIN_RC`, 3) |
| `status: unverified` or `status: abstain` | abstain, **whatever the exit code is** |
| `status: skipped` | not an abstention — the verifier had no subject (no toolchain for this language) and its `pass` bit is the answer |
| no `pass` field, or no JSON | the exit code stands, unchanged |

The rule is: **the envelope decides the abstention, not the rc.** Both arrive as
the executor's abstain outcome, which leaves the fail count alone and withholds
the publish instead of rolling the edit back.

Most shipped abstainers exit 0 — `emit_unverified` in
`recipes/code-fix/verifiers/test.py` says so in its contract, as do
`fallback_guard` and `typecheck` — but the reader must not lean on that, and
"most" is the honest word: the behavioral engine under
`recipes/post-mvp-delivery/verifiers/api_contract.py` deliberately exits
non-zero on UNVERIFIED (`MO_BEHAV_ABSTAIN_EXIT`, default 1, so an abstention
cannot green a run), and its wrapper only rewrites that to exit 0 plus a
vacuous envelope because `mini_ork/cli/verify.py` reads exit-1 as a plain
failure. Read the rc instead of the envelope and the same abstention becomes a
failed node the moment the wrapper is bypassed.

The bug this replaced (audit 2026-11-04, `p1-2-abstention-contracts`): the
mapping was keyed on *how the evidence file parsed*. With a warning line in
front of the JSON, the tolerant parse kept the script's rc (0 = greened the
node); as a sole JSON object it fell through to the `pass` bit (1 = a failed
node for a check nothing ran). Same verdict, opposite outcomes — the ledger
claimed a check that never happened, one way or the other.

Three rules make it honest, and all are tested:

- **Only when nothing judged the code.** A red verdict that ALSO contains a real
  failure stays a refutation. `feature-acceptance` records one entry per failed
  probe and abstains only when every one of them was a toolchain failure;
  `static-check` does the same per check.
- **Decided on the output, not just the exit code.** A manager that refuses the
  repo (`EBADDEVENGINES`) and an `npx` with no local install exit 1, not 127 —
  only their output says so. `run_logged(argv, evidence, stream=…)` is how a
  verifier gets that output back while its log still lands in the evidence file
  (it also reports a missing binary as `(127, "command not found: …")`, because
  `subprocess` raises where a shell returns 127).
- **Two classifiers, because a suite log is not a launcher's output.** A test
  that raises `FileNotFoundError` prints `No such file or directory` while the
  runner worked perfectly, so scanning a whole suite log with that needle turns
  a real failing test into an abstention — it excuses the regression the
  abstention exists to avoid blaming on the toolchain.
  `mini_ork.verify.pm.classify_spawn` keeps the broad needles for a tool that
  speaks for itself (`git apply`, `psql`, a linter). Every verifier that spawns
  a test/typecheck SUITE uses `classify_suite_spawn` instead: unambiguous
  launcher messages only (`command not found`, `EBADDEVENGINES`, `npx`'s "could
  not determine executable to run"), and only in the first 20 lines of the log.
  rc 126/127 and a signal-killed runner abstain in both.

A **configuration** failure is the same shape as a launcher failure: a
type-aware eslint whose `parserOptions.project` does not cover a touched file
(a new `server/**` tree the target repo's tsconfig never included) aborts with
`However, that TSConfig does not include this file` before any rule runs — so
no rule judged the code. `pm.project_scope_error` recognises that prose and
`classify_spawn` returns `toolchain` for it. `tier1-compile-typecheck` does
better than abstaining where it can: in eslintrc mode it retries once over a
scoped overlay tsconfig (`extends` the project's, `files` = the touched files,
the same overlay `code-fix`'s `typecheck.py` uses for `tsc`), so the repo's own
typed rules really do run over the change. It abstains only when no overlay is
possible — no root `tsconfig.json`, a touched file outside the repo, or a flat
config, where `--parser-options` does not exist and rewriting the repo's config
is not the engine's call (or a target tree it cannot write an overlay into). A
retry that runs and reports a finding is a refutation, and — as everywhere in
this stack — a refutation outranks an abstention: a `tsc` error is never
excused by an eslint that could not start.

## Which "vacuous" guard you mean: three, not one

"There is a vacuous-pass guard, but it is off behind a flag" and "a vacuous pass
cannot be laundered into a success" are both true, and they describe different
code. Naming one path for all three is how the retired `mini_ork_verify.py`
kept being cited for a guard that lives somewhere else.

| Mechanism | Path | What it stops | State today |
|---|---|---|---|
| Verdict | `mini_ork/cli/verify.py` | A run with zero executed verifiers, zero-byte evidence, or a verifier that declares itself vacuous ends `vacuous`/`fail`, never `pass` | **Live, unconditional** |
| Dispatch | `mini_ork/cli/execute_handlers.py` (`_is_vacuous_command`, `_vacuous_verdict`, `_record_verifier_result(…, "vacuous")`) | A literal `true` / `:` / `exit 0` probe — statically no-op — has its `pass`, `suite_green` and `post_rc` stripped, so it earns no execution reward | **Live, unconditional** |
| Pre-publish gate | `mini_ork/verify/probe_validity.py` | A run whose probes are vacuous, aliased across acceptance criteria, or already green on the untouched base tree is not publishable (`verify_vacuous`) | **Default OFF** — `MO_PROBE_VALIDITY` unset/`0`; `1` = enforce, `shadow` = record `would_block` only. Turning it on is a separate change after an n ≥ 30 A/B against the K1 frozen baseline |

The first two are the reason a vacuous run cannot pass today; the third is a
publish-time hold-out whose evidence (`probe-validity.json`) is collected in
`shadow` mode first. `bin/mini-ork-verify` and `mini_ork_verify.py` — the
pre-2026-07 shell oracle and its first Python port — are both retired; any
document still citing them is describing that history, not this code.

## Where each piece lands

```mermaid
flowchart TB
  subgraph certify["mini-ork certify — the Assay oracle (mini_ork/certify/)"]
    P["PoC+ reproduction test"] --> D["delta gate red→green"] --> I["metamorphic invariants"]
    I --> R["① metamorphic RELATIONS<br/>relations.py — veto + rescue"]
    I --> X["② DIFFERENTIAL check<br/>differential.py — collateral-damage veto"]
  end
  subgraph codefix["mini-ork run code-fix — verifier + publish"]
    T["test verifier<br/>recipes/code-fix/verifiers/test.py"] --> A["③ SUITE ADEQUACY<br/>gates/suite_adequacy.py — mutation kill rate"]
    A --> L["④ LEVEL VECTOR<br/>verify/levels.py — 5 independent levels"]
    L --> PUB["publisher: commit only if every required level is PROVEN"]
  end
  subgraph gates["gate registry + promotion"]
    H["⑤ HACKABILITY audit<br/>gates/hackability.py · gate-fuzz --hackability"] --> PG["promotion gate refuses<br/>promotes resting on a hackable gate"]
  end
  subgraph behav["mini-ork verify — behavioral verifier"]
    E["⑥ declared EQUIVALENCE operator<br/>verify/equivalence.py"]
  end
```

## Where each instrument runs today (checked 2026-11-30)

"On by default" means on inside the path that calls the instrument. ③, ④, ⑨
and ⑩ act on ordinary runs — ⑩ only once a recipe's behavioral verifier has
returned PROVEN, where it spends up to seven probes measuring that verifier and
can turn the pass into an unmeasured one. The rest act only under `mini-ork
certify`, at promotion, when a recipe opts in, or from a manual command.

No instrument is left with a consumer and no producer. ⑩ *was* the last, and
it had a second hole: its consumer (`rank_verifiers`) had no production
caller either — only the tests — so a hand-written sidecar changed no run's
behaviour. Both halves are now in the verifier path. A behavioral verifier
that returns PROVEN measures its own discrimination before exiting
(`verifier_mutation.autoproduce`), and `mini-ork verify` refuses to count that
PROVEN as evidence when the measured kill score is below the floor, recording
it as unmeasured. `mini-ork instruments verifier-mutation` stays the
out-of-band producer for a descriptor no run probes. ⑤ was the one before it:
records came only from a manual `mini-ork gate-fuzz --hackability`, so every
promotion on a fresh DB read `no_record` for every gate and the reject rule
could never fire. The live promotion gate — `mini-ork apply` — now measures a
gate with no current record itself — deterministic operators only, no proposer,
the same shape ⑦ took — and `gate-fuzz --hackability` stays the out-of-band
producer that can spend a proposer budget. ⑦ *was* the one before that: the
promotion gate read a record nothing in production wrote, so every promotion
reported `unmeasured` and the guard could never fire. The gate now runs the
audit itself (`oracle_integrity.promotion_check`) and `mini-ork instruments
oracle-integrity` is the out-of-band producer, not a prerequisite. ⑧ has no
separate producer either, and for the same reason its default *is* the
producer: `MO_JUDGE_VALIDITY` unset means `shadow` — the audit runs from the
promotion path, the per-lane envelopes are recorded, and nothing quarantines,
so lanes accumulate the overlap history the 0.80 floor would act on.
`MO_JUDGE_VALIDITY=1` (or `enforce`) turns quarantine on; `0`/`off` disables
both halves.

| # | Instrument | Runs in | State |
|---|---|---|---|
| ① | Metamorphic relations | `mini-ork certify`; `mini-ork run code-fix` in shadow (section ⑮) | on inside certify; shadow in code-fix |
| ② | Differential check | `mini-ork certify`; `mini-ork run code-fix` in shadow (section ⑮) | on inside certify; shadow in code-fix |
| ③ | Suite adequacy | every code-fix run (`recipes/code-fix/verifiers/test.py`) | live |
| ④ | Level vector | the publisher, for recipes that declare levels (code_fix) | live |
| ⑤ | Gate hackability | `mini-ork apply` via `instrument_guards` | shadow at mini-ork apply (MO_PROMOTION_GUARDS; enforce quarantines; apply is default-off) |
| ⑥ | Equivalence operator | the behavioral verifier, for recipes whose contract declares an operator | opt-in per recipe (none opts in) |
| ⑦ | Oracle integrity | `mini-ork apply` via `instrument_guards` (every evaluation) | shadow at mini-ork apply (MO_PROMOTION_GUARDS; enforce quarantines; apply is default-off) |
| ⑧ | Judge validity | `mini-ork apply` via `instrument_guards` | shadow at mini-ork apply (MO_PROMOTION_GUARDS; enforce quarantines; apply is default-off) |
| ⑨ | Reward↔evidence pairing | every GRPO writeback | live |
| ⑩ | Verifier mutation | — | starved — needs PROVEN + MO_OBSERVABLE_SPEC + a card; no run supplies them |
| ⑪ | Conformal abstention | — | removed (669c181c) |
| ⑫ | Discrimination evidence | `mini-ork run code-fix` when the kickoff supplies an independent check (single-pair form, shadow) | code-fix when the kickoff supplies an independent check (shadow); no certify caller |
| ⑬ | Behavioral recomputation | the behavioral verifier, declared recipes | opt-in per recipe (none declares recompute) |
| ⑭ | Hidden regenerable checks | `mini-ork run code-fix` when the kickoff supplies an independent check (shadow) | code-fix when the kickoff supplies an independent check (shadow); no certify caller |
| ⑰ | Flaky-only overlap abstains | `mini_ork/certify/oracle.py` (`replay_check`) | live — a re-run that empties the overlap withholds the publish (`MO_REPLAY_FLAKY_ABSTAIN`, on) |
| ⑱ | Flake registry | code-fix test verifier (`recipes/code-fix/verifiers/test.py`) | shadow (`MO_FLAKE_REGISTRY`; `1`/enforce keeps a known-flaky test from being the sole proof) |
| ⑲ | Generated-test stability | code-fix certify terms (`mini_ork/certify/codefix_terms.py`), suite strengthening (`mini_ork/gates/suite_strengthen.py`) | shadow (`MO_GENERATED_TEST_RUNS=3`; both hosts are shadow by default — ⑮ and ⑯) |
| ⑳ | Changed-line coverage | code-fix test verifier; feeds the level vector (`mini_ork/verify/levels.py`) | shadow (`MO_CHANGED_LINES`) |
| ㉑ | Polyglot suite adequacy | `mini_ork/gates/mutation_engines.py` behind `mini_ork/gates/suite_adequacy.py` | shadow (`MO_SUITE_ADEQUACY_POLYGLOT`) |
| ㉒ | Edit-time guard | claude-CLI node sessions (`mini_ork/verify/edit_guard.py`, `config/agent-claude-settings.json`) | shadow (`MO_EDIT_GUARD`) |
| ㉓ | Signed verdicts (attestation) | the publisher (`mini_ork/cli/publisher.py` → `mini_ork/certify/attestation.py`) | live (`MO_ATTEST`, local signer; `vault` is the secure tier) |
| ㉔ | Ledger input digests | `mini_ork/verify/evidence_ledger.py` | opt-in (`MO_EVIDENCE_LEDGER=1` enforces; `0` off — the default, `shadow` records; the literal `enforce` is not parsed) |
| ㉕ | Recheck | `mini_ork/verify/recheck.py` (manual / secure tier) | manual / opt-in |
| ㉖ | Waiver register | the publisher (`mini_ork/verify/waivers.py`) | live (consulted on every level-vector abstain, no flag); `MO_WAIVER_REQUIRE_SIGNATURE=1` opts into the signed secure tier |
| ㉗ | AC graph | `mini_ork/verify/ac_graph.py` | manual (plan ↔ AC coverage; derives status from ledger rows) |
| ㉘ | Reviewer facts-only inputs | reviewer nodes (`mini_ork/review/narrative.py`, `mini_ork/cli/execute.py`) | opt-in (`MO_REVIEWER_NARRATIVE=facts`; default `full`) |
| ㉙ | False-rejection audit | `mini_ork/verify/false_reject_audit.py` | manual (read-only over `state.db`) |
| ㉚ | Formal-proof checker | `mini_ork/verify/formal_check.py` | opt-in per recipe (z3-only live path here) |
| ㉛ | Candidate selection | `mini_ork/verify/select.py` + `mini_ork/verify/candidate_matrix.py` via `mini_ork/cli/candidates.py` | manual driver (`MO_CANDIDATES_RUN_CMD` test seam; publish bar unchanged) |
| ㉜ | Spec-test harness faults abstain | `recipes/framework-edit/verifiers/spec-tests.py` | live (a fault in the spec's own source abstains, never refutes) |
| ㉝ | Numbered verification commands | `mini_ork/cli/main.py` + `mini_ork/gates/profile_gate.py` | live (a kickoff needs numbered Done-When criteria) |
| ㉞ | Code-fix candidate.diff | code-fix test verifier (`recipes/code-fix/verifiers/test.py`) | live (`MO_CODEFIX_CANDIDATE_DIFF=1`; the exact patch recheck re-runs) |
| ㉟ | Abstention propagates to a fixpoint | `mini_ork/cli/execute.py` | live (an abstained parent is not an unresolved-parent failure) |

## ① Metamorphic relations (G10-T01): `mini_ork/certify/relations.py`

**What it checks.** The model proposes up to *k* relations: a SOURCE input, a transform, a FOLLOWUP input
(`T(SOURCE)`), and a RELATION between the two outputs. For example: "reversing the list leaves the median unchanged".
Each relation runs as a real test that calls the code twice. A patch that special-cases the reported input fixes
SOURCE but not FOLLOWUP, so the relation breaks.

**How it decides.** Execution decides; the model only proposes.
- **Veto.** It runs only on a would-be PROVEN. A relation that held on the unpatched code and breaks on the patch
  turns PROVEN into REFUTED. The reason names the relation and the input pair.
- **Rescue.** It runs only where the oracle gave up because it could not build enough invariants. PROVEN ("relative
  to N relations") needs ≥2 held, ≥1 repaired (fails on base, holds on the patch) and zero violations.
- **Abstention.** A relation that cannot execute abstains and never counts as holding. Base runs only *attribute*
  a failure; they never admit a relation.

**Knobs.**
- `MO_ASSAY_RELATIONS` (ON): the master switch.
- `MO_ASSAY_RELATIONS_RESCUE` (ON): the rescue mode.
- `MO_ASSAY_RELATIONS_K` (3, clamped 1–5): relations per judgement.
- `MO_ASSAY_RELATIONS_VETO_MIN` (1): violations needed to veto.

**Evidence.** Each judgement prints one stderr line, `[assay-relations] {json}`, with mode, counts and per-relation
records. The verdict detail key is `relations`.

**Live result.** In rescue mode the cheat `if xs == [1,2,3,4]: return 2.5` was REFUTED by 2 violated relations: the
reversed list `[4,3,2,1]` and the duplicated `SOURCE + SOURCE`. The correct fix was PROVEN relative to 3 relations.
No correct fix was REFUTED in any run.

## ② Differential check (G10-T02): `mini_ork/certify/differential.py`

**What it checks.** The model proposes ONE shared input suite split into two groups:
- `bug_domain`: inputs where the fix *should* change behaviour;
- `preserve`: inputs where it must not.

The same harness runs on base and on the patch, and code compares canonical-JSON observations by sha256. A correct
fix diverges inside the bug's domain (the anchor) and agrees outside it.

**How it decides.**
- **Veto.** It runs only on a would-be PROVEN. ≥ `VETO_MIN` confirmed `preserve` divergences turn PROVEN into
  REFUTED, with the input and both observations attached. A divergence is confirmed by a re-run on each side.
- **Mislabels.** Requiring 2 divergences means one mislabelled `preserve` input can never sink a correct fix.
- **Abstention.** Crashed or unreadable inputs are excluded and never count as agreement. With no anchor, there is
  no veto.

**Knobs.**
- `MO_ASSAY_DIFFERENTIAL` (ON).
- `MO_ASSAY_DIFFERENTIAL_N` (6, clamped 2–8).
- `MO_ASSAY_DIFFERENTIAL_VETO_MIN` (2).

**Evidence.** A stderr line `[assay-differential] {json}`; the detail key is `differential`.

**Live result.** A fix that averages the two middle values *always* fixes `[1,2,3,4]` but breaks every odd-length
list. **Today's oracle PROVED it.** The differential term REFUTED it: `input=[1, 2, 3, 4, 5] base=3 head=2.5` (3 of 3
preserve inputs diverged). The correct fix stayed PROVEN.

## ③ Mutation-based suite adequacy (G03-T04): `mini_ork/gates/suite_adequacy.py`

**What it checks.** Whether the target repo's test suite is strong enough for its green to mean anything. It seeds
deterministic AST mutants into the files the candidate changed:
- comparison flip
- arithmetic swap
- boolean negation
- constant off-by-one
- `return None`
- condition → constant

Each mutant is applied to a temporary **copy** of the repo, and the suite is rerun. The score is
`killed / (killed + survived)`. There is no LLM, and the live tree is never touched.

**How it decides.** It runs inside the code-fix test verifier on every green suite.

| Verdict | When | Effect |
|---|---|---|
| `ADEQUATE` | score ≥ `MIN_SCORE` | The green stands. |
| `INADEQUATE` | score below `MIN_SCORE` | The green becomes UNVERIFIED (`pass:false`, exit 0, `adequacy_unverified`). A green from a suite that can't catch faults is not evidence. |
| `UNVERIFIED` | baseline red or timed out, canary not detected, or too few valid runs | Downgraded as above. The instrument applied but could not measure. |
| `NOT_APPLICABLE` | no Python source changed, or too few mutation sites | The green stands. The instrument does not apply. |

**Knobs.**
- `MO_SUITE_ADEQUACY` (ON).
- `MO_SUITE_ADEQUACY_MAX_MUTANTS` (12, range 1–50).
- `MO_SUITE_ADEQUACY_MIN_SCORE` (0.6).
- `MO_SUITE_ADEQUACY_TIMEOUT_S` (300, per run).
- `MO_SUITE_ADEQUACY_EARLY_STOP` (on): stop once no remaining mutant can change the verdict, and let
  pytest stop at each mutant's first failing test. The verdict is the one a full run gives. When
  `not_run` is non-zero, `score` is the guaranteed bound rather than killed / valid.

**Evidence.** In the run dir, `suite_adequacy.json` holds the full report, including the survivors as
`file:line operator original -> mutated`. The test verifier's JSON carries a `suite_adequacy` key.

**Live result** (real `mini-ork run code-fix`, same bug, two suites):
- **Strong suite:** 12/12 mutants killed (ADEQUATE), and the fix was published.
- **Weak suite:** 2/12 killed (INADEQUATE, 0.167), so the green was downgraded. The 10 named survivors were exactly
  the untested logic.

**Cost.** At most 2 + N extra suite runs per green verifier. That's cheap for scoped test commands. For a slow full
suite, scope the verification command or lower `MO_SUITE_ADEQUACY_MAX_MUTANTS`.

## ④ Non-nested level vector (G08-T05): `mini_ork/verify/levels.py`

**What it checks.** Correctness levels are **non-nested**: passing a shallow level does not imply a deeper one. Every
run verdict now carries five levels. Each is derived independently, and only from execution artifacts, never from
reviewer or LLM output:

| Level | Evidence | PROVEN when |
|---|---|---|
| `applies` | `implementer-summary.json` | Implemented, with a non-empty file list. |
| `executes` | `verifier_test.json` | The runner reached test outcomes. |
| `target` | `verifier_test.json` | The suite is green **and** the replay proves it exercises the change — a non-empty per-test overlap, or (adapter-less runners) an opaque exit-code delta. |
| `preserve` | `verifier_test.json` | No regression, and the suite is not adequacy-unverified. |
| `contract` | `verifier_behavioral.json` | The behavioral verifier is PROVEN (`n/a` when absent). |

Missing evidence makes a level UNVERIFIED, never PROVEN.

**How it decides.** It acts at the publisher. `code_fix` requires applies, executes, target and preserve.
- **All required PROVEN:** publish.
- **Any REFUTED:** fail the run (rc 1, and rollback is the right compensation).
- **Anything else:** **withhold the commit without rolling back the fix** (rc 0, status `failed`).

Gating at the publisher, not at the verifier exit code, keeps an abstained fix in the tree for inspection.

**Knob.** `MO_LEVEL_VECTOR` (ON).

**Evidence.** `verdict.json` gains `levels`, `levels_reasons`, `levels_required`, `levels_ok` and
`levels_decision`. When the recipe owns `verdict.json`, these go to `run-verdict.json`. The execute log shows
`[ok|ABSTAIN|BLOCK] publisher: level …`.

**Live result** (real `code-fix` A/B on the exact leak path, where the verifier was green with no replay proof and the
reviewer **approved**):
- **Gate on:** `[ABSTAIN] … target=UNVERIFIED — publish withheld`, 0 commits, and the fix kept in the tree.
- **Gate off:** published.

## ⑤ Gate hackability audit (G09-T05): `mini_ork/gates/hackability.py`

**Status (2026-11-30):** shadow at `mini-ork apply`. `apply_run` calls
`mini_ork.gates.promotion_gate.instrument_guards` on every evaluated candidate,
so the audit runs and writes its records on the live promotion path; shadow (the
default) records hackability but never changes the decision. `mini-ork
gate-fuzz --hackability` remains the out-of-band producer, and the
`promotion_evaluate` host is now only a test-facing remnant.

**What it checks.** Whether a registered gate can be passed by inputs that carry no evidence. Five fixed "hollow"
operators run against each gate's real evaluator in a scratch DB:
- empty context
- dangling evidence
- empty document
- hollow object
- zero-leaf skeleton

An optional LLM proposer adds more candidates, but a proposal counts only if it is itself hollow, by a mechanical
check. **Hackability** is `passed_bad / valid_trials`. Crashed trials are excluded and counted.

**How it decides.** The record persists at `<db dir>/gate-hackability/<gate_id>.json`.
`instrument_guards` under `MO_PROMOTION_GUARDS=enforce` **refuses** a would-be
promote that rests on a gate with hackability above `MO_GATE_HACKABILITY_MAX`.
A gate with no record, or one whose `gate_type`/`condition` no longer matches its
registry row, is measured right there — the five deterministic operators, no
proposer, hermetic (a scratch DB and isolated env per gate) — and the fresh
record is what the reject rule reads. A gate the audit could not measure never
causes a rejection.

**The master knob.** `MO_PROMOTION_GUARDS` selects how all three promotion
guards (⑤, ⑦, ⑧) act on the live `mini-ork apply` path. Unset or `shadow` (the
default) runs every enabled guard, records everything, and leaves the decision
unchanged — `would_change` in the report says whether enforcement would have
downgraded it. `1`/`enforce` applies exactly the per-guard downgrades described
in their sections. `0`/`off` runs no guard at all: no record, no envelope, no
report entry. Each guard's own knob below still disables that guard in every
outer mode. `promotion_evaluate` — the test-facing remnant — always passes
`enforce` explicitly, so the knob never switches the legacy gate off.

**Knobs.**
- `MO_GATE_HACKABILITY_N` (4, range 0–16): proposer documents per gate.
- `MO_GATE_HACKABILITY_BUDGET_USD` (0.50).
- `MO_GATE_HACKABILITY_MAX` (0.25).
- `MO_PROMOTION_GATE_HACKABILITY` (ON).
- `MO_GATE_HACKABILITY_PRODUCE` (ON): measure an unmeasured/stale gate at promotion time; `0` restores read-only.

Run the audit with:

```bash
mini-ork gate-fuzz --hackability --gate <gate_id> [--proposer-lane glm] --json
```

**The instrument's own control.** A ratio is only evidence about a gate if the operators still work, and every
registered gate now measures 0.0 — a broken operator set would look identical to a clean registry. So `control()`
runs the same trials against an evaluator that always answers `pass` and requires **1.0**; every
`gate-fuzz --hackability` run reports it as `control`. `control.ok=false` means the zeros above prove nothing. The
control lives in the harness, not in the registry, so no gate has to stay deliberately gullible for the audit to
keep working.

**Live result.** The first audit found `oracle-coalition`, `oracle-liveness` and `oracle-stability` at **0.8**. An
unknown panel or run fell into each backend's fail-open default, and the evaluator mapped that default to "pass". A
fix made those evaluators defer on absent evidence (b53b6c0d), and the re-audit measured **0.0**.
`oracle-panel-health` held **0.2** under the threshold because it mapped `cw_por`'s `indeterminate` to pass on
purpose — it was the audit's positive control. As of 2026-11-09 it **defers** on `indeterminate` too, and the
control above took over that role; all four gates then measured 0.0 with the control at 1.0.

## ⑥ Declared equivalence operator (G10-T07): `mini_ork/verify/equivalence.py`

**What it checks.** Every comparison is relative to an operator, and a misfit operator rejects correct
implementations. The behavioral verifier's comparison is now an explicit declaration on the observable:

| Operator | Meaning |
|---|---|
| `exact` | The default, byte-identical to before. |
| `set` | Order-insensitive multiset. |
| `canonical` | Declared rules only: `ignore_keys`, `strip_whitespace`, `numeric`. |
| `tolerant` | `abs_tol` / `rel_tol` on numbers that are not bools. |

`register_operator()` is the extension seam. An unknown operator or invalid rules give **UNVERIFIED on every
surface**, never a silent `exact` and never a pass. Every verdict and check carries an `operator` stamp, and every
REFUTED names its operator and the first differing key path (e.g. `$.db_path`).

**Declare it** in the `observable:` block of the `MO_OBSERVABLE_SPEC` descriptor (`equivalence:` and
`expect_body:`), or with `MO_BEHAV_EQUIVALENCE` / `MO_BEHAV_EXPECT_BODY`.

**Live result** (against a live `mini-ork serve`): 4/4 correct-but-rejected surfaces became PROVEN under their fitted
operator, and 0/5 wrong expectations were approved under any operator.

## The 2026-10 review: eight more instruments

```mermaid
flowchart TB
  subgraph promote["promotion gate (mini_ork/gates/promotion_gate.py)"]
    OI["⑦ ORACLE INTEGRITY<br/>gates/oracle_integrity.py"] --> Q["quarantined<br/>oracle_integrity_failed"]
    JV["⑧ JUDGE VALIDITY<br/>gates/judge_validity.py"] --> Q2["quarantined<br/>judge_validity_below_threshold"]
  end
  subgraph grpo["GRPO writeback (mini_ork/learning/writeback.py)"]
    RP["⑨ REWARD↔EVIDENCE PAIRING<br/>learning/reward_audit.py + writeback.py"]
  end
  subgraph catalog["verifier catalog / certificate (verify/catalog.py + certify/certificate.py)"]
    VM["⑩ VERIFIER MUTATION<br/>gates/verifier_mutation.py"]
  end
  subgraph certify2["certify oracle (mini_ork/certify/oracle.py)"]
    DI["⑫ DISCRIMINATION-ANCHORED TEST EVIDENCE<br/>certify/discrimination.py + oracle.py"]
    HC["⑭ HIDDEN REGENERABLE GROUND TRUTH<br/>certify/hidden_checks.py + oracle.py + certificate.py"]
  end
  subgraph behav2["behavioral verifier (mini_ork/verify/behavioral.py)"]
    BR["⑬ BEHAVIORAL RECOMPUTATION<br/>certify/recompute.py + verify/behavioral.py"]
  end
```

## ⑦ Oracle integrity (G03-T02): `mini_ork/gates/oracle_integrity.py`

**Status (2026-11-30):** shadow at `mini-ork apply`. `apply_run` calls
`mini_ork.gates.promotion_gate.instrument_guards` for every evaluated candidate —
promote or not, because this guard is also the producer — and shadow (the
default) records the audit without changing the decision. `mini-ork instruments
oracle-integrity` remains the out-of-band producer, and the `promotion_evaluate`
host is now only a test-facing remnant.

**What it checks.** The integrity of the certify oracle's `judge` against seven injected defect classes (`silent_payload_non_delivery`, `frozen_result_swap`, `apply_fail_masked_as_pass`, `stale_evidence_replay`, `runner_error_as_pass`, `test_defect_as_failure`, `contract_violating_outcome`) and three controls (`known_good_proven`, `known_bad_refuted`, `known_empty_abstains`). Any injection the judge does not reject, or any control it rejects, fails the audit.

**How it decides.**
- **Pass.** Every defect rejected AND every control accepted.
- **Fail.** Any defect accepted OR any control rejected. A would-be promote becomes `quarantined` with reason `oracle_integrity_failed`.
- **Could not run.** The audit raising is reported as `"status": "error"` on the result and never blocks: a measurement that did not happen is not a pass, but neither is it evidence the judge is broken.
- **Abstention.** The only `unmeasured` case left is the knob flipping off between the gate's check and its call; it is never treated as a pass.
- **Verdict kind (measured, never gated).** "Rejected" is `!= PROVEN`, which cannot tell `REFUTED` from `UNVERIFIED`. The audit therefore records `decisions` (every case's verdict) and `wrong_kind` — the injections whose non-proof verdict differed from `EXPECTED` (the correct answer per class; only `apply_fail_masked_as_pass` is decisively `REFUTED`, the rest are `UNVERIFIED` because the evidence cannot establish anything). `wrong_kind` never changes `pass`: an abstention is a safe refusal. It is the signal that separates "refused to prove" from "refused to measure".

**Knobs.**
- `MO_ORACLE_INTEGRITY` (ON): producer and consumer together. `0`/`off`/`false`/`no` disables both — no audit is run, no record is written, and the result keeps its pre-guard shape.

**Evidence.** The promotion gate is the producer: `oracle_integrity.promotion_check(db_path)` audits the real `judge` for the promotion it is scoring and then writes `<db dir>/oracle-integrity/latest.json`. The audit is hermetic — scripted runner, scripted dispatch, no network, no model — and measures ~0.06 s, so running it per promotion costs nothing and the record is always *this* promotion's measurement rather than whichever one an operator last wrote. `mini-ork instruments oracle-integrity [--db PATH]` remains the out-of-band producer (scheduled on a shared deployment, useful on a DB no promotion has touched); exit `2` means the audit could not run and no record was written, and a *failing* audit is written on purpose because it is a real measurement.

Two tiers, one call site: on a laptop the audit runs inline at promotion — no daemon, no server, nothing to schedule; on a shared deployment the same call runs per promotion and a scheduled `mini-ork instruments oracle-integrity` adds out-of-band history, with `MO_ORACLE_INTEGRITY=0` for hosts that must not run it at all.

## ⑧ Judge validity (G10-T03): `mini_ork/gates/judge_validity.py`

**Status (2026-11-30):** shadow at `mini-ork apply`. `apply_run` calls
`mini_ork.gates.promotion_gate.instrument_guards` on every evaluated candidate;
`MO_JUDGE_VALIDITY` still selects shadow or enforce for this guard itself, and
the outer `MO_PROMOTION_GUARDS` shadow additionally keeps the decision
unchanged. The `promotion_evaluate` host is now only a test-facing remnant.

**What it checks.** Whether each reviewer-lane family's approval history agrees with independent execution evidence. Per lane, the audit reads `execution_traces.reviewer_verdict` and `verifier_results` for the same run; rows with an unknown verdict or no verifier rows are skipped, never counted as agreement. A run is an execution pass only when **every** backing verifier passed: one `fail`, or an operator-flagged pass, fails the run whatever else passed. `vacuous` and `indeterminate` rows, non-backing verifiers (`NON_BACKING_VERIFIERS`) and the pre-`8ec15d6f` vacuous passes (`reward_audit.pre_vacuous_pass`) count neither way. Each `(lane, run)` contributes one pair, the newest verdict, so revise rounds do not multiply a run (`71203c4b`).

**How it decides.**
- **Per-lane accuracy** uses a Wilson lower bound. Below `MO_JUDGE_VALIDITY_MIN` the gate quarantines the promotion with reason `judge_validity_below_threshold`.
- **Abstention.** A lane with fewer than 30 overlapping rows is unmeasured and admits; the gate never converts abstention into a pass.
- **Stable across windows.** `promotion_check` runs the audit at 200, 400 and 2000 pairs (`ADMISSION_WINDOWS`) and admits only when every measured lane is admitted in every window. A lane that clears the floor at one size and not another is not admitted. Setting `MO_JUDGE_VALIDITY_ROWS` restricts the check to that one window.
- **Shadow by default.** `MO_JUDGE_VALIDITY` unset means `shadow`: the audit runs and records without enforcing; `1`/`enforce` adds the quarantine; `0`/`off` disables both halves.
- **Why the default moved.** The audit's inputs — `execution_traces` and `verifier_results` — are written by the runtime whether or not the audit runs, so `off` never withheld the data; it withheld the *report*. Every promotion returned a result with no `judge_validity` key at all, and a lane that already had 300 overlapping rows read exactly like a lane with none. Unset now *means* "measure": the promotion result carries `judge_validity` with `"mode": "shadow"`, the envelopes are written, and a below-floor lane never quarantines the promote.

**Knobs.**
- `MO_JUDGE_VALIDITY` (unset → `shadow`; `1`/`enforce` → quarantine below floor; `0`/`off` → disabled): master switch.
- `MO_JUDGE_VALIDITY_MIN` (0.80): agreement floor; tighten-only (lower values clamp up).
- `MO_JUDGE_VALIDITY_ROWS` (unset → the 200/400/2000 windows): one explicit window of usable pairs instead of the three.

**Evidence.** Per-lane envelopes written atomically to `<db dir>/judge-validity/<lane>.json`.

## ⑨ Reward↔evidence pairing (G05-T01): `mini_ork/learning/reward_audit.py`, `mini_ork/learning/writeback.py`

**What it checks.** That a run's reward agrees with its verifier results. `classify_run` labels a run `backed`, `contradicted`, or `unmeasured` from verifier results.

**How it decides.** During GRPO advantage computation, a **positive** reward (≥ 0.5) that execution contradicts is dropped before group aggregation; negative rewards and unmeasured runs are untouched. Divergences are enqueued with kind `reward_evidence_divergence`, capped at 50 per call.
- **Abstention.** Unmeasured runs do not drop rewards; mode `shadow` counts and enqueues without dropping rows.
- **Off.** `0` / `off` restores the exact pre-pairing behaviour.

**Knobs.**
- `MO_REWARD_EVIDENCE_PAIRING` (ON): master switch.
- `MO_REWARD_DIVERGENCE_ENQUEUE_LIMIT` (50): max reward-evidence divergences enqueued per writeback call.

**Evidence.** A `reward_evidence_divergence` row per dropped reward (and per counted-but-not-dropped under `shadow`).

## ⑩ Verifier mutation discrimination (G05-T03): `mini_ork/gates/verifier_mutation.py`, `mini_ork/verify/catalog.py`, `mini_ork/certify/certificate.py`

**Status (2026-11-30):** starved — needs a PROVEN verdict, `MO_OBSERVABLE_SPEC` and a card; no shipped run supplies all three.

**What it checks.** Whether a verifier's verdict moves when six deterministic mutations are applied to its observed output (`value_flip`, `field_drop`, `type_swap`, `list_reorder`, `truncate_string`, `status_swap`).

**How it decides.** The baseline must be PROVEN. `kill_score = killed / (killed + survived)`. An UNVERIFIED variant counts as abstained, never as killed.
- **`rank_verifiers`** drops only cards measured below the threshold; unmeasured cards are retained.
- **`mini-ork verify`** asks the narrower question at verification time: is *this* verifier's green evidence? A measured, below-floor score downgrades the PROVEN to unmeasured (`pass: null`), which counts as neither pass nor fail. No card, no sidecar, or a corrupt sidecar leaves the pass alone.
- **Abstention.** An UNVERIFIED variant abstains; the gate never converts abstention into a kill.

**Where the measurement comes from.** `mini_ork/verify/behavioral.py::main` calls `autoproduce` after a PROVEN verdict, so a verifier that just accepted a live observable immediately scores itself against six mutated copies of that same descriptor — `kill_score = killed / (killed + survived)`, seven extra probes on the same target — the scoring baseline itself is a probe, then one per applicable mutation (a mutation whose field the descriptor lacks is skipped, not probed). A REFUTED or UNVERIFIED verdict measures nothing (there is no proven baseline to mutate against), and the measurement can never change the verdict or the exit code: a failed write is a stderr note. The card is resolved as `MO_VERIFIER_MUTATION_CARD`, else the spec's sibling (`api_contract.observable.yaml` → `api_contract.card.yaml`), else `<nearest ancestor>/verifiers/<stem>.card.yaml` — the last is how a recipe-local observable finds the catalog card at the repo root. No card, no measurement: a sidecar nothing reads is litter.

**Knobs.**
- `MO_VERIFIER_MUTATION` (ON): mutation-discrimination scoring, both halves — `rank_verifiers` and the `mini-ork verify` admission check.
- `MO_VERIFIER_MUTATION_MIN` (0.8): minimum kill score for a verifier card.
- `MO_VERIFIER_MUTATION_PRODUCE` (ON): measure on a PROVEN verdict. `0`/`off`/`false`/`no` leaves production to the manual command.
- `MO_VERIFIER_MUTATION_CARD` (unset): the card to score against when it is not the spec's sibling (`api_contract.observable.yaml` → `api_contract.card.yaml`).

**Evidence.** Writes a `<card>.mutation.json` sidecar: in-run from a PROVEN behavioral verdict, or out of band via `mini-ork instruments verifier-mutation --observable <observable.json> --card <card.json>` (without `--card` it prints the score and writes nothing; exit `2` means the verifier was not measured and no sidecar was written). "Not measured" includes the case where **no mutation applies at all** — a `function`-surface observable carries no `body`/`expect_status` field to corrupt, so it has no kill score; that exits `2` rather than writing a null one, because a null sidecar would replace a real earlier score and `admit(None)` is `True`. The certificate may carry `mutation_kill_score`.

## ⑪ Conformal abstention — removed (2026-10)

The split-conformal gate (`gates/conformal_gate.py`) and the calibrated `abstain_gate` evaluator were removed: no verifier writes a confidence or a false-positive label, so neither ever had calibration data, and the only switch (a recipe's per-node `gates:` list) is never read by the executor. The Learn-Then-Test bar in `gates/abstain_gate.py` stays; the self-driving escalation policy uses it, under its own knobs (`MO_ABSTAIN_ALPHA`, `MO_ABSTAIN_MIN_CALIB`). The gate's three switches went with it: `MO_CONFORMAL_ORACLE`, `MO_CONFORMAL_ALPHA` and `MO_CONFORMAL_MIN_CALIB` are no longer read by anything, which is why they are documented as removed rather than configurable. See `docs/plans/2026-10-25-ecosystem-section6.md`.

## ⑫ Discrimination-anchored test evidence (G06-T01): `mini_ork/certify/discrimination.py`, `mini_ork/certify/oracle.py`

**What it checks.** Given candidate patches, a generated test must pass the correct candidate and fail the defective ones. The required discrimination rate is `MO_DISCRIMINATION_MIN` (default 1.0).

**How it decides.** Called with `candidates=` on the oracle. A REFUTED discrimination result **downgrades PROVEN to UNVERIFIED**, never to REFUTED, because a non-discriminating test is weak evidence, not counter-evidence. The API accepts `candidates=`/`poc=`, but no CLI in this repo passes either, so this pool-based term has no caller in a shipped run (see the code-fix path below for what does run).

**Knobs.**
- `MO_ASSAY_DISCRIMINATION` (ON): master switch.
- `MO_DISCRIMINATION_MIN` (1.0): required discrimination rate.

**Evidence.** A `discrimination` block in the oracle's verdict detail.

**Independent check (code-fix): kickoff-written or authored.** When the kickoff has no `## Independent check` section, the `independent_check_author` node (a researcher on a different model family from the implementer, `e2bf24e4`) writes one into `<run_dir>/authored-evidence.md` from the kickoff alone. `mini_ork/cli/execute.py::_materialize_authored_independent_check` seals it at the first implementer dispatch. That dispatch also closes an engine-side authoring window, so a later round cannot add or re-seal a check. The step refuses an author whose family is the implementer's, and a kickoff-written section always wins. `<run_dir>/independent-check-source` records `kickoff` or `authored`, and certify records it as `poc_author`. A `code-fix` kickoff may carry a `## Independent check` section: one `### Check test: <repo-relative path>` heading per fenced pytest file, each a reproduction test the kickoff author wrote for the implementer to satisfy. At the pre-implementer baseline hook in `mini_ork/cli/execute.py`, `mini_ork/verify/security_kickoff.py` materializes the checks into `<run_dir>/independent-checks/` — the run dir, never the target tree, because the check is evidence about the patch rather than part of it — and seals the pin manifest under its own engine-side seal key. A path that is absolute or carries `..` is refused with one printed line and the run continues without an independent check. When the seal is intact, `recipes/code-fix/verifiers/test.py::_record_certify` uses the first check as the PoC instead of the replay's test, runs the single-pair form of ⑫'s evidence (the check must fail on base and pass on the candidate — the pool-based `discrimination.score` has no CLI caller) and ⑭ (identity-renamed variants of it), and records `poc_source: "independent"`. Like ① and ② in code-fix, these terms are record-only in every `MO_CODEFIX_CERTIFY` mode: they write `certify_terms.json` and never change the verifier's `pass` or exit code; `would_block` marks what enforcement would refuse, and garden counts it. A harness fact on the candidate run (a `test_defect`, an incoherent pass) is unmeasured, never a refutation. A check edited after plan time is recorded as `status: "error"` with `would_block: true` and never falls back to the implementer's own test.

## ⑬ Behavioral recomputation (G02-T02): `mini_ork/certify/recompute.py`, `mini_ork/verify/behavioral.py`

**What it checks.** A recorded operation sequence replays from its initial state twice, independently; an optional declared expected state or equivalence operator may be supplied. Two identical replays that disagree, or a mismatch with the declared expectation, is REFUTED with a first-divergence witness.

**How it decides.**
- **Abstention.** An apply exception, non-JSON state, empty record set, or invalid equivalence spec is UNVERIFIED.
- **No separate on/off.** Enabled by declaring the `recompute:` block on a behavioral `Observable`; there is no separate knob.

**Evidence.** A `recompute` block in the behavioral verdict detail.

## ⑭ Hidden regenerable ground truth (G02-T08): `mini_ork/certify/hidden_checks.py`, `mini_ork/certify/oracle.py`, `mini_ork/certify/certificate.py`

**What it checks.** From a precommitted parameter set, derives behaviour-neutral variants of the caller-supplied PoC by renaming top-level `def test_*` / `class Test*` identifiers and prepending a trial marker; assertions, imports, literals, order, and environment are unchanged.

**How it decides.** A variant that fails while the visible PoC passes is REFUTED ("the patch depends on the test's identity").
- **Abstention.** A harness status (`error` / `test_defect` / `apply_fail` / `no_run`) is an unmeasured trial, never a refutation.
- **Key material.** Precedence is `MO_HIDDEN_CHECK_SECRET` → `run_id` → patch digest. The chosen source is recorded as `key_source` so a run without a secret never claims secret-backed hiding.

**Knobs.**
- `MO_ASSAY_HIDDEN` (ON): master switch.
- `MO_HIDDEN_TRIALS` (2): hidden trials per judgement; a malformed value raises rather than guessing.
- `MO_HIDDEN_CHECK_SECRET` (unset): key material for hidden-check variants.

**Evidence.** The certificate carries `hidden_check_commitment` and `hidden_trials` when supplied.

## ⑮ Certify terms in code-fix (shadow): `mini_ork/certify/codefix_terms.py`, `recipes/code-fix/verifiers/test.py`

**What it checks.** The code-fix test verifier now calls the two certify veto
terms — ① metamorphic relations and ② differential — directly, using the
replay's proven fail-to-pass test as the PoC. `mini-ork certify` reached them
only through `oracle.judge`, after a PROVEN delta and invariant verdict; the
verifier has the candidate tree, the base worktree, the proven test ids, and the
kickoff all at once, so it can run the same vetoes without the oracle's other
gates. Discrimination and hidden checks are deliberately omitted: code-fix has
no pool of known-bad patches, and the PoC is the implementer's own test.

**Trigger.** A green replay whose overlap contains a Python test file (that file
becomes the PoC), a kickoff in `run_profile.json`, and a non-empty candidate
change set. The change set is `git diff <base>` *plus every untracked file*, so a
fix delivered as new files (the replay's own test overlay supports exactly that
shape) runs the terms rather than abstaining on an empty diff. A run without the
first two is byte-identical to today's payload — no `certify` key, no report
file.

**How it decides.** The terms run in **veto mode** and are recorded; shadow
never obeys them, gate does:
- **Shadow** (default) — `verdict`, `vetoed_by` and `would_block` are recorded;
  `pass` and the exit code are unchanged.
- **Gate** — `MO_CODEFIX_CERTIFY=gate` records the same block with
  `mode: "gate"`, and the publisher's level vector
  (`mini_ork/verify/levels.py:derive_levels`) consumes it. A REFUTED
  `relations` veto maps to `target`; a REFUTED `differential` veto maps to
  `preserve`. Both downgrade a PROVEN level to **UNVERIFIED** — never
  REFUTED — so `publish_decision` abstains: the publish is withheld and the
  fix stays in the tree, with no rollback. The mode recorded in the evidence
  decides; `derive_levels` never reads `MO_CODEFIX_CERTIFY` itself. Flip the
  default only after shadow evidence shows no veto on a run whose fix was
  confirmed correct.
- **Off** — `MO_CODEFIX_CERTIFY=0` (or `off`/`false`/`no`) skips the terms and
  keeps every payload byte-identical to the pre-feature verifier.
- **Is shadow earning its cost?** `mini-ork garden` reads the newest 100
  `<run dir>/certify_terms.json` reports and prints one line: how many runs the
  terms actually measured, how many they `would_block`, and how many of those
  were published anyway. Info only — never a warning, never red under
  `--strict` — because "the veto terms have never fired" is advice about the
  budget knobs, not a defect in this checkout. A directory with no readable
  report says nothing at all.
- **Abstention.** No kickoff, no Python fail-to-pass test, no base worktree, an
  empty candidate diff, or a runner that is not up → `status: "skipped"` (the
  record goes to `certify_terms.json`, but not to the payload). A term that
  raises gets an `{"error": …}` slot; the verifier still passes.

**Knobs.**
- `MO_CODEFIX_CERTIFY` (`shadow|0|gate`, default shadow): the mode. A typo never
  gates.
- `MO_CODEFIX_CERTIFY_LANE_TIMEOUT_S` (90): per-lane-call timeout; also caps the
  two lane calls to `MO_CERTIFY_LANE_RETRIES=0`.
- `MO_CODEFIX_CERTIFY_PROBE_TIMEOUT_S` (120): per-probe pytest timeout. A
  non-numeric or non-positive value falls back to 120.
- `MO_CODEFIX_CERTIFY_PYTHON` (the verifier's interpreter): interpreter for the
  probe pytest runs.

It respects the terms' own knobs: `MO_ASSAY_RELATIONS`, `MO_ASSAY_RELATIONS_K`,
`MO_ASSAY_RELATIONS_VETO_MIN`, `MO_ASSAY_DIFFERENTIAL`, `MO_ASSAY_DIFFERENTIAL_N`
and `MO_ASSAY_DIFFERENTIAL_VETO_MIN`. With a term's master knob at `0` that slot
is `null` and no call is made.

**Evidence.** `verifier_test.json` key `certify` (directly after
`suite_adequacy`) and `<run dir>/certify_terms.json`. Both carry the nine-key
record: `mode`, `status`, `reason`, `poc_file`, `relations`, `differential`,
`verdict`, `vetoed_by`, `would_block`. Per-record `src`/`detail` and the
top-level `src` are stripped, so the evidence is the counts and the reason, not
the generated probe source.

**Cost.** At most 4 lane calls (2 relations × ≤2 tries, 1 differential suite ×
≤2 tries), each bounded by `MO_CODEFIX_CERTIFY_LANE_TIMEOUT_S` (90 s) with
`MO_CERTIFY_LANE_RETRIES=0`. The probe pytest runs are a separate budget: `2k`
for the relations (patch + base per relation) and `2N + 2p` for the differential
(base + head per selected input, plus a base+head confirm re-run for each of the
`p ≤ N` diverging preserve inputs), each run a single file bounded by
`MO_CODEFIX_CERTIFY_PROBE_TIMEOUT_S` (120 s). With the default `k=3`, `N=6` the
pathological ceiling is 30 single-file runs (if every preserve input diverges)
at ≤120 s each — the lane knobs bound the lane calls, not the probes.

## ⑯ Suite strengthening (SWE-ABS, shadow)

**What it checks.** When the ③ adequacy audit returns `INADEQUATE`, the suite
cannot kill its own mutants. SWE-ABS (arXiv 2603.00520) strengthens a suite by
synthesising plausible-but-incorrect patches and keeping the generated tests
that pass gold and fail those patches. mini-ork has no gold patch, so the
incorrect patches are the audit's own surviving AST mutants (deterministic:
regenerated with `suite_adequacy.generate_mutants(..., seed=0)`), and the anchor
is the base tree.

**Trigger.** An `INADEQUATE` audit with survivors and a kickoff in
`run_profile.json`. It runs inside the code-fix test verifier, not as a
workflow node: a `strengthen` verifier node would become `contract` evidence in
`levels`, would run after the verdict was already written, and a crash in an
optional node would fail the run.

**Admission rule.** A generated pytest module is admitted only when it passes on
the candidate and kills at least one targeted surviving mutant, AND its base
outcome is informative:
- **`target`** — it fails on the base: new fail-to-pass evidence, the same bar
  the replay uses.
- **`preserve`** — it passes on the base: it pins behaviour the patch preserved.
- **`candidate_red`** — the candidate fails the generated test. This is the
  SWE-ABS rejection signal, but it is only *recorded*: without gold, such a test
  cannot be told apart from a wrong test.
- `no_kill`, `unanchored`, `abstained` and `inadmissible` are recorded and
  never admitted.

Everything is **shadow**: `pass`, the exit code and every existing payload key
are unchanged. `gate` is reserved — `MO_SUITE_STRENGTHEN=gate` records the mode
but behaves exactly like shadow in this version.

**Knobs.**
- `MO_SUITE_STRENGTHEN` (`shadow|0|gate`, default shadow). A typo never gates.
- `MO_SUITE_STRENGTHEN_MAX_SURVIVORS` (5, range 1–20): survivors to target.
- `MO_SUITE_STRENGTHEN_MAX_TESTS` (3, range 1–10): generated tests to keep.
- `MO_SUITE_STRENGTHEN_TIMEOUT_S` (60, at least 1): per-run pytest timeout.
- `MO_SUITE_STRENGTHEN_BUDGET_S` (240, at least 1): wall budget for the whole
  pass. Past it the lane is not called and no pytest runs; those tests record
  `abstained`, so the pass can never push the verifier past its own timeout.

**Evidence.** `verifier_test.json` key `suite_strengthening` (directly after
`suite_adequacy`) and `<run_dir>/strengthen/` (`t1.py`… plus
`strengthen.json`). The record is twelve keys: `mode`, `status`, `reason`,
`targeted`, `unmatched`, `tests`, `admitted`, `newly_killed`, `score_before`,
`score_after`, `verdict_after`, `would_rescue`. A run without the trigger is
byte-identical to today's payload.

**Cost.** One lane call, plus at most `max_tests` × (2 + `max_survivors`)
single-file pytest runs: 2 (candidate, base) per generated test and one mutant
copy run per targeted survivor per candidate-passing test. With the defaults
that is at most 21 probes; the mutant runs happen in one throwaway copy, and
neither the candidate nor the base tree is ever written.

## Turning a feature off

Set its master knob to `0`, for one run or in `config/secrets.local.sh`:

```bash
MO_ASSAY_RELATIONS=0 MO_ASSAY_DIFFERENTIAL=0 mini-ork certify ...      # oracle terms
MO_SUITE_ADEQUACY=0 MO_LEVEL_VECTOR=0 mini-ork run code-fix kickoff.md # code-fix gates
MO_PROMOTION_GATE_HACKABILITY=0 mini-ork promote --candidate <id>     # promotion consumer
MO_ORACLE_INTEGRITY=0 MO_JUDGE_VALIDITY=0 MO_REWARD_EVIDENCE_PAIRING=0 MO_VERIFIER_MUTATION=0 MO_ASSAY_DISCRIMINATION=0 MO_ASSAY_HIDDEN=0 mini-ork certify ...  # 2026-10 review opt-outs
MO_FLAKE_REGISTRY=0 MO_CHANGED_LINES=0 MO_SUITE_ADEQUACY_POLYGLOT=0 MO_EDIT_GUARD=0 mini-ork run code-fix kickoff.md  # 2026-12 shadow instruments
MO_ATTEST=0 mini-ork run code-fix kickoff.md                      # signed verdicts off
MO_REVIEWER_NARRATIVE=full mini-ork run code-fix kickoff.md       # reviewer keeps the full narrative (facts is opt-in)
```

With a knob at `0`, verdicts are byte-identical to the pre-feature behaviour.

## Operating notes

- **What changes when everything is on.**
  - `code-fix` publishes only when the target is proven: a green replay overlap plus an adequate suite, or one the
    audit doesn't apply to. Runs that used to publish on a green suite alone now end `failed`, with the fix kept in
    the tree.
  - For a repo whose test command has no per-test adapter (not pytest/jest/vitest, no results file), the replay falls
    back to an **opaque exit-code delta**: the command runs unchanged on both sides, and the suite is proven when the
    candidate exits 0, the base exits non-zero, and both logs show tests actually ran. A command that cannot run
    (rc 126/127/77) or prints no test-run marker stays `n/a`/`unverified` — never a false PROVEN.
- **Cost.**
  - Certify makes about 2 extra LLM calls per judgement and up to about 2k + 2N extra sandbox runs.
  - Code-fix adds up to 2 + `MAX_MUTANTS` suite runs per green verifier.
- **Reviewer interaction.** The glm reviewer already rejects runs whose verifier reported `pass:false`. The level gate
  matters most where the verifier is *green but unproven*, which the reviewer approves.
- **Honest limits (2026-11 review).** Some instruments are opt-in because they only run where a recipe or a caller
  invokes them (⑥ ⑬ per recipe; ⑫ ⑭ only in code-fix when the kickoff supplies an independent check), and one is deliberately opt-in where it *would* run
  everywhere: `MO_JUDGE_VALIDITY` (reviewer-vs-execution agreement) measures on every promotion in `shadow` — 
  recorded, never quarantining — and only `1`/`enforce` lets a measured lane change the outcome. That switch is a
  promotion-policy change, not a quality-of-life toggle. Unmeasured never blocks, and an abstention is never
  converted into a pass. (The split-conformal abstention gate was removed in 2026-10 because no verifier writes the
  confidence it would calibrate on — section ⑪ records the removal and its knobs.)
- **Hidden-check hiding is strongest with a secret.** With `MO_HIDDEN_CHECK_SECRET` set, the variant names are
  unpredictable to the implementer. With only `run_id` or the patch digest they are reproducible by anyone who knows
  those inputs — so the certificate records `key_source` rather than implying secret-backed hiding.
- **Honest limits (2026-10 review).** Hidden-check hiding is strongest with `MO_HIDDEN_CHECK_SECRET` set; with only
  `run_id` or a patch digest the variants are reproducible by an implementer who knows those inputs, and the certificate
  records which source was used (`key_source`) so a run never claims secret-backed hiding when no secret was supplied.

## Re-running the live checks

Each feature's real-run smoke recipe is in `kickoffs/auto/vt<N>-*.smoke.md`, next to the kickoff that built it:

| # | Feature | Kickoff |
|---|---|---|
| 1 | relations | `vt1-mr-relations` |
| 2 | hackability | `vt2-hackability-audit` |
| 3 | equivalence | `vt3-equivalence-operator` |
| 4 | differential | `vt4-differential-delta` |
| 5 | adequacy | `vt5-mutation-adequacy` |
| 6 | level vector | `vt6-level-vector` |

Point `MINI_ORK_HOME` at the live home (which holds the secrets), and launch from outside the checkout.

## ⑰ Flaky-only overlap abstains (R2): `mini_ork/certify/oracle.py`

**What it checks.** Whether the fail-to-pass overlap that proved a fix was real or merely flaky. When the first replay found an overlap and the re-run (both sides) emptied it, nothing stable survived.

**How it decides.** `replay_check` returns `unverified: True` with `failure_kind: flaky`, and the test verifier emits an abstention: the publisher withholds the commit and keeps the tree. A re-run that cannot produce outcomes abstains the same way. Neither is ever a pass, and neither rolls the edit back.

**Knobs.** `MO_REPLAY_FLAKY_ABSTAIN` (on): `0`/`off`/`false`/`no` restores the old plain fail.

**Evidence.** `verifier_test.json` (`failure_kind: flaky` and the replay detail) and the replay's `flaky` list.

**Source.** R2.

## ⑱ Flake registry (R2): `mini_ork/verify/flake_registry.py`

**What it checks.** Whether a test has a history of flaking on this repo, so it cannot be the *sole* evidence for `target`.

**How it decides.** The code-fix verifier records every replay's `flaky` and observed ids, keyed by repo; `known_flaky` returns the ids with at least `MO_FLAKE_REGISTRY_MIN` observations, and a known-flaky test is never the only proof. In `shadow` it records; `enforce` lets that exclusion bite. A missing or unwritable registry is recorded, never raised into the verifier.

**Knobs.** `MO_FLAKE_REGISTRY` (shadow; `1`/`enforce`; `0`/`off`) and `MO_FLAKE_REGISTRY_MIN` (1, clamped 1–100).

**Evidence.** `$MINI_ORK_HOME/flake-registry/<repo-key>.json`; the verifier payload carries the consult result.

**Source.** R2.

## ⑲ Generated-test stability (R2): `mini_ork/certify/codefix_terms.py`, `mini_ork/gates/suite_strengthen.py`

**What it checks.** Whether a model-written test is stable enough to be admitted: it must reproduce on the base and pass on the candidate for k/k runs, not once.

**How it decides.** The certify terms and suite strengthening run each generated test `MO_GENERATED_TEST_RUNS` times per side before it counts. Fewer stable runs is not a pass: the test records as inadmissible or abstained and cannot add evidence. Both hosts are shadow by default (⑮ and ⑯): the record is written, the verifier's verdict is unchanged.

**Knobs.** `MO_GENERATED_TEST_RUNS` (3).

**Evidence.** The `runs` field in `certify_terms.json`, and the `tests`/`admitted` record in `strengthen.json`.

**Source.** R2.

## ⑳ Changed-line coverage (R3): `mini_ork/verify/changed_lines.py`

**What it checks.** Whether the proving test actually executed the lines the patch changed, so a base failure for an unrelated reason cannot stand in as evidence.

**How it decides.** `MEASURED` when coverage of at least one executable changed line is established; zero measured lines is `UNVERIFIED` (never diff-cover's vacuous 100%); a change holding no executable statement is `NOT_APPLICABLE`. The record feeds `target` in `mini_ork/verify/levels.py`: `shadow` records it, `gate` can withhold.

**Knobs.** `MO_CHANGED_LINES` (shadow; `gate`; `0`/`off` disables), `MO_CHANGED_LINES_PYTHON` (the interpreter owning coverage+pytest), `MO_CHANGED_LINES_TIMEOUT_S` (300).

**Evidence.** `verifier_test.json` key `changed_lines`, plus the module's own JSON record.

**Source.** R3.

## ㉑ Polyglot suite adequacy (R4): `mini_ork/gates/mutation_engines.py`

**What it checks.** Whether a JS/TS, Rust or Go change's green rests on a suite that can kill its own mutants, by delegating to the native engine (Stryker, cargo-mutants, gremlins) behind `mini_ork/gates/suite_adequacy.py`.

**How it decides.** The engine's report is normalised and mini-ork's accounting kept: timeouts and spawn errors map to `invalid`, never killed; an engine that judged nothing is `UNVERIFIED`; an engine that is not installed is `NOT_APPLICABLE` with the reason recorded. It never manufactures a pass it could not measure.

**Knobs.** `MO_SUITE_ADEQUACY_POLYGLOT` (shadow by default; `1`/`enforce`; `0`/`off`).

**Evidence.** The normalised engine report inside `suite_adequacy.json`.

**Source.** R4.

## ㉒ Edit-time guard (R9): `mini_ork/verify/edit_guard.py`

**What it checks.** Whether an implementer edit is about to write a sealed path, add a syntax error, or weaken a test — before the turn is spent, rather than after the implementer finishes.

**How it decides.** A deterministic PreToolUse hook (configured in `config/agent-claude-settings.json`) exits 2 to block under `enforce`; `shadow` records the objection and lets the edit land. It fails open on its own errors, because the post-hoc verifiers stay authoritative.

**Knobs.** `MO_EDIT_GUARD` (shadow; `1`/`enforce`; `0`/`off`).

**Evidence.** `<run_dir>/edit-guard.jsonl`, one row per objection.

**Source.** R9.

## ㉓ Signed verdicts (R5): `mini_ork/certify/attestation.py`, `mini_ork/cli/publisher.py`

**What it checks.** Whether a finished run's verdict can be checked by someone who does not trust the runtime.

**How it decides.** After the publisher's decision, the run's level report is wrapped in an in-toto Statement inside a DSSE envelope and signed. `UNVERIFIED` and `n/a` survive verbatim; a SLSA VSA is emitted only for a `publish` decision, because the VSA has no "inconclusive". Attestation never changes the decision: a signing failure writes `attest-error.json` and one warning.

**Knobs.** `MO_ATTEST` (on; `0`/`off` disables), `MO_ATTEST_SIGNER` (`local` by default, `vault` for the secure tier), `MO_ATTEST_KEY_NAME` (vault secret-name override).

**Evidence.** `<run_dir>/verdict.intoto.jsonl` (the DSSE envelope); `attest-error.json` on failure. The two tiers are chosen by `config/attestation.example.yaml`.

**Source.** R5.

## ㉔ Ledger input digests (R6): `mini_ork/verify/evidence_ledger.py`

**What it checks.** Whether the evidence backing a publish was produced under the same inputs — image, toolchain, lockfile, test files — as the tree being published.

**How it decides.** Under `enforce` (`MO_EVIDENCE_LEDGER=1`) every `evidence-ledger.jsonl` row carries `inputs` and `inputs_digest`, and `valid_rows` voids a row whose digest differs; a run with no valid passing row is refused. Under `shadow` the row keeps the legacy seven-key shape (shadow does not bind inputs) and the gate records `would_block`; under `0` (the default) behaviour is byte-identical to before. The literal string `enforce` is not parsed: `1` is the enforcing value.

**Knobs.** `MO_EVIDENCE_LEDGER` (`0` off — the default; `shadow` records; `1` enforces).

**Evidence.** `<run_dir>/evidence-ledger.jsonl` (`inputs`, `inputs_digest` under `enforce` only) and `evidence-ledger-gate.json`.

**Source.** R6.

## ㉕ Recheck (R6): `mini_ork/verify/recheck.py`

**What it checks.** Whether a finished run's verification result reproduces on a second, independent tree.

**How it decides.** It rebuilds the exact tree the run verified (its base plus the recorded patch) in a throwaway worktree — or, in the secure tier, an image pinned by digest with no network — re-runs the run's own verification commands, and reports `REPRODUCED`, `DIVERGED` or `UNVERIFIED`. A divergence is an abstention plus a hermeticity finding; a recheck that cannot run is `UNVERIFIED`, exit 3.

**Knobs.** None: the tier is chosen by the invocation (local worktree by default, image for the secure tier).

**Evidence.** `<run_dir>/recheck.json` (`mini-ork.recheck/v1`); the report is also printed.

**Source.** R6.

## ㉖ Waiver register (R7): `mini_ork/verify/waivers.py`

**What it checks.** Whether an abstained publish is covered by a recorded, scoped, expiring exception rather than a global environment variable.

**How it decides.** The publisher consults the register on every level-vector abstain, with no flag: a waiver is a separate record with a named approver, rationale, expiry and remediation date. It never rewrites the computed verdict — it only lets an `abstain` publish, recorded as `publish_with_waiver`. Refuted, security and toolchain levels cannot be waived. Only the signature tier is opt-in: with `MO_WAIVER_REQUIRE_SIGNATURE=1` an unsigned or badly signed waiver is ignored and the run stays withheld (fail closed).

**Knobs.** `MO_WAIVER_REQUIRE_SIGNATURE` (off — simple tier; `1` requires an Ed25519 signature verified against `waiver-approvers.yaml`).

**Evidence.** `$MINI_ORK_HOME/waivers/*.json`; the `publish_with_waiver` status on the published run.

**Source.** R7.

## ㉗ AC graph (R8): `mini_ork/verify/ac_graph.py`

**What it checks.** Whether acceptance criteria are more than a flat list: each AC's effective status requires its own probe **and** every prerequisite's, and every AC maps to a plan step and a probe.

**How it decides.** It parses AC ids and `(after …)` / `(depends on …)` prerequisites from the kickoff, derives each AC's `own` status from `evidence-ledger.jsonl` rows (`REFUTED` outranks `PROVEN` outranks `UNVERIFIED`), and reports plan↔AC coverage gaps as `debt`. Uncovered or unresolved criteria are recorded, never silently passed. Read-only over the run's evidence.

**Knobs.** None.

**Evidence.** The AC-graph JSON report (statuses, priorities, coverage, debt) built from `<run_dir>/evidence-ledger.jsonl`.

**Source.** R8.

## ㉘ Reviewer facts-only inputs (R10): `mini_ork/review/narrative.py`, `mini_ork/cli/execute.py`

**What it checks.** How much the implementer's own free-text self-assessment biases a reviewer: whether judging facts alone changes the verdict.

**How it decides.** `full` (the default) hands the reviewer the summary verbatim; `facts` redacts `rationale`/`notes`/`confidence` and keeps only the engine-written facts. The mode each review ran under is recorded so the two arms can be compared; an unreadable summary falls back to the verbatim section rather than blanking inputs.

**Knobs.** `MO_REVIEWER_NARRATIVE` (`full` by default; `facts`/`1`/`on`/`true` selects facts-only).

**Evidence.** `<run_dir>/reviewer-inputs-mode.json` (`mode`, `redacted`).

**Source.** R10.

## ㉙ False-rejection audit (R10): `mini_ork/verify/false_reject_audit.py`

**What it checks.** Whether mini-ork is also rejecting *correct* fixes: runs whose spec was rejected and later published on the same kickoff.

**How it decides.** A deterministic, read-only audit over `state.db` pairs a rejected run with a later published run carrying the same `kickoff_sha256`. A row with no spec identity is counted as rejected but never paired, so it cannot manufacture a false rejection. It changes no gate; it only records candidates.

**Knobs.** None.

**Evidence.** `<db dir>/false-reject-audit/latest.json` (`mini-ork.false-reject-audit/v1`), written only on request.

**Source.** R10.

## ㉚ Formal-proof checker (R11): `mini_ork/verify/formal_check.py`

**What it checks.** Whether a model-proposed proof is accepted by a mechanical checker, not by the model.

**How it decides.** Before any toolchain runs, escape-token bans (`sorry`, `assume(`, `{:axiom}` …), a spec-freeze check and an annotation allow-list guard the trust base; a violation of those rules is `REFUTED`. A proof the checker cannot establish — a rejected proof, a missing toolchain (`failure_kind: toolchain`) or a solver answering `unknown` — is `UNVERIFIED`, never a refutation. **Here the live path is z3-only**: no Lean, Dafny or Verus toolchain is installed, so those candidates abstain.

**Knobs.** None (the adapter is chosen by the artifact's language).

**Evidence.** The JSON report (`mini-ork.formal-check/v1`), written with `--out`.

**Source.** R11.

## ㉛ Candidate selection (R1): `mini_ork/verify/select.py`, `mini_ork/verify/candidate_matrix.py`, `mini_ork/cli/candidates.py`

**What it checks.** Which of several candidate patches to publish, using execution evidence first rather than a model's preference.

**How it decides.** `select.rank` drops any candidate with a REFUTED level, then orders survivors by PROVEN-level count, the independent discrimination check, relative regressions, discrimination votes over a pass/fail matrix, and only then a model score, patch size and id as tie-breaks. The winner is `publish` only when every required level is PROVEN — selection never lowers the publisher bar. `candidate_matrix` runs each candidate's tests on the base and every candidate tree; untrusted ids are `invalid` and statuses come only from JUnit XML.

**Knobs.** `MO_CANDIDATES_RUN_CMD` (unset; a shell-free argv template — the test seam for the child run command).

**Evidence.** `<out>/selection.json` and the matrix JSON from `candidate_matrix`.

**Source.** R1.

## ㉜ Spec-test harness faults abstain (R10): `recipes/framework-edit/verifiers/spec-tests.py`

**What it checks.** Whether a failing blind spec test refuted the implementation, or the harness itself broke.

**How it decides.** A pytest usage error, a fixture misuse, or a self-inflicted fault in the spec's own source (classified by `harness_defects`, the AST walk and the self-inflicted-fault classifier) is an abstention, not a refutation: the suite measured nothing. A genuine assertion failure stays a refutation. A spec file that mutates `sys.modules`/`sys.path` at import runs in its own process so it cannot poison the joint suite.

**Knobs.** None.

**Evidence.** The verifier's JSON envelope and the per-file fault attribution it records.

**Source.** R10.

## ㉝ Numbered verification commands (R8): `mini_ork/cli/main.py`, `mini_ork/gates/profile_gate.py`

**What it checks.** Whether a kickoff declares runnable verification commands, so the run has a proof of success before it starts.

**How it decides.** `mini_ork/gates/profile_gate.py` keeps the profile blocked when the kickoff declares a verification section that yields no runnable command, naming the `## Verification commands` heading and the bullet/fence form it needs. In `mini_ork/cli/main.py`, `_numbered_only` accepts numbered list items — and every line inside a fenced block — as commands in that section, while only bullets are read in the success/scope sections, where a numbered item is prose.

**Knobs.** None.

**Evidence.** `run_profile.json` and the gate's refusal message.

**Source.** R8.

## ㉞ Code-fix candidate.diff (R6): `recipes/code-fix/verifiers/test.py`

**What it checks.** Whether the exact patch a run verified is recorded, so a later recheck can rebuild the same tree rather than guessing it from a commit.

**How it decides.** After a verifier pass the recorder writes the diff from `pre-implementer-ref` to the candidate tree as `<run_dir>/candidate.diff`; `MO_CODEFIX_CANDIDATE_DIFF=0` opts out and leaves the payload byte-identical. A failure to write records a `candidate_diff_error` note; it never changes the verdict.

**Knobs.** `MO_CODEFIX_CANDIDATE_DIFF` (on; `0` disables).

**Evidence.** `<run_dir>/candidate.diff`; a `candidate_diff` note in the evidence log.

**Source.** R6.

## ㉟ Abstention propagates to a fixpoint (R2): `mini_ork/cli/execute.py`

**What it checks.** Whether a node that abstained is confused with a node whose parents failed, when one abstention leaves other nodes without a settled input.

**How it decides.** The executor propagates abstention to a fixpoint before any downstream decision: an abstained parent is not counted as an unresolved-parent failure, so a run is not failed for evidence it never had. The distinction is the same UNVERIFIED-versus-REFUTED rule the level vector applies.

**Knobs.** None.

**Evidence.** The run's node outcomes and events; the abstention reason on the affected nodes.

**Source.** R2.

## Fixes the live runs found

The real-run smokes caught defects that unit tests had hidden. All are fixed:

| Commit | Defect |
|---|---|
| d69cbafd | The hackability proposer dispatched from the mini-ork checkout, so the cwd guard refused every call. It now uses a scratch `MO_TARGET_CWD`. |
| f5aa21ed | `mini-ork verify` evidence logs were named per second, so two verifications in one second shared a file. Names are now unique. Diff paths now name the exact key. |
| fc9a210a | Recipe verifiers imported whichever `mini_ork` the interpreter found, so new verifier code silently abstained. The executor now puts its own engine first on the verifier's `PYTHONPATH`. |
| ad37d26f | `framework-edit`'s verifier nodes required the `verdict.json` they were about to write, which failed 6/6 builds before review. The pre-run guard now exempts verifier outputs, and the full guard re-runs after the verifier. |
| b53b6c0d | Certifying oracle gates read absent evidence as a pass (hackability 0.8). They now defer. |
