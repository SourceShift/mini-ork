# Verification-first SDLC: what open-source projects do, and what mini-ork should take

*Research date 2026-12-05. 30+ open-source projects and papers, read from source
(shallow clones, nothing executed) and arXiv full text. Per-project notes with file
paths and URLs are in [`verification-oss-20261205/`](verification-oss-20261205/):*

| Notes | Scope |
|---|---|
| [A — coding agents](verification-oss-20261205/notes-a-coding-agents.md) | Agentless, AutoCodeRover/SpecRover, SWE-agent, mini-swe-agent, Trae Agent, CodeMonkeys, Moatless/SWE-Search, Aider, R2E-Gym |
| [B — SDLC frameworks](verification-oss-20261205/notes-b-sdlc-frameworks.md) | BMAD-METHOD (+ TEA module), GitHub Spec Kit, obra/superpowers, tdd-guard, Agent-as-a-Judge/DevAI, MetaGPT, ChatDev, PR-Agent, AgentCoder |
| [C — oracles, mutation, formal](verification-oss-20261205/notes-c-oracles-mutation-formal.md) | Qodo Cover, Meta ACH, mutahunter, Stryker, PIT, cargo-mutants, mutmut, cosmic-ray, gremlins, SWT-bench, Otter, AutoVerus, Clover, dafny-annotator, Lean Copilot, Hypothesis ghostwriter, diff-cover |
| [D — harness, provenance, flaky](verification-oss-20261205/notes-d-harness-provenance-flaky.md) | SWE-bench harness (+ UTBoost, PatchDiff), Inspect AI, in-toto, SLSA VSA, Sigstore, witness, FlakeFlagger, iDFlakies, DeFlaker, Bazel, Nix, verdict, judgy |

The comparison baseline is [`docs/architecture/verification-stack.md`](../architecture/verification-stack.md)
and [`docs/INTERNALS.md` §4](../INTERNALS.md). Every "mini-ork has / lacks" claim
below was checked against the code on 2026-12-05, not only the docs.

## Bottom line

1. **mini-ork is ahead on verdict semantics.** No project surveyed has a real
   abstention: no coding-agent selector can return "unknown", most of them map an
   infra error to fail or to pass, and even the in-toto / SLSA verdict formats
   have no inconclusive value. None audits its own gates (hackability) or its
   judge (oracle integrity with injected defects and controls).
2. **mini-ork is behind on *selection*.** Every high-scoring coding agent uses its
   verifier to **choose among several candidate patches**. mini-ork verifies one.
   This is the largest measured gap: Agentless 77 → 96/300 on SWE-bench Lite from
   execution filters over a candidate pool; CodeMonkeys 45.8% → 57.4% on Verified;
   R2E-Gym's hybrid 51.0% vs 43.7% with tests alone.
3. **mini-ork's evidence is not portable.** A verdict is trustworthy *inside*
   mini-ork. A third party cannot check it: there is no standard signed
   attestation, no input-digest binding beyond the git tree, and no independent
   re-run.
4. **Coverage holes in the instruments themselves:** mutation adequacy is
   Python-only, a fully flaky overlap is scored as a fail rather than an
   abstention, and nothing measures whether a test executed the *changed lines*.
5. **The OSS winners enforce simple things; mini-ork measures sophisticated
   things in shadow.** Probe validity and the evidence ledger are off by
   default, the certify terms and promotion guards run in shadow, and ⑩ is
   starved. Closing that backlog is worth as much as any new instrument.

## Landscape at a glance

"Abstains?" means the mechanism can return something other than pass or fail when the evidence is missing.

| Project | Where verification decides | Enforced? | Who decides | Abstains? |
|---|---|---|---|---|
| Agentless | rank/filter N candidates: regression → reproduction → majority vote | harness | execution, then vote | no |
| CodeMonkeys | selection-time tests run on base + every finalist | harness | execution + model-written tests | no |
| R2E-Gym | hybrid: learned pre-filter → execution → learned tie-break | harness | execution first | no |
| Trae Agent | dedupe, regression filter, selector agent + vote | harness | mix | no |
| SpecRover | reviewer judges patch *and* test; may approve | harness | LLM can approve | no |
| SWE-agent / Aider | lint-on-edit revert; lint+test retry loop | harness | linter / tests | no |
| BMAD TEA | AC→test trace gate PASS/CONCERNS/FAIL/WAIVED | CLI exit code | LLM classifies, CLI recomputes | CONCERNS caps |
| Spec Kit | requirement checklists, cross-artifact `/analyze` | advisory (human gate steps enforced) | LLM reports, human approves | no |
| superpowers | evidence-before-claims skill | advisory (prompt only) | the agent itself | no |
| tdd-guard | PreToolUse hook blocks edits without a failing test | hook | LLM validator + test reporter | fail-open on missing info |
| PR-Agent | deterministic checks, then model may only veto | required check | deterministic first | fails closed |
| SWE-bench harness | FAIL_TO_PASS / PASS_TO_PASS per instance | harness | execution | advisory infra classifier |
| Inspect AI | scorers, epochs + reducers, sandboxes | harness | code or model graders | per-sample errors |
| SLSA VSA / in-toto | signed verification summary | policy engine | signer's verifier | **no inconclusive value** |
| **mini-ork** | level vector at the publisher | publisher refuses | execution artifacts only | **yes, everywhere** |

## Where mini-ork is already ahead (keep these)

- **Abstention is a first-class verdict.** `UNVERIFIED` never passes, and toolchain
  failures abstain (`mini_ork/verify/levels.py`, `ABSTAINING_KINDS`). Agentless,
  Aider and R2E-Gym count infra failures as a pass or a fail.
- **Models may veto, never approve.** SpecRover's reviewer and SWE-agent's
  `accept_score` stop can approve, and SpecRover's reviewer precision is 50%.
- **The apparatus is audited.** Gate hackability (with an always-pass control
  that must score 1.0), oracle integrity, judge validity, verifier mutation. The
  closest anything surveyed comes is BMAD TEA's CLI, which recomputes the gate
  and rejects LLM output that contradicts it.
- **Tests independent of the code.** AgentCoder uses a blind test designer.
  mini-ork adds a different model family, a seal, and hidden renamed variants
  (`mini_ork/certify/codefix_terms.py`).
- **Mutation accounting is honest.** Timeouts and spawn failures are `invalid`,
  never counted as kills. Mutants are compile-filtered, the per-mutant timeout
  is derived from the baseline run (5× baseline), and a canary must be detected
  (`mini_ork/gates/suite_adequacy.py:581`). PIT counts `TIMED_OUT` and
  `RUN_ERROR` as detected; mutahunter's timeout path crashes, by code reading.
- **SWE-bench's best grading checks are already here.** Zero tests executed is
  not a pass (`certify/evidence.py:156`). An incoherent pass abstains
  (`certify/oracle.py:710`). A test broken before it asserts is unmeasured, not
  a reproduction (`evidence.broken_probe`). Test-weakening edits are refused
  (`recipes/code-fix/verifiers/test.py:904`). Gating is baseline-relative
  F2P/P2P, as in SWE-bench.
- **The overlap is flake-checked and split by failure class.** When the
  fail-to-pass overlap is non-empty, the replay runs both sides a second time
  and keeps only tests stable on both (`MO_REPLAY_FLAKE_RERUN`, default on;
  `certify/oracle.py:390` for pytest, `:548` for the jest/vitest/go/cargo
  adapters). A base failure that was a collection or load error is reported as
  `weak_overlap`, separately from a real assertion failure (`strong_overlap`).
  That is the distinction Otter++ ranks on and SWT-bench misses.
- **Certificates are signed.** Ed25519 plus a hash-chained audit row
  (`mini_ork/certify/seal.py`). The format is custom, though (see R5).

## Ranked improvements

Ranked by measured effect elsewhere × fit to a measured mini-ork failure × build
cost on existing modules. Each one follows §4.6 of INTERNALS: an inconclusive
outcome is `UNVERIFIED`, it lands in shadow with `would_block`, and a test proves
the abstention is not a pass.

### R1. Candidate pool with execution-first selection

**Others.**
- **Agentless:** a regression filter, then a reproduction filter, then a vote
  over AST-normalised candidates. 77 → 81 → 96 resolved of 300 (Lite).
- **CodeMonkeys:** a model writes new tests at *selection* time and runs them on
  base and on every finalist. Random pick 45.8% → 57.4%, against an oracle
  ceiling of 69.8%.
- **R2E-Gym:** execution decides and a learned score only pre-filters and breaks
  ties. 51.0% vs 42.8% (learned alone) and 43.7% (tests alone).
- **CodeMonkeys' "Barrel of Monkeys":** candidates from several model families,
  66.2% vs 62.8% for the best single member.

**mini-ork today.**
- `code-fix` has one implementer node with `retries` edges (max 2 rounds), in
  `recipes/code-fix/workflow.yaml`.
- ⑫'s pool-based `discrimination.score` has no CLI caller: no run produces a
  pool.
- A failure in any one verifier ends the single candidate's chance.

**Proposal.**
- `MO_CODEFIX_CANDIDATES=N` (default 1) fans the implementer out across
  heterogeneous lanes. Each candidate gets its own worktree, using the
  `register_implementer_submode` seam (`mini_ork/cli/execute_handlers.py:1370`).
- Normalise and dedupe the candidates, then run the existing verifiers on each.
- A new `select` node ranks them lexicographically:
  1. drop any candidate with a REFUTED level;
  2. most required levels PROVEN;
  3. independent check passes;
  4. fewest new failures *relative to the other candidates* (Agentless) — for
     ranking only, the publish bar stays absolute;
  5. selection-time discriminating tests, run on base and on every finalist;
  6. a model score only as a tie-break among execution-equivalent candidates.
- **The publisher bar does not move:** the winner still needs every required
  level PROVEN.
- The losers become the `candidates=` pool for ⑫, which finally gets a producer.
  ⑫ can also measure the share of generated tests that actually separate
  candidates: R2E-Gym found under 20% do.

**Cost and rollout.**
- N× implementer spend. Gate it by `risk_class`, as the SDD plan's I2 does.
- Start in shadow: run N, record which candidate the selector would have
  published versus the single-candidate baseline, and compare against the K1
  metrics (publish rate, $/published).

```mermaid
flowchart LR
  K[kickoff] --> ICA["independent check author<br/>other family · sealed"]
  K --> A[implementer · lane A]
  K --> B[implementer · lane B]
  K --> C[implementer · lane C]
  A & B & C --> N[normalise + dedupe]
  N --> V["verifiers per candidate<br/>level vector · flake state · changed-line coverage"]
  ICA --> V
  V --> F{any level REFUTED?}
  F -- yes --> L["dropped → ⑫ discrimination pool"]
  F -- no --> S["select: PROVEN levels → independent check →<br/>relative regressions → discriminating tests → model tie-break"]
  S --> P["publisher: winner still needs every required level PROVEN"]
```

### R2. Flakiness as an abstention, with memory across runs

**Others.**
- **FlakeFlagger** (10,000 reruns): 10 reruns find about ¼ of the flaky tests,
  and 100 find about ½.
- **Bazel** reports `FLAKY`, capped at 10 attempts. `pytest --fail-on-flaky`
  exits 7.
- **DeFlaker** flags a failing test that executed no changed line as likely
  flaky, without a rerun: 95.5% recall, 1.5% false alarms.
- **TestGen-LLM** admits a generated test only after 5 stable runs.

**mini-ork today.**
- **The re-run exists.** When the fail-to-pass overlap is non-empty, the replay
  runs *both* sides a second time. The final overlap is
  `(cand_pass₁ ∩ cand_pass₂) ∩ (base_fail₁ ∩ base_fail₂)`, the drop-outs are
  listed as `flaky`, and a re-run that cannot produce outcomes abstains
  (`certify/oracle.py:294`, `:390`, `:548`).
- **An entirely flaky overlap is a fail, not an abstention.** If nothing
  survives the re-run, the result is `passed: False, unverified: False` with
  reason `tests-do-not-exercise-change (flaky: …)` (`certify/oracle.py:429`).
  The test verifier emits it as a fail (`recipes/code-fix/verifiers/test.py:2058`),
  which sends the run back to the implementer and, once the retry rounds are
  spent, to rollback. A fix whose proving tests merely flickered is treated as
  a wrong fix. Under mini-ork's own rule, a measurement that could
  not settle should abstain and keep the tree.
- **Two runs is a minimal stability check.** Per FlakeFlagger, a test that
  stays stable over 2 runs is weak evidence that it is not flaky.
- **Generated tests are admitted on a single run per side.** Suite
  strengthening's candidate/base runs (`gates/suite_strengthen.py`) and the
  independent check's base/candidate pair (`certify/codefix_terms.py`) are not
  repeated.
- **There is no memory of flakiness across runs.** The same test can flicker in
  every run and be judged fresh each time.

**Proposal.**
1. **A flaky-only overlap abstains.** When the re-run empties a non-empty
   overlap, return `unverified: True` with `failure_kind: flaky`: the publish is
   withheld, the tree is kept, nothing is rolled back.
2. **Stable before admission.** Generated tests must reproduce *k*/*k* on base
   and pass *k*/*k* on the candidate before they are admitted (TestGen-LLM uses
   5).
3. **A flake registry.** A `test_flakes` table in state.db, keyed by repo + test
   id, fed by every replay's `flaky` list. A test with a flake history can never
   be the *sole* evidence for `target`.
4. **Triage with coverage.** Once R3 exists, a failure on a test that executed
   no changed line is classified pre-existing or flaky, not a regression.

Deterministic and cheap: about *k* × (overlap size) single-test runs.

### R3. Changed-line coverage as an instrument, with a vacuity guard

**Others.**
- **TDD-Bench** scores a reproduction test as fail-to-pass × coverage of the
  patch's changed lines.
- **SWT-bench** measures coverage deltas.
- **Meta ACH:** 49% of tests that kill a mutant add *no* line coverage. So
  coverage should be a second signal next to mutation, never a replacement.
- **diff-cover** returns **100% when no changed line has coverage data**. That
  is the trap to avoid.

**mini-ork today.** No changed-line coverage. The `coverage` key in
`execute_handlers.py:3938` is a verifier pass fraction. `target` is proven by
per-test *outcome* overlap, which cannot tell "fails on base because of the bug"
from "fails on base for an unrelated reason that the patch happens to fix".

**Proposal.**
- A `changed_lines` instrument: per-test contexts from `coverage.py`
  (`--cov-context=test`), c8/istanbul for JS, `llvm-cov` for Rust, and
  `go test -coverprofile` for Go, intersected with `git diff -U0`.
- It feeds `target`: the proving test must execute at least one changed line.
- **Zero measured lines is `UNVERIFIED`, never 100%.**
- No coverage adapter for the language → `NOT_APPLICABLE`, exactly as suite
  adequacy does today.

### R4. Polyglot suite adequacy via native mutation engines

**Others.** The native engines all scope a run to the change and write JSON:
- **Stryker:** `--mutate file:5-7`, incremental mode, and the published
  `mutation-testing-report-schema`.
- **cargo-mutants:** `--in-diff`.
- **gremlins:** `--diff`, with exit 19 for "nothing judged".
- **mutmut:** per-function hashes.

PIT removed its git-diff mode in 2025-02.

**mini-ork today.**
- ③ is Python-only. A JS/TS, Rust or Go change is `NOT_APPLICABLE`, so the
  green stands *unaudited*.
- `recipes/recursive-validate-impl/verifiers/tier3-property-mutation.py` already
  shells out to Stryker and fast-check, but only in that recipe.

**Proposal.**
- A per-language adapter behind `suite_adequacy`: delegate to the native engine,
  normalise its output to the report schema, and keep mini-ork's accounting.
- Map `Timeout`, `RuntimeError`, `CompileError` and PIT's `TIMED_OUT` /
  `RUN_ERROR` to `invalid`, never to killed.
- gremlins exit 19 and cargo-mutants' "nothing tested" → `UNVERIFIED`.
- Reuse the tier3 runner code rather than writing new spawning logic.

**Phase 2: concern-targeted semantic mutants (ACH style).** An LLM proposes
mutants that plant the kickoff's bug class.
- A deterministic pre-filter drops mutants that are identical to the original or
  differ only in comments. That alone took ACH's equivalence judge from P/R
  0.79/0.47 to 0.95/0.96.
- Mutants still undecided after the pre-filter are excluded from the score and
  reported, because letting a model *remove* a mutant is a model weakening a
  check.
- `mini_ork/verify/mutant_audit.py` (security mutants vs benign controls) is the
  existing seed.

### R5. Portable, signed verdicts (in-toto / SLSA VSA)

**Others.**
- in-toto Statements in DSSE envelopes, signed with cosign or `sigstore-python`.
- SLSA's Verification Summary Attestation records the verifier and version, a
  policy digest, input digests and the result.
- SLSA L3 requires the signing key to be unreachable from the untrusted steps.
- **Neither the VSA nor in-toto's simpler test-result format has an
  "inconclusive" value.**

**mini-ork today.** `certify/seal.py` signs *certificates* (Ed25519 plus the
audit chain) in a custom format. `verdict.json` and the level vector are
unsigned.

**Proposal.**
- Emit `verdict.intoto.jsonl` for every published run:
  - subject: the git tree hash plus the patch sha256;
  - a mini-ork predicate (`https://miniork.dev/verdict/v1`) carrying the
    three-valued level vector, verifier ids and versions, the recipe and knob
    digest, and the input digests from R6;
  - a standard SLSA VSA alongside it **only** when every required level is
    PROVEN, since the VSA cannot say "abstained".
- **Simple tier:** the existing seal key under `$MINI_ORK_HOME/keys/`, checked
  offline with `mini-ork verify-attestation --pubkey`.
- **Secure tier:** Sigstore keyless (OIDC) plus a Rekor transparency-log entry,
  with the key held by the control plane and never mounted into an agent
  sandbox.
- One config switch, per the two-tier rule in `CLAUDE.md`.

**Why it matters.** A maintainer receiving a mini-ork PR, or a mini-ork Cloud
customer, can check the claim without trusting the runtime. The public run page
(`console.miniork.dev/r/<slug>`) could then show a verifiable signature instead
of a screenshot of one.

### R6. Verdicts bound to input digests, plus independent re-verification

**Others.**
- **Bazel** reports `NO STATUS` when a cached test result's inputs changed.
- **Nix `--check`** fails a rebuild that differs.
- **SLSA `SLSA_BUILD_REPRODUCED`** needs two independent platforms with
  identical output.
- **Anti-pattern:** the SWE-bench harness pins images only by `:latest`, and
  caches by run id rather than patch content.

**mini-ork today.** The evidence ledger binds verdicts to `git write-tree`, but
only behind `MO_EVIDENCE_LEDGER` (default `0`). Image, toolchain and lockfile
digests are not bound. There is no re-run command.

**Proposal.**
1. **Bind the inputs.** Extend the ledger row with the image digest, toolchain
   versions, lockfile hash and test-file hashes. A verdict whose inputs differ
   from the tree being published is void, i.e. `UNVERIFIED`.
2. **Re-run independently.** `mini-ork verify --recheck <run>` re-runs the
   verifiers on a second node through the remote providers and compares the
   level vectors. Any divergence → `UNVERIFIED` plus a hermeticity finding.
3. **Two tiers.** The recheck is the secure, cloud tier. Locally, step 1 alone
   still catches stale evidence.

### R7. Waivers as recorded data, plus acceptance-criterion priority

**Others (BMAD TEA).**
- A waiver never changes the computed gate.
- It needs a named approver, an expiry, a remediation due date and an owner.
- Security failures and infra failures can never be waived.
- A **CONCERNS** state (pass with recorded debt): evidence that cannot be
  re-run, low-confidence oracles and unknown NFR thresholds cap the gate at
  CONCERNS.
- Priority-weighted coverage: every P0 criterion must be fully covered.

**mini-ork today.**
- The only waiver is an env var, `MO_ALLOW_UNPROVEN_TARGET=1`
  (`verify/levels.py:110`), with no approver, no expiry and no remediation.
- Acceptance criteria are flat.

**Proposal.**
- A `waivers` table: run or AC, level, approver, rationale, expires_at,
  remediation_due. Reuse the approvals ledger and CLI
  (`mini-ork approvals approve … --note`).
- The publisher reads the verdict *and* a valid waiver and records
  `published_with_waiver` as its own status. The verdict itself is untouched.
- REFUTED, security and toolchain levels cannot be waived.
- AC priority in the kickoff (`P0|P1|P2`): P0 must be PROVEN; a P2 abstention may
  publish with recorded debt.

### R8. Requirements as a graph, and checks on the requirements themselves

**Others.**
- **DevAI:** a requirement counts only if its prerequisites are met. That drops
  the top systems from ~44% to ~29%.
- **Agent-as-a-Judge** matched human consensus 90% of the time vs 70% for
  LLM-as-a-Judge. That is an offline evaluator, though, not a gate.
- **Spec Kit:**
  - `/checklist` tests whether each requirement is measurable and unambiguous;
  - `/analyze` flags requirements with no task and tasks with no requirement.

**mini-ork today.** Kickoff lint checks that the sections exist. ACs are flat.
The SDD plan's I3 (contract lint), I4 (slice-to-fit) and I7 (unrequested-change
audit) cover part of this, and are not yet live.

**Proposal.** Fold these into the SDD roadmap rather than adding a parallel
track:
- `depends_on: [AC-n]` on acceptance criteria. The ledger derives AC status as
  "own probe PROVEN and every prerequisite PROVEN".
- A deterministic plan↔AC coverage check: every AC has a plan step and a probe,
  and every plan step names an AC.
- An optional measurability lint on AC text. It is advisory only: a model may
  flag a criterion, but never pass one.

### R9. Edit-time enforcement, to fail before a whole implementer round is spent

**Others.**
- **SWE-agent** reverts an edit that adds new fatal lint errors, measured
  against a baseline: 15.0% → 18.0% (Lite).
- **Aider** loops on fatal lint and tests: 20.3% → 26.3% (Lite).
- **tdd-guard** blocks edits in a PreToolUse hook. Its LLM validator is the part
  *not* to copy.

**mini-ork today.** The test-weakening guard, scope guards and the fallbacks
check run *after* the implementer finishes, so each violation costs a retry
round (max 2). In the K0 audit, verify failures were a $126 bucket.

**Proposal.** A deterministic PreToolUse hook for implementer sessions on lanes
that support hooks, building on `hooks/scope-enforce.sh`. It blocks:
- writes that add new fatal syntax or lint errors relative to the base: Python
  `compile()` plus ruff's F/E9 tier, `tsc --noEmit` on touched files where it is
  fast;
- writes to sealed-check paths, protected test files, and paths outside "Files
  in scope".

It saves spend only. The post-hoc guards stay the authority, because a hook can
be bypassed by a lane without hooks.

### R10. Judge input hygiene, and an audit for false rejections

**Others.**
- **R2E-Gym:** with an execution-free verifier choosing, the Best@26 resolve
  rate fell from 42.8% to 37.6% once the agent's own "thoughts" were removed
  from its input. Judges lean on the agent's self-narrative.
- **BMAD's claims check:** the author's claims are read only *after* an
  independent trace.
- **OpenAI:** of 138 SWE-bench Verified tasks that o3 did not consistently
  solve, 59.4% had material test or description flaws (35.5% narrow tests that
  enforce implementation details). Those are false rejections.
- **judgy** corrects aggregate pass rates for judge TPR/TNR.

**mini-ork today.** Reviewers may only veto, so the damage is false *rejects*:
the SDD plan measured a reviewer that failed 5/8 correct fixes, and $169 of
spend was lost to post-implementation rejections. Oracle integrity has a
`known_good_proven` control, but it is synthetic.

**Proposal.**
- A/B a reviewer prompt that receives the diff and the evidence files but not
  the implementer's narrative. Measure it with the existing judge-validity
  envelopes.
- A periodic false-REFUTED audit: sample REFUTED runs and re-check whether the
  refuting test was valid, e.g. by applying the eventual accepted fix.

### R11. A formal-verification lane (opt-in recipe)

**Others.** In AutoVerus, the Verus checker decides:
- the LLM may only add proof annotations;
- an AST diff freezes the spec and the code;
- any output containing `assume(` or `admit()` is rejected;
- it proves over 90% of 150 Verus-Bench tasks.

dafny-annotator allows only `assert` / `invariant` / `decreases` lines.

**Fit.** This is mini-ork's rule in its purest form: the model proposes, the
checker decides, and a timeout is `UNVERIFIED`. Applicability is narrow (Verus,
Dafny, Lean users), so it ranks last. It is a differentiator for high-assurance
users, not a general improvement.

## Not worth copying

Each item is a defect observed in the surveyed projects:

- **Rerun-until-green.** It turns a flaky failure into a pass. Use an explicit
  FLAKY state (R2).
- **diff-cover's 100% when nothing was measured,** and its `--minimum-change`
  auto-pass.
- **PIT counting `TIMED_OUT`, `RUN_ERROR` and `EQUIVALENT` as detected.**
- **SWT-bench counting a test that errors on base as a reproduction.**
  `broken_probe` already avoids this.
- **A reviewer allowed to approve:** SpecRover, and SWE-agent's `accept_score`
  stop.
- **An iteration cap that falls through to "done":** MetaGPT QA (5 rounds) and
  ChatDev (3 cycles).
- **Prompt-only "mandatory" gates:** Spec Kit extension hooks, superpowers'
  skills, and BMAD v4 gate rules written as prose for the LLM to apply.
- **A trace gate whose PASS means tests are *mapped*, not *passing*:** BMAD TEA's
  trace step never runs tests.
- **Image pins by `:latest` and result caches keyed by run id:** the SWE-bench
  harness.
- **An LLM-judged docstring equivalence counted as a vote equal to a Dafny
  proof:** Clover.

## Suggested sequence

| Phase | Items | Why this order |
|---|---|---|
| 0 | Decide the shadow backlog: probe validity, evidence ledger, certify terms, promotion guards (`mini-ork garden` already reports `would_block` for certify terms) | Already built; the OSS lesson is that enforcement beats sophistication |
| 1 | R2 flaky state, R3 changed-line coverage, R9 edit-time hook | Deterministic, cheap, no LLM; R2 and R3 sharpen `target` and are prerequisites for R1's ranking |
| 2 | R1 candidate pool (shadow, N = 2–3 across model families) | The largest measured effect; needs phase 1 to rank well; gives ⑫ its producer |
| 3 | R4 polyglot adequacy; R7 waivers + AC priority; R8 folded into the SDD roadmap (I3/I4/I7) | Widens the instruments to non-Python repos; turns waivers into data |
| 4 | R6 input digests + recheck; R5 signed verdicts | Pairs with mini-ork Cloud; makes the verifier's output checkable from outside |
| later | R10 judge hygiene A/B; R4 phase 2 semantic mutants; R11 formal lane | Lower or narrower measured payoff |

Every item that can block a publish follows the existing rule: shadow first,
record `would_block`, and flip only after shadow shows no veto on a fix that was
confirmed correct, with n ≥ 30 (n = 6 is noise).

## Implementation status (2026-12-05)

Status of each ranked item as merged into `main`. "Default" is what a plain
`mini-ork run code-fix` does with no environment set: **live** (already decides),
**shadow** (measures and records `would_block`, never changes a verdict),
**opt-in** (off until enabled), or **manual** (a CLI entry point, not wired into
a run). Commits cite `git log --oneline`.

| Item | What shipped | Module | Default | Still open |
|---|---|---|---|---|
| R1 | Execution-first selection: N isolated code-fix runs on different implementer lanes, ranked by a cross-candidate test matrix (`898ec704`, `614c1fed`, `1e5675de`, `1f8a7f1c`, `b5e7b456`, `f8e9fd83`) | `mini_ork/verify/select.py`, `mini_ork/verify/candidate_matrix.py`, `mini_ork/cli/candidates.py` | manual: `mini-ork candidates <kickoff> --target <repo> --lanes …` (not an in-run node). Live smoke 2026-12-06: two real code-fix children (minimax, deepseek_flash) both 4/4 PROVEN → decision `publish` | the relative-regression key is always empty (code-fix children write no `regressions.json`); no production n for the ranking |
| R2 | A flaky-only fail-to-pass overlap abstains (`unverified: true, flaky_only: true`), generated tests must agree across k runs, and a per-repo flake registry remembers flaky ids (`cfdfaa3e`, `5222c329`, `e578e4a5`) | `mini_ork/certify/oracle.py`, `mini_ork/certify/codefix_terms.py`, `mini_ork/gates/suite_strengthen.py`, `mini_ork/verify/flake_registry.py` | live abstention (`MO_REPLAY_FLAKY_ABSTAIN` on); k=3 (`MO_GENERATED_TEST_RUNS`); registry shadow (`MO_FLAKE_REGISTRY=shadow`) | no window/decay tuning; the registry blocks only the sole-proof case, and only under `enforce` |
| R3 | Changed-line coverage with the vacuity guard — zero measured lines is UNVERIFIED, never 100% (`0dca566c`, `5d8984db`) | `mini_ork/verify/changed_lines.py` | shadow (`MO_CHANGED_LINES=shadow`) | the gate flip awaits n ≥ 30 shadow with no veto on a fix confirmed correct |
| R4 | Polyglot suite adequacy via Stryker / cargo-mutants / gremlins (`63efbb9d`) | `mini_ork/gates/mutation_engines.py` | shadow (`MO_SUITE_ADEQUACY_POLYGLOT=shadow`) | not yet passed a base ref by the code-fix verifier, so it judges only the candidate tree; phase-2 semantic mutants undone |
| R5 | Signed, portable verdicts: an in-toto Statement in a DSSE envelope built from the level report, signed at publish (`7235892d`, `e185ef7d`) | `mini_ork/certify/attestation.py` | live (`MO_ATTEST=1`) with local Ed25519; vault tier opt-in (`MO_ATTEST_SIGNER=vault`) | key rotation and revocation are not implemented |
| R6 | Evidence-ledger rows bind input digests; `recheck` re-runs a finished run on its exact tree; every code-fix run records `candidate.diff` (`f9d197f1`, `5b88d64c`, `d4a662c1`, `b95a7608`) | `mini_ork/verify/evidence_ledger.py`, `mini_ork/verify/recheck.py`, `recipes/code-fix/verifiers/test.py` | ledger off by default, inputs bound only under `MO_EVIDENCE_LEDGER=1` (the literal `enforce` is not parsed); `mini-ork recheck` manual. Live 2026-12-06: recheck of a real published code-fix run from its `candidate.diff` → REPRODUCED | inputs are not bound at the default mode; the image tier is untested here |
| R7 | Waivers as recorded data, kept apart from the verdict, with paper and signed tiers (`b4b81b69`) | `mini_ork/verify/waivers.py` | live records, paper tier (`MO_WAIVER_REQUIRE_SIGNATURE=0`); signature opt-in | the signed tier needs an approver-key set stood up per install |
| R8 | Acceptance criteria as a dependency graph with priorities and plan coverage, reading both framework-edit and code-fix plan shapes (`bc866cf4`, `6412c9d7`) | `mini_ork/verify/ac_graph.py` | manual (`mini-ork ac-graph`) | not wired into a run; AC priority does not yet gate anything; the code-fix planner does not cite AC ids, so coverage on its plans reads false |
| R9 | Edit-time guard as a PreToolUse hook, fail-open on its own errors (`01cf5f41`) | `mini_ork/verify/edit_guard.py` | shadow (`MO_EDIT_GUARD=shadow`) | blocks only under `MO_EDIT_GUARD=1`; host-hook coverage varies by host |
| R10 | Facts-only reviewer inputs, and a false-rejection audit (`b2e8410f`, `d4a662c1`, `4d1159b1`) | `mini_ork/review/narrative.py`, `mini_ork/verify/false_reject_audit.py` | facts-only opt-in (`MO_REVIEWER_NARRATIVE=facts`; default `full`); `mini-ork false-rejects` manual (727 rejected / 19 paired, 2.6% on the primary DB) | the A/B arm has no measured n yet; the audit is not scheduled |
| R11 | A formal-proof checker where the checker decides and the model cannot cheat (`b0f1f56e`, `b242e411`) | `mini_ork/verify/formal_check.py` | opt-in (recipe lane) | **z3-only live path**: the Lean, Dafny and Verus toolchains are not installed here, so those lanes report UNVERIFIED |

**Fixes the programme's own runs forced** (each found by a real run, not a fixture):

| Fix | Commit | What it closes |
|---|---|---|
| Numbered verification commands are commands | `b576b0f1` | `1.`-numbered items were dropped and the profile was readied anyway — seven runs started with an empty test gate |
| A spec test that breaks inside its own harness abstains | `e5e0a367` | blind spec-test fixture bugs (wrong-arity helper call, `mkdir` without parents, module-level `NameError`) rolled back correct implementations |
| Abstention propagates to a fixpoint | `844beece` | an abstained verifier's grandchildren fell into "unresolved workflow parents", counted as failures, and rolled back the tree |
| Real-run shapes (attest from the level report, tolerant `verifier_test.json`, engine-written facts) | `d4a662c1` | three bugs the instruments' fixtures hid, found by one real code-fix run |
| Byte-identity pins isolated from shadow keys | `6e10630e` | two default-on shadow payload keys turned two unrelated pin tests red on `main` |
| `mini-ork` subcommands for every instrument | `2e8fc1fc` | `attest`, `recheck`, `select`, `candidate-matrix`, `candidates`, `waivers`, `flakes`, `changed-lines`, `formal-check`, `false-rejects`, `ac-graph` |

**Open items.**

- **The formal checker is z3-only here.** The trust rules are toolchain-neutral,
  but only the `z3` SMT-LIB probe is installed, so the checker's live path is
  z3; the Lean / Dafny / Verus lanes abstain (UNVERIFIED) until their toolchains
  exist.
- **Input digests bind only under `MO_EVIDENCE_LEDGER=enforce`** — the enforcing
  mode, which the parser spells `1`. In the default (`off`) and `shadow` modes
  the ledger records, but a run's inputs are not bound; enforce is what makes
  the ledger checkable from outside. The literal string `enforce` is not parsed
  today (only `1` and `shadow` are), so set `1` to enforce.
- **Polyglot adequacy is not passed a base ref.** The code-fix verifier hands it
  the candidate tree only, so it cannot yet prove a mutant was killed *because*
  of the patch (the Python path's baseline does); it stays shadow.
