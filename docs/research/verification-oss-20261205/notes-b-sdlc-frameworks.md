# Verification and quality gates in open-source AI-assisted SDLC frameworks

Research date: 2026-12-05. Method: shallow clones (read only, nothing executed) under
`clones/`,
older versions pulled from tagged raw files, papers checked against arXiv HTML. Stars, license and push dates
come from the GitHub API on 2026-12-05. Anything I could not confirm from source is marked **UNCONFIRMED**.

The main question for each project: is the check **ENFORCED** (a hook, a CI exit code, or a harness that
refuses) or **ADVISORY** (prompt text the model can ignore)?

---

## 0. Summary table

| Project | What is verified | Enforced or advisory | Who decides | Gate states |
|---|---|---|---|---|
| BMAD v4 QA "Quinn" (`bmad-core`) | risk, test design, AC to test trace, NFRs, review | **Advisory** ("Advisory only - teams choose their quality bar") | LLM | PASS / CONCERNS / FAIL / WAIVED |
| BMAD TEA module (current; skills plus `tea-*` CLIs) | AC to test coverage gate, NFR evidence audit, test-review score | Skill on its own: advisory. **CLI: enforced** through exit codes, with deterministic re-validation of the LLM's matrix and decision | LLM classifies; the CLI recomputes the decision | PASS / CONCERNS / FAIL / NOT_EVALUATED; WAIVED is human-only |
| BMAD v7 core (`bmad-code-review`) | edge cases, verification gaps, claims check | Advisory | LLM | findings only |
| GitHub Spec Kit | requirement quality (checklists), cross-artifact consistency (`/analyze`), constitution | Commands are advisory. Artifacts must exist (script `exit 1`). **Workflow `gate` steps are enforced human approve/reject** | LLM reports; human approves | CRITICAL/HIGH/MEDIUM/LOW findings; approve/reject gates |
| obra/superpowers | evidence before completion claims, TDD, root-cause debugging, two-stage review | **Advisory.** The only hook is SessionStart context injection | LLM (self-discipline) | reviewer ✅/❌/⚠️ "cannot verify"; Ready to merge Yes/No/With fixes |
| nizos/tdd-guard | test-first and minimal implementation on every edit | **Enforced.** A Claude Code PreToolUse hook returns `block` | LLM validator plus deterministic fast paths and the last test-reporter output | block / allow (null) |
| Agent-as-a-Judge + DevAI | satisfaction of hierarchical requirements | Not a gate: an offline evaluator | LLM agent reading the workspace (no code execution) | satisfied true/false per requirement (+ ratio and confidence under majority vote) |
| MetaGPT | QA writes, runs and debugs tests; LGTM/LBTM code review | Tests run as a subprocess, but **nothing gates**. On current `main` the QA role is not hired at all | LLM reads the output (PASS/FAIL and who fixes it) | PASS/FAIL text; at most 5 rounds, then it stops |
| ChatDev | 1.0: runs `main.py` for 3 s and looks for "Traceback"; 2.0: an LLM runs the code through a tool | Loop condition only; never fails the run | 1.0: string match; 2.0: LLM | bugs / no bugs; at most 3 cycles |
| PR-Agent (The-PR-Agent, formerly qodo-ai) | review findings, ticket compliance, merge recommendation | **Enforced only if** the repo makes `PR Agent - Review` a required check. Deterministic checks fail closed; the model can only veto | Deterministic checks first; the model can only make the verdict more cautious | no_concerns_found / needs_review / changes_required; ticket: Fully / Partially / Not compliant / PR Code Verified |
| AgentCoder | code vs independently designed tests | A harness loop (research code) | Execution results | pass count; selection threshold |

---

## 1. BMAD-METHOD

**Meta:** bmad-code-org/BMAD-METHOD, about 56.2k stars. The LICENSE is MIT with a trademark notice (the GitHub API reports NOASSERTION). Last push 2026-12-05, HEAD `c978bf8` v7.2.0 (2026-12-03).
**TEA module:** bmad-code-org/bmad-method-test-architecture-enterprise, 124 stars, MIT, HEAD `c54253c` v4.10.3 (2026-12-04).

**Where the Test Architect lives now.** The PASS/CONCERNS/FAIL/WAIVED gate files the brief asks about came from **v4** (`bmad-core/`). In v6/v7 the core repo removed the Test Architect. The CHANGELOG says "TEA Module Moved to External" (#1430, #1443). It is now a separate repo plus npm package with headless CLIs. Core v7 keeps only `bmad-qa-generate-e2e-tests` and `bmad-code-review`. Each generation is covered below.

### 1a. BMAD v4.43.1: Quinn, the classic gate files

Files (tag v4.43.1):
- Agent: https://github.com/bmad-code-org/BMAD-METHOD/blob/v4.43.1/bmad-core/agents/qa.md
  - `role: Test Architect with Quality Advisory Authority`
  - "Advisory only - teams choose their quality bar."
  - "never block arbitrarily"
  - The agent may only edit the story's "QA Results" section.
- Gate template: https://github.com/bmad-code-org/BMAD-METHOD/blob/v4.43.1/bmad-core/templates/qa-gate-tmpl.yaml
- Gate task: https://github.com/bmad-code-org/BMAD-METHOD/blob/v4.43.1/bmad-core/tasks/qa-gate.md ("This gate serves as an advisory checkpoint").
- Other tasks under `bmad-core/tasks/`: `risk-profile.md`, `test-design.md`, `trace-requirements.md`, `nfr-assess.md`, `review-story.md`.
- Gate location: `core-config.yaml` → `qa.qaLocation: docs/qa`. Files are written to `docs/qa/gates/{epic}.{story}-{slug}.yml`.

**Gate file schema (v1).** Required fields:
- `schema: 1`
- `story`, `story_title`
- `gate: PASS|CONCERNS|FAIL|WAIVED`
- `status_reason` (1–2 sentences)
- `reviewer`, `updated`
- `waiver: {active: false}`
- `top_issues[]`, each with `{id, severity: low|medium|high, finding, suggested_action}`. Issue ID prefixes: SEC-/PERF-/REL-/TEST-/MNT-/ARCH-/DOC-/REQ-.
- `risk_summary{totals{critical,high,medium,low}, recommendations{must_fix,monitor}}`

Optional fields:
- `quality_score`
- `expires` (gate freshness)
- `evidence{tests_reviewed, risks_identified, trace{ac_covered, ac_gaps}}`
- `nfr_validation{security|performance|reliability|maintainability: {status, notes}}`
- `history[]` (append-only audit trail)
- `recommendations{immediate, future}` with `refs`

The waiver block is `{active: true, reason, approved_by}`. The story file gets the line `Gate: {STATUS} → <path>`.

**Gate rule ("deterministic", but written as prose for the LLM to apply).** Source: `review-story.md`, "Gate Decision Criteria":
1. Risk: any score ≥ 9 → FAIL (unless waived); ≥ 6 → CONCERNS.
2. Trace: a missing P0 test → CONCERNS; a missing security/data-loss P0 test → FAIL.
3. Issues: any high severity → FAIL; any medium → CONCERNS.
4. NFRs: any FAIL → FAIL; any CONCERNS → CONCERNS; otherwise PASS.
5. "WAIVED only when waiver.active: true with reason/approver."

Quality score: `100 − 20×FAILs − 10×CONCERNS`.

When the review deepens: deep review is triggered by auth/payment/security files, no tests added, a diff over 500 lines, a previous gate of FAIL/CONCERNS, or more than 5 ACs.

Risk profile (`risk-profile.md`): probability (1–3) × impact (1–3), giving a score of 1–9 per risk. Each risk gets an ID (SEC-001, …) and lands in `risk_summary`.

Trace (`trace-requirements.md`): maps each AC to tests using Given-When-Then *as documentation, not as test code*. Coverage per AC is `full|partial|none`.

NFR (`nfr-assess.md`, "Fail-safe for Missing Inputs"): a missing target or missing evidence means CONCERNS with the note "Target unknown". The deterministic rule: FAIL if any NFR fails; CONCERNS if any is unknown, partial, or missing evidence; PASS only when all have evidence.

**Enforced or advisory:** fully **ADVISORY**.
- The LLM writes the YAML. Nothing in BMAD reads the gate file to block a merge.
- The story status recommendation is "Ready for Done" or "Changes Required" ("owner decides").
- **Who overrides:** a human sets `waiver.active`. The waiver records only `reason` and `approved_by`, with no expiry or remediation.
- **Inconclusive evidence:** unknown NFR targets become CONCERNS. Under "Blocking Conditions" the review stops and asks for clarification if no tests exist when they were required, or if the File List is empty.

### 1b. TEA module (current): Murat, the Test Architect

Skills in `skills/`:
- `bmad-tea-test-design`
- `bmad-tea-trace` (traceability plus the gate)
- `bmad-tea-nfr`
- `bmad-tea-test-review`
- `bmad-tea-automate` (including a "red" ATDD mode)
- `bmad-tea-framework` (CI templates)
- `bmad-tea-evaluate`

There are headless CLIs for each: `cli/trace.js`, `cli/nfr.js`, `cli/test-review.js`.

**Trace gate (the core gate).**
- Phase 2 logic: https://github.com/bmad-code-org/bmad-method-test-architecture-enterprise/blob/main/skills/bmad-tea-trace/steps-c/step-05-gate-decision.md
- Eligibility: the gate is evaluated only when `allow_gate && collection_status == 'COLLECTED'`. The other collection states are WAIVED, RESTRICTED, INACCESSIBLE and DEFERRED_SHARED, and each gives `NOT_EVALUATED`. A summary JSON is still emitted, and any stale gate file is deleted.
- Rules. Default thresholds from `cli/lib/trace-command.js` L24: `p0_required 100, p1_target 90, p1_minimum 80, overall_minimum 80`.
  1. P0 coverage < required → FAIL. Only FULL coverage counts for P0, so PARTIAL, UNIT-ONLY or INTEGRATION-ONLY on a P0 fails.
  2. Overall < minimum → FAIL.
  3. P1 < minimum → FAIL.
  4. P1 ≥ target → PASS.
  5. P1 between minimum and target → CONCERNS.
  6. WAIVED is "deliberately not computed". Only a human sets it after the fact.
- Overlays that can only lower the decision:
  - A synthetic oracle (requirements the agent inferred) with confidence below high caps PASS at CONCERNS.
  - Any requirement covered *only* by recorded live verification caps the run at CONCERNS. The reason: "a point-in-time observation with no re-runnable artifact".
  - Fresh live failures turn PASS into CONCERNS.
- Skipped, fixme and pending tests never count as evidence. The comment explains why: one `test.skip` must not be able to "buy back a PASS".
- **Trace does not run tests.** "Trace never produces this file and never runs anything to produce it" (`step-02-discover-tests.md`). Coverage is a mapping from criteria to existing tests (static, `contract_static` mode) plus an optional `live-verification-results.json` that any producer may write. So a trace PASS means *mapped coverage*, not *passing tests*.

**Waivers never change the decision.** Section 2b: "A waiver is a human override of a FAIL decision. This workflow never grants one and never applies one."
- The register: `gate-waivers.md`, passed as `--waiver-register`.
- Each entry is checked against the validity rules in `checklist.md` under "Waiver Scenarios" (https://github.com/bmad-code-org/bmad-method-test-architecture-enterprise/blob/main/skills/bmad-tea-trace/checklist.md, about L602):
  - `fail_only`
  - `business_justification`
  - `approver_authority` (VP/CTO/PO)
  - `expiry_present` ("does NOT apply to future releases")
  - `remediation_due_date`
  - `not_security` ("Security vulnerabilities are NOT waived (enforced)")
  - `contract_complete`
- The fields a waiver must carry are listed in `trace-template.md` under "Waiver Details" (about L542): reason, approver with role, approval date, expiry, monitoring plan, and a remediation plan (fix target, due date, owner, verification).
- Invalid waivers are reported along with the check IDs they failed. A gap that a waiver covers stays in the gap analysis and in every percentage.
- "There is no default waiver expiry anywhere in the repo."

**What the CLI enforces** (`tea-trace`; https://github.com/bmad-code-org/bmad-method-test-architecture-enterprise/blob/main/docs/reference/tea-trace-cli.md):
- It freezes the oracle ledger (criteria IDs and priorities taken from the source doc) **before** the agent starts.
- It snapshots the input bytes and the git revision, and re-checks them after every agent exit. A changed input or a moved revision stops the run without a retry.
- After the agent exits, `cli/lib/trace-command.js` (about L1445–1504) recomputes `expectedStatus` from the coverage counts:

  ```js
  let expectedStatus = !p0Met || !overallMet || !p1MinimumMet ? 'FAIL' : p1TargetMet ? 'PASS' : 'CONCERNS';
  ...
  if (summary.gate_status !== expectedStatus) throw new Error('Trace gate decision contradicts its coverage and confidence evidence.');
  ```

  `GATE_STATUSES = {PASS, CONCERNS, FAIL}`, so the agent can never emit WAIVED. The code comment adds: "criterion classification remains the skill's assessment". In other words, the LLM still decides FULL/PARTIAL/NONE per criterion.
- Exit codes:

  | Exit | Meaning |
  |---|---|
  | 0 | PASS, accepted CONCERNS, or no gate |
  | 1 | FAIL, or CONCERNS when `--fail-on concerns` |
  | 2 | invalid config or input, or the agent is unavailable |
  | 3 | the agent failed, or its artifacts failed validation after retries |

  Retries quote the first line of the last rejection back to the agent.

**Test-review CLI** (https://github.com/bmad-code-org/bmad-method-test-architecture-enterprise/blob/main/docs/reference/tea-test-review-cli.md):
- Exit 1 on the fail threshold; the knobs are `--min-score`, `--fail-on`, `--max-critical` and `--fail-on-skip`.
- `--waive <reason>` **requires** `--waive-until <future date>`. "Exit 2/3 never waivable": an infrastructure or agent failure cannot be waived.
- **Control-plane guard:** "a PR diff that edits the vendored skill or its knowledge base exits 2". A PR cannot rewrite its own reviewer.
- **"Context raises findings, never waives them."** A report must declare `Context Waivers Applied: 0`, and a non-zero value is rejected.
- "A report claiming more evidence than the run supplied (`pr_diff` when the CLI supplied `none`) is rejected as exit 3."
- A verdict file whose exit code contradicts the verdict is refused at render time.

**NFR** (`skills/bmad-tea-nfr/steps-c/nfr-status-definitions.md`):
- PASS / CONCERNS / FAIL / N/A.
- A domain takes the worst status among its findings.
- "If the threshold … was marked UNKNOWN … the finding must be CONCERNS, never PASS. An absent measurement is not evidence."
- Configuration-only evidence for a runtime outcome is CONCERNS and must name the missing observation.

**Risk** (`skills/bmod-tea/knowledge/probability-impact.md`): probability × impact on a 1–9 scale, mapped to an action:

| Score | Action |
|---|---|
| 1–3 | DOCUMENT |
| 4–5 | MONITOR |
| 6–8 | MITIGATE (CONCERNS at the gate) |
| 9 | BLOCK (automatic FAIL until resolved or waived) |

`risk-governance.md` adds a risk lifecycle: OPEN → MITIGATED → WAIVED → ACCEPTED, with an owner, a waiver approver and an expiry.

**Evaluate** (`docs/explanation/how-evaluate-works.md`):
- "An agent evaluator must qualify through repeated attempts … a model judge must agree sufficiently with your human-labeled examples before its trial scores count."
- Failures are deliberately planted (mutations) to measure whether the evaluation detects them.
- The target runs confined (sandboxed).

**Enforced or advisory:**
- Skill mode (run in chat): **advisory**. The JS blocks in the step files are pseudo-code the LLM is told to follow.
- CLI mode: **enforced** through CI exit codes. The publisher opens a GitHub check run, and the repository has a dogfooding workflow, `.github/workflows/tea-test-review.yaml`.

**Traceability:**
- The chain is criterion ID (`AC-`, `FR-`, `NFR-`, `REQ-`) → frozen oracle ledger → coverage matrix (FULL / PARTIAL / UNIT-ONLY / INTEGRATION-ONLY / NONE per criterion) → `e2e-trace-summary-{run_key}.json` (schema 0.3.x) → `gate-decision-{run_key}.json` (schema 0.1.0, with `gate_status`, `gate_policy`, `rationale`, `p0_status`, …).
- Live records carry a `source_sha`, which is enforced.

**Measured effect:** none published that I found. The repo has skill evals (`evals/bmad-tea-*/cases.json`) and a diagnostic `test/eval-trace.js`.

### 1c. BMAD v7 core review

`skills/method/bmad-code-review/` (https://github.com/bmad-code-org/BMAD-METHOD/tree/main/skills/method/bmad-code-review) runs lenses: Edge Case Hunter and Verification Gap.

- **Claims check** (`references/claims-check.md`). The author's narrative (commit messages, description) is read "for the first time" only *after* path tracing is finished, so "the claims cannot steer it retroactively". "The narrative is the author's testimony, not evidence". The reviewer tries to falsify each claim.
- **Verification-gap lens** (`review-prompts/verification-gap.md`) has four gap shapes:
  - regression
  - missing adoption
  - broken verification (skipped, flaky, too weak)
  - stale verification

  "Before saying no test exists, search the repo for the symbol." The lens assigns no severity. It is advisory.

**Distinctive ideas from BMAD/TEA:**
1. **A waiver register kept separate from the verdict.** A waiver never changes the derived decision, is validated against named checks (fail-only, approver authority, expiry, remediation due date, no security waivers), and is shown next to the verdict.
2. **The LLM classifies; deterministic code decides.** The CLI recomputes the gate from counts and rejects any LLM decision that contradicts them. The oracle is frozen before the agent runs.
3. **Evidence strength caps the verdict.** Non-re-runnable live observations, synthetic or low-confidence oracles, and UNKNOWN thresholds all cap at CONCERNS. Infrastructure failures can never be waived. A PR cannot edit its own reviewer (the control-plane guard).

---

## 2. GitHub Spec Kit

**Meta:** github/spec-kit, about 153.8k stars, MIT, HEAD `be0c8d6` release 1.4.8 (2026-12-04).

**What is verified, and how.** Each item is a prompt template under `templates/commands/`:

- **`/speckit.clarify`** (https://github.com/github/spec-kit/blob/main/templates/commands/clarify.md)
  - Runs an ambiguity scan over a fixed taxonomy and marks each category Clear / Partial / Missing.
  - Asks **at most 5** questions, one at a time, as multiple choice with a recommended option.
  - Each answer is written back into the spec under `## Clarifications` → `### Session YYYY-MM-DD`.
  - The final coverage table marks each category Resolved / Deferred / Clear / Outstanding.
- **`/speckit.analyze`** (https://github.com/github/spec-kit/blob/main/templates/commands/analyze.md)
  - "STRICTLY READ-ONLY" consistency analysis across spec.md, plan.md, tasks.md (and data-model.md when present).
  - Builds an inventory of requirements (FR-###, SC-###) and maps tasks to them, by explicit ID or inferred from keywords.
  - Detection passes: duplication, ambiguity (vague adjectives, TODO placeholders), underspecification, constitution alignment, coverage gaps (requirements with zero tasks, tasks with no requirement), and inconsistency (terminology drift, contradictory field constraints).
  - **"Constitution conflicts are automatically CRITICAL."**
  - Output: a findings table capped at 50 rows, a coverage % (requirements with ≥ 1 task), and next actions. "If CRITICAL issues exist: Recommend resolving before implement."
  - "Deterministic results: Rerunning without changes should produce consistent IDs and counts". This is asked of the LLM; nothing checks it.
- **`/speckit.checklist`** (https://github.com/github/spec-kit/blob/main/templates/commands/checklist.md)
  - "UNIT TESTS FOR REQUIREMENTS WRITING". Explicitly "NOT for verification/testing" of the implementation.
  - Items look like "Is 'fast loading' quantified with specific timing thresholds? [Clarity, Spec §NFR-2]".
  - "MINIMUM: ≥80% of items MUST include at least one traceability reference" (a `[Spec §X.Y]` reference or a marker: `[Gap]`, `[Ambiguity]`, `[Conflict]`, `[Assumption]`).
  - Items are generated unchecked. "checkbox state belongs to the reviewer". `[x]` means a reviewer approved the requirement quality.
- **`/speckit.implement`** (`templates/commands/implement.md`)
  - Reads the checklist state as a "read-only gate". It counts checked and unchecked items, and if any are unchecked it must **STOP and ask** "proceed anyway? (yes/no)".
  - "Follow TDD approach"; "Validate that tests pass and coverage meets requirements".
  - All of this is prompt text.
- **Constitution and plan.** The plan template (`templates/plan-template.md` L39–43) has a "Constitution Check — *GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*" section and a **Complexity Tracking** table: `| Violation | Why Needed | Simpler Alternative Rejected Because |`, filled "ONLY if Constitution Check has violations that must be justified". `spec-driven.md` describes the Simplicity and Anti-Abstraction gates and a "Test-First (NON-NEGOTIABLE)" article.
- **How tasks link to tests.** In `templates/tasks-template.md`:
  - "Tests are OPTIONAL - only include them if explicitly requested in the feature specification."
  - When present: "Write these tests FIRST, ensure they FAIL before implementation."
  - Tasks are tagged `[US1]` (user story) and `[P]` (parallel); each story has an "Independent Test" line.
  - No ID links an FR or acceptance scenario to a test. The only trace is `/analyze`'s inferred mapping from FR to task.

**What is enforced:**
- Scripts: `scripts/bash/check-prerequisites.sh` does `exit 1` when the feature dir, plan.md or tasks.md is missing. This enforces that artifacts *exist*, not that they are any good.
- **Workflow engine gates** (enforced by the CLI):
  - In `workflows/speckit/workflow.yml`, `review-spec` and `review-plan` are `type: gate` steps with `options: [approve, reject]` and `on_reject: abort`.
  - The implementation is `src/specify_cli/workflows/step/gate/__init__.py`. When stdin is not a TTY the step returns PAUSED, and `specify workflow resume` continues it, with a `verdict_input` supplying the choice.
  - These are human approval gates. There is no gate on tests or code.
- Extension hooks (`.specify/extensions.yml`, `hooks.before_*` / `after_*`, `optional: false`) are run *by the agent*. The template has to say "Emitting the block alone does not run the hook", so they are **advisory**.

**Gate semantics:**
- `/analyze` severity: CRITICAL (a constitution MUST is violated, or a core requirement has zero coverage), HIGH, MEDIUM, LOW.
- Checklist PASS/FAIL means "all items checked".
- Workflow gates: approve / reject, with abort, skip or retry.
- Override: the user answers "yes" at implement, or approves a workflow gate. Constitution exceptions go in Complexity Tracking with a rationale.

**Inconclusive evidence:** `/analyze` says "NEVER hallucinate missing sections"; clarify uses Deferred and Outstanding; data-model checks are skipped "if absent … do not … fail analysis".

**Who decides:** an LLM for every analysis; a human for the gates.

**Measured effect:** none found in the repo.

**Distinctive ideas:**
1. **Requirement-quality "unit tests"** that check the spec itself (measurable, unambiguous, complete) before any code. Each item cites a spec section or a gap marker.
2. **A cross-artifact coverage check** (every FR has a task, every task traces to an FR), with constitution MUST violations automatically CRITICAL.
3. **Complexity Tracking** as a recorded, justified exception (violation / why needed / simpler alternative rejected because), plus clarify's bounded, dated Q&A log written into the spec.

---

## 3. obra/superpowers

**Meta:** obra/superpowers, about 332.9k stars (as the API reports), MIT. Last push 2026-11-28; HEAD `22f0b46` v7.0.2.

**Mechanism:**
- The only hook is `hooks/hooks.json` → `SessionStart` (startup|clear|compact) → `run-hook.cmd session-start`, which injects the using-superpowers bootstrap.
- There is **no PreToolUse or Stop hook**; I grepped `hooks/` and `.claude-plugin/` and found none.
- So every rule below is **ADVISORY (prompt-only)**.

**The skills:**
- **verification-before-completion** (https://github.com/obra/superpowers/blob/main/skills/verification-before-completion/SKILL.md)
  - "NO COMPLETION CLAIMS WITHOUT FRESH VERIFICATION EVIDENCE".
  - The gate function: IDENTIFY the command that proves the claim → RUN it fresh and in full → READ the output and exit code → VERIFY → only then claim.
  - A table maps each claim to the evidence it requires:

    | Claim | Required evidence | Not enough |
    |---|---|---|
    | Tests pass | 0 failures in the output | |
    | Regression test works | the red-green cycle | |
    | Agent completed | the VCS diff | the agent's report |
    | Requirements met | a line-by-line checklist | tests passing |

  - Red flags include "should" and "probably" and expressing satisfaction before verifying.
- **test-driven-development** (`skills/test-driven-development/SKILL.md`)
  - "NO PRODUCTION CODE WITHOUT A FAILING TEST FIRST. Write code before the test? Delete it. Start over."
  - "Verify RED - Watch It Fail".
  - Exceptions only "with your human partner's permission".
- **systematic-debugging** (`skills/systematic-debugging/SKILL.md`)
  - "NO FIXES WITHOUT ROOT CAUSE INVESTIGATION FIRST".
  - Four phases.
  - **"If ≥ 3 [fixes failed]: STOP and question the architecture."**
- **Code review:** `skills/requesting-code-review/code-reviewer.md` and the subagent-driven-development flow.
  - Each task gets a fresh implementer subagent, then a task reviewer that returns **two verdicts**: spec compliance (✅/❌/⚠️) and code quality (Approved / Needs fixes). A final whole-branch review follows.
  - `task-reviewer-prompt.md`: "Do Not Trust the Report. Treat the implementer's report as unverified claims"; "a stated rationale never downgrades a finding's severity".
  - The reviewer does not re-run the suite unless it has a specific doubt.
  - "Evidence you cannot see is not evidence that doesn't exist".
  - The reviewer may not spawn sub-reviewers ("its verdict counts for nothing").
  - `references/cannot-verify.md`: "⚠️ Cannot verify from diff" items do not block the review, but the controller must resolve each one before marking the task complete. A confirmed gap enters the fix loop.
  - Subagent-driven development also logs "Ruling: <decision> — <why> — <cost if wrong>" for each decision instead of stopping to ask.
- `skills/finishing-a-development-branch/SKILL.md`: run the full suite; "If tests fail, report the failures and stop".
- `receiving-code-review`: verify feedback against the codebase; no "performative agreement".

**Gate states:** spec ✅/❌/⚠️; issues Critical / Important / Minor; "Ready to merge? Yes | No | With fixes". Waivers: only "your human partner's permission"; nothing is recorded.

**Who decides:** the LLM itself (self-discipline). Helper scripts (`scripts/review-package`, `task-brief`, `sdd-workspace`) assemble the reviewer's inputs deterministically but do not gate.

**Measured effect:** no quantitative study in the repo. `skills/writing-skills/SKILL.md` describes a TDD loop for *skills*: run pressure scenarios with subagents without the skill (the RED baseline), record the agent's rationalizations, then add counters. The scenarios are in `tests/systematic-debugging/pressure-scenarios/`.

**Distinctive ideas:**
1. A **claim → required-evidence table** ("Agent completed" needs a VCS diff, not the agent's report; "regression test works" needs revert-and-fail).
2. The reviewer's **"cannot verify from diff" bucket**, which must be resolved by the party with cross-task context.
3. **Pressure-testing the prompts**: baseline the rationalizations, then plug them. Plus the circuit breaker: 3 failed fixes → question the architecture.

---

## 4. nizos/tdd-guard

**Meta:** nizos/tdd-guard, about 2.4k stars, MIT, HEAD `ffb7026` (2026-11-03). The README says it "grew into [Probity]" (nizos/probity, 260 stars), which claims "more reliable validation and no test reporters". I did not read Probity's code; that claim is **UNCONFIRMED**.

**Mechanism:**
- `plugin/hooks/hooks.json` registers `PreToolUse` with matcher `Write|Edit|MultiEdit|TodoWrite` plus `UserPromptSubmit` and `SessionStart`, all calling `npx tdd-guard@latest`.
- Flow, from `src/hooks/processHookData.ts`:
  1. Ignore patterns → allow.
  2. SessionStart → clear transient data, seed the rules.
  3. The user prompt `tdd-guard on|off` toggles the guard (`src/hooks/userPromptHandler.ts`).
  4. Lint gate: if the last test run is green and lint has errors or warnings that the agent has not yet been told about, block once with a refactor message.
  5. **Deterministic fast path:** an edit to a test file that adds exactly one test (test definitions counted before and after) → allow with no LLM call.
  6. Otherwise `validator(context)`.
- `src/validation/validator.ts` sends the rules, the operation diff, the **last test output** (from per-framework reporters in `reporters/`: vitest, jest, pytest, phpunit, go, rust, rspec, minitest, …), the todos and the lint results to a model. The default client is the Claude Agent SDK; the default model is `claude-sonnet-4-6` per `docs/validation-model.md`.
- The model returns `{"decision": "block" | null, "reason"}` (`src/validation/prompts/response.ts`).
- What gets blocked (`src/validation/prompts/rules.ts`): adding several tests at once, over-implementation beyond what the failing test requires, and premature implementation (no failing test, or the test was not run). It defines a "clean Red": a test that cannot load or errors before its assertion allows only stubs or signature changes.

**Enforced or advisory:** **ENFORCED** through hook block decisions, with these caveats:
- The decision is an **LLM judgment** over the edit plus the *previous* test output. The prompt itself warns: "This test output is from PREVIOUS work … may be stale or from unrelated features."
- It is bypassable through shell edits. `docs/enforcement.md` recommends denying `Bash(echo|printf|sed|awk|perl:*)` and `Read(.claude/tdd-guard/**)`.
- The user can turn it off with a prompt.

**Failure modes and inconclusive evidence:**
- Fail-closed on infrastructure: no model response → `block('No response from model, try again')`; an exception → block.
- Fail-open on ambiguity: `null` means "follow TDD principles OR insufficient information to determine".
- A missing or stale reporter file reduces the LLM to guessing.
- The lint block fires once per lint state (`hasNotifiedAboutLintIssues`).
- **Gate states:** block / allow only. No waiver record; the bypass is a global on/off toggle.

**Measured effect:** none found.

**Distinctive ideas:**
1. **Enforcement at edit time** (PreToolUse), so test-first order is enforced on each step rather than audited at the end.
2. A **cheap deterministic fast path** ("+1 test in a test file") ahead of an LLM validator.
3. The explicit asymmetry: **fail-closed on validator errors, fail-open on insufficient information**, plus documented bypass hardening (deny shell writers, deny reads of the guard state).

---

## 5. Agent-as-a-Judge + DevAI

**Meta:** metauto-ai/agent-as-a-judge, about 851 stars, MIT, HEAD `43c2fa7` (2026-03-28). Paper: arXiv 2410.10934 (ICML 2025).

**What is verified:**
- **DevAI** (https://github.com/metauto-ai/agent-as-a-judge/blob/main/benchmark/devai/README.md) has 55 AI-dev tasks, **365 hierarchical requirements** and 125 optional preferences.
- Each requirement (`benchmark/devai/instances/*.json`) is `{requirement_id, prerequisites: [ids], criteria, category, satisfied: null}`. The requirements form a DAG.
- The paper reports Requirements Met in two forms: **(I) independent** and **(D) with dependencies** (a requirement counts only if its prerequisites are also met). Per the paper, the top systems met about 29% (D), or about 44% if prerequisites are ignored. Task solve rate was 1.81%.

**Judge mechanism** (https://github.com/metauto-ai/agent-as-a-judge/blob/main/agent_as_a_judge/agent.py):
- For each requirement, `judge_anything()` picks a workflow:
  - a `planning` mode (an LLM plans the actions),
  - "comprehensive (no planning)" = user_query, workspace, locate, read, search, history, trajectory,
  - "efficient" = workspace, locate, read, trajectory.
- `black_box` mode removes trajectory access.
- `check_requirement()` collects evidence (the workspace tree, files located by the LLM and read up to about 2k tokens each, embedding search, trajectory summaries), then `module/ask.py::check()` asks for `<SATISFIED>/<UNSATISFIED>`. Optional `majority_vote` N with a `critical_threshold` produces `satisfied_ratio` and `confidence = max(r, 1−r)`.
- **The judge does not execute the code.** No execution module exists. The human evaluators also "did not execute anything, instead just eyeballing the code" (paper appendix).

**Agreement measured** (paper, verified in the arXiv HTML):
- Three expert human evaluators, with large disagreement among them. About 58 human-hours of individual judging, then about 28.5 more hours of debate to reach a consensus.
- "Agent-as-a-Judge aligns more closely with the consensus of our human judges (90%) as compared to LLM-as-a-Judge (70%)", and more closely than individual humans align with the consensus.
- Cost: $30.58 and 118.43 min, which is 2.29% of the cost and 2.36% of the time of human judging. The README says it saves 97.72% of time and 97.64% of cost.
- The paper notes that judging is class-imbalanced (a baseline can score high alignment by saying "no"), so it also reports precision-recall curves.
- **Ablation:** the memory module "proved detrimental, as any errors in previous judgments could lead to a chain of errors". The planning module was "unstable". The best combination was ask + graph + read + locate + retrieve.

**Enforced or advisory:** not an SDLC gate. It is an offline evaluator that emits per-requirement JSON. No waivers or inconclusive state: the output is binary satisfied, optionally with a vote ratio.

**Distinctive ideas:**
1. **Dependency-aware requirement scoring**: a DAG with prerequisites, and a requirement only counts as met if its prerequisites are met.
2. **Calibrating the judge against a human *consensus***, not a single labeler, and reporting precision-recall because of class imbalance.
3. The evidence that **feeding a judge its own previous judgments compounds errors**.

---

## 6. MetaGPT and ChatDev

### MetaGPT

**Meta:** FoundationAgents/MetaGPT, about 71.6k stars, MIT, HEAD `11cdf46` (2026-01-21). Paper: arXiv 2308.00352.

**Mechanism:**
- `metagpt/roles/qa_engineer.py`: `QaEngineer` cycles WriteTest → RunCode → DebugError.
- `metagpt/actions/run_code.py` **executes** `python <test file>` in a subprocess with a 10 s timeout, then an **LLM** reads code, test, stdout and stderr and writes:
  - "PASS or FAIL",
  - who should fix it: "NoOne / Engineer / QaEngineer".
  That routing (`parse_recipient`) is an LLM decision about whether the code or the test is wrong.
- `test_round_allowed = 5`. After that it emits "Exceeding 5 rounds of tests, stop", and the workflow ends without any failing state.
- Code review (`metagpt/actions/write_code_review.py`) is an LLM `LGTM/LBTM` loop.

**On current `main`, QA is not wired at all.** In `metagpt/software_company.py` L44–62, the default team is TeamLeader, ProductManager, Architect, Engineer2 and DataAnalyst. The block `# if run_tests: company.hire([QaEngineer()])` is commented out, so the `--run-tests` CLI flag (L83) is accepted but has no effect in the default path. `Engineer2` has a free-form `Terminal:run_command` tool and no test gate.

**Measured effect** (paper): executable feedback added +4.2% (HumanEval) and +5.4% (MBPP) Pass@1, raised executability from 3.67 to 3.75, and cut human-revision cost from 2.25 to 0.83. The SOP and role structure is the paper's main claim.

**Enforced or advisory:** tests run, but results only feed the loop; **nothing gates**. No requirement-to-test traceability. No waivers.

### ChatDev

**Meta:** OpenBMB/ChatDev, about 34.9k stars, Apache-2.0, last push 2026-11-06. `main` is now "ChatDev 2.0 (DevAll)", a general multi-agent platform. The classic version is on branch `chatdev1.0` (HEAD `31fd994`, 2025-09-23).

**1.0 mechanism:**
- `CompanyConfig/Default/ChatChainConfig.json`: chain DemandAnalysis → LanguageChoose → Coding → CodeCompleteAll (≤ 10) → CodeReview (≤ 3: comment / modify) → **Test (≤ 3: TestErrorSummary / TestModification)** → EnvironmentDoc → Manual.
- "Testing" is `chatdev/chat_env.py::exist_bugs()` (https://github.com/OpenBMB/ChatDev/blob/chatdev1.0/chatdev/chat_env.py, about L107–155). It runs `python3 main.py`, sleeps 3 s, kills the process if still running, and reports bugs only if stderr contains "Traceback".
- From reading the code (not executed): `return_code = process.returncode` is read before `poll()`, so it is `None`. The exit code is effectively ignored. A non-zero exit without a traceback counts as success, and so does any program still running at 3 s (GUIs, servers).
- `composed_phase.py::Test.break_cycle` ends the loop when `exist_bugs_flag` is false; after 3 cycles the chain continues regardless. CodeReview ends when the LLM writes "<INFO> Finished".

**2.0 mechanism:** `yaml_instance/ChatDev_v1.yaml` has the LLM "Software Test Engineer" call a `uv_run` tool (with a timeout) and judge pass or fail itself, bounded by `loop_counter` nodes.

**Enforced or advisory:** loop control only. Executability is a proxy; there are no unit tests, no acceptance criteria, no gate. Measured effect: the ChatDev paper's numbers were **not checked** here.

**Distinctive idea from MetaGPT/ChatDev:** mostly anti-patterns worth naming in mini-ork docs:
- "test" = runs without a traceback for 3 s,
- iteration caps that silently fall through to "done",
- a test-routing decision (code wrong vs test wrong) made by an LLM,
- a CLI flag that no longer does anything.

The one positive idea is MetaGPT's explicit **attribution step** (is the code or the test at fault?), though it is decided by an LLM.

---

## 7. PR-Agent (Qodo, now The-PR-Agent/pr-agent)

**Meta:** `qodo-ai/pr-agent` now redirects to **The-PR-Agent/pr-agent**. About 16.9k stars, MIT ("Copyright (c) 2026 The PR Agent"), HEAD `e34269a` (2026-11-30), latest tag v0.51.0.

**Review and merge recommendation** (https://github.com/The-PR-Agent/pr-agent/blob/main/docs/docs/commands/review.md about L722–800; code in `pr_agent/algo/merge_verdict.py`):
- With `require_merge_recommendation`, the verdict is **computed from deterministic checks**:
  - CI passing on the reviewed head,
  - head current with its base,
  - human authors,
  - no sensitive paths or risky diff shapes (`deterministic_risk.py`: migrations, REVOKE/TRUNCATE, auth/secrets keywords, deleted files, custom regexes),
  - changed lines within a cap.
- "**The model can only make the verdict more cautious**": its `needs_review` / `changes_required` and `medium` / `high` risk act as vetoes only.
- "**If any deterministic check cannot be evaluated, the verdict fails closed.**" Each check function returns `passed=False, "status unavailable"`.
- The output lists `decided_by` (the failed checks plus vetoes).
- Status publishing: `changes_required` → a failing check run, which blocks **only if** `PR Agent - Review` is a required check in branch protection. `needs_review` → neutral (does not block).

**Gated auto-approval:**
- Host-only: repo config or a comment cannot turn it on.
- It approves the exact reviewed head SHA only when the verdict is `no_concerns_found` and the review covered the whole PR (not incremental, nothing ignored or truncated, no diff part failed).
- **Each run withdraws its prior approval at start**. A push, a base change or a reopen dismisses it. PR-Agent never merges.

**Ticket compliance** (`pr_agent/settings/pr_reviewer_prompts.toml` L92–97):
- The LLM restates the ticket's requirements and DoD/ACs, then sorts them into `fully_compliant_requirements`, `not_compliant_requirements` and **`requires_further_human_verification`** ("cannot be assessed through code review alone … e.g., browser testing, UI checks").
- `pr_agent/algo/utils.py` L655–677 derives a label deterministically from which lists are non-empty: Fully compliant / Partially compliant / Not compliant / **PR Code Verified** (code criteria met, but human checks remain).
- Ticket compliance does **not** feed the merge verdict. It is advisory display and labels.
- `pr_compliance_checklist.yaml` exists at the repo root, but no OSS code references it. The compliance tool is likely in commercial Qodo Merge (**UNCONFIRMED**).

**`/improve` self-reflection scoring:**
- **Removed in 0.51**: "Since 0.51, `/improve` runs `/review` … The old `pr_code_suggestions` scoring and reflection settings have been removed" (`docs/docs/core-abilities/self_reflection.md`).
- In v0.50.0 (https://github.com/The-PR-Agent/pr-agent/blob/v0.50.0/pr_agent/settings/code_suggestions/pr_code_suggestions_reflect_prompts.toml):
  - a second model call scored each suggestion 0–10 (0 = wrong; 8–10 only for critical bugs or security),
  - with caps: "verify/ensure" suggestions ≤ 7, error-handling ≤ 8,
  - then re-ranked and filtered by `suggestions_score_threshold` (default 1),
  - `score_on_reflection_failure = 7` was applied when reflection failed (configuration.toml L282–283 at v0.50.0).
- **CI artifact findings** (`require_artifact_findings`): up to five neutral facts, each with a quote checked against the artifact. "A quote that cannot be found in the artifact is marked."

**Who decides:** deterministic code for the merge verdict and approval; the LLM for findings, ticket buckets and (formerly) scores. No agreement or calibration measurement in the repo.

**Distinctive ideas:**
1. **Deterministic-first verdicts in which the model can only make the result more cautious**, and every unavailable check fails closed.
2. **An approval bound to the exact head SHA and withdrawn at the start of every run**, so a crashed or partial run leaves no approval behind. Host-only switches cannot be enabled from inside the reviewed repo.
3. A **third ticket bucket, "requires further human verification"**, rendered as its own state (PR Code Verified), plus checks that quotes actually occur in the artifact.

---

## 8. AgentCoder

**Meta:** huangd1999/AgentCoder, about 390 stars. **No LICENSE file** in the repo, although the README says MIT. Last commit `d8538d6` 2025-11-18. Paper: arXiv 2312.13010 (v3).

**Mechanism** (research harness, HumanEval and MBPP):
- `src/test_designer_humaneval.py::fetch_completion`: the test designer prompt contains **only the task prompt (signature and docstring), never the generated code**. It samples `times=10` test sets.
- `src/programmer_humaneval.py`: samples 5 completions per task from the task prompt. In the released code, no failure feedback goes into the programmer prompt; regeneration is resampling. The paper describes feedback, so the code and the paper may differ (**observed in code**).
- `src/test_executor_humaneval.py::test_agent_concurrency`:
  1. Runs each completion against each designer test set via CodeGeeX `check_correctness` (3 s timeout).
  2. Picks the completion that passes the most test sets.
  3. If `max_correct >= 3`, marks it final (`need_reproduce=False`); otherwise regenerates in the next epoch, for 5 epochs.
  The comment "test case accuracy is about 67%. So we choice 60% as the bar" does not match the threshold (3 of 10).
- The ground-truth tests are used only in `test_report()` to print scores, not for selection.

**Enforced or advisory:** execution decides selection, inside a benchmark harness. There is no SDLC gate, no requirement traceability beyond the docstring, and no inconclusive state (exceptions count as failures).

**Measured effect** (paper, verified in the arXiv HTML):
- GPT-4: 96.3% HumanEval and 91.8% MBPP pass@1.
- RQ6, one agent writing code then tests vs separate agents: pass@1 71.3 → 79.9 (HumanEval) and 79.4 → 89.9 (MBPP).
- Test accuracy: 61.0 → 87.8 and 51.8 → 89.9. Which backbone model produced these RQ6 numbers is **UNCONFIRMED** in my extract.
- The paper's stated reason: tests generated right after the code "can be biased and affected by the code, losing objectivity".

**Distinctive ideas:**
1. **Tests written blind to the code** (requirement only) by a separate agent, with a measured gain in test accuracy.
2. **Best-of-N candidate selection by the count of independent test sets passed**, with an acceptance threshold.

---

## 9. Ideas mini-ork may lack

Judged **only** from the mini-ork summary in the brief. "partly" means a related mechanism is described but not this specific property.

| # | Idea (source) | Evidence | mini-ork covers? | Note |
|---|---|---|---|---|
| 1 | **Waiver register kept separate from the verdict**: a waiver never changes the derived decision; named validity checks (fail-only, approver authority, expiry, remediation due date, owner, no security waivers); infra failures never waivable; `--waive` needs `--waive-until` (BMAD TEA) | `bmad-tea-trace/steps-c/step-05-gate-decision.md` §2b, `checklist.md` "Waiver Scenarios", `docs/reference/tea-test-review-cli.md` (`--waive`, `--waive-until`) | **no** | The summary says there is no general waiver-with-rationale concept; approvals exist only for high-risk merges |
| 2 | **4th state CONCERNS (pass with debt), plus evidence-strength caps**: non-re-runnable live evidence, synthetic or low-confidence oracles, and UNKNOWN NFR thresholds cap at CONCERNS, never PASS (TEA) | step-05 overlays; `nfr-status-definitions.md` | **partly** | UNVERIFIED and withhold-on-non-PROVEN cover "not proven"; no published "proven but with recorded debt" state |
| 3 | **Priority-weighted AC coverage thresholds** (P0 = 100% FULL, P1 target 90 / min 80, overall ≥ 80) (TEA) | `cli/lib/trace-command.js` L24, step-05 rules 1–5 | **partly** | One probe per AC exists (off by default); no priority tiers on ACs |
| 4 | **LLM classifies, code decides**: the CLI recomputes the gate from counts and rejects contradicting LLM output; the oracle ledger is frozen and inputs/revision re-checked after the agent exits (TEA) | `trace-command.js` L1445–1504; `tea-trace-cli.md` | **partly** | Level vector from execution artifacts, sealed repro test and tree-hash ledger cover most of this; re-validating LLM-produced *coverage matrices* is not described |
| 5 | **Control-plane guard**: a PR that edits its own reviewer skill/knowledge exits 2; "context raises findings, never waives"; a report claiming more evidence than supplied is rejected (TEA test-review) | `tea-test-review-cli.md` L18, L184–186 | **partly** | Protected paths and scope guards exist; whether gate/reviewer config is protected, and whether evidence claims are checked against what was supplied, is **unclear** |
| 6 | **Probability × impact risk score (1–9) → DOCUMENT/MONITOR/MITIGATE/BLOCK**, driving test depth and the gate (BMAD/TEA) | `probability-impact.md`; v4 `risk-profile.md` | **partly** | mini-ork's risk tiers are by path, for approvals; no per-change risk scoring that drives verification depth |
| 7 | **Blind claims check**: the author's narrative is read only after an independent trace and each claim is falsified (BMAD code-review) | `skills/method/bmad-code-review/references/claims-check.md` | **no** | Not described in the summary |
| 8 | **Requirement-quality "unit tests"** (measurability, ambiguity, gaps; ≥ 80% of items cite a spec section) before implementation (Spec Kit `/checklist`) | `templates/commands/checklist.md` | **partly** | Kickoff lint checks that sections exist (Goal / AC ids / …), not whether the criteria are measurable or unambiguous |
| 9 | **Cross-artifact coverage check** (every requirement has ≥ 1 task, every task maps to a requirement; constitution MUST violation = CRITICAL) (Spec Kit `/analyze`) | `templates/commands/analyze.md` | **no** | Nothing about a plan↔AC coverage check is described |
| 10 | **Justified-exception table** (violation / why needed / simpler alternative rejected because) and a **dated clarification log** written into the spec (Spec Kit) | `templates/plan-template.md` L106–110; `clarify.md` | **no** | Related to #1 |
| 11 | **Human approve/reject gate steps** inside the workflow, which PAUSE when non-TTY and resume with a verdict input (Spec Kit workflows) | `workflows/speckit/workflow.yml`; `workflows/step/gate/__init__.py` | **partly** | Human approvals exist for high-risk merges only |
| 12 | **Claim → required-evidence table** ("agent completed" needs a VCS diff; "regression test works" needs revert-and-fail) (superpowers) | `skills/verification-before-completion/SKILL.md` | **yes** | mini-ork enforces this through execution (fail-to-pass replay, level vector), which is stronger than superpowers' prompt-only rule |
| 13 | **Reviewer "cannot verify from diff" bucket** that the cross-task controller must resolve (superpowers) | `subagent-driven-development/references/cannot-verify.md` | **partly** | UNVERIFIED/abstention covers the verdict; routing these items to a specific resolver is not described |
| 14 | **Pressure-testing prompts/skills** (record the baseline rationalizations without the rule, then add counters) (superpowers) | `skills/writing-skills/SKILL.md`; `tests/systematic-debugging/pressure-scenarios/` | **partly** | Gate-hackability fuzzing covers gates; prompt-compliance pressure tests are not described |
| 15 | **"3 failed fixes → stop and question the architecture"** circuit breaker (superpowers) | `skills/systematic-debugging/SKILL.md` | **unclear** | Not in the summary |
| 16 | **Edit-time enforcement through a PreToolUse hook**, with a deterministic fast path; fail-closed on validator error, fail-open on insufficient info (tdd-guard) | `plugin/hooks/hooks.json`, `src/hooks/processHookData.ts`, `src/validation/validator.ts` | **partly** | Test-first order is enforced after the fact by the sealed repro test that must fail on base; per-edit blocking is not described |
| 17 | **Hierarchical requirement DAG with dependency-aware scoring** (a requirement counts only if its prerequisites are met) (DevAI) | `benchmark/devai/instances/*.json` (`prerequisites`); paper Table 2 (I) vs (D) | **no** | ACs appear flat in the summary |
| 18 | **Judge calibrated against a human *consensus*, with precision-recall because of class imbalance**; per-requirement vote ratio and confidence (Agent-as-a-Judge) | arXiv 2410.10934; `agent_as_a_judge/module/ask.py` | **partly** | Judge validity is measured against *execution*; human-consensus calibration and imbalance-aware metrics are not described |
| 19 | **Judge memory of earlier verdicts compounds errors** (negative result) (Agent-as-a-Judge) | paper ablation | **unclear** | Worth checking whether mini-ork reviewers see earlier verdicts |
| 20 | **Deterministic-first verdict; the model can only make it more cautious; unavailable checks fail closed; `decided_by` listed** (PR-Agent) | `docs/docs/commands/review.md`; `pr_agent/algo/merge_verdict.py` | **yes** | Matches "LLM reviewers may veto but never approve" and "abstention never counts as pass" |
| 21 | **Approval bound to the exact head SHA, withdrawn at the start of every run, dismissed on push; host-only switches the repo cannot flip** (PR-Agent) | `review.md` "Gated auto-approval" | **partly** | The evidence ledger binds verdicts to a git tree hash; withdraw-at-start and host-only config are not described |
| 22 | **Third ticket bucket "requires further human verification"**, rendered as its own state (PR-Agent) | `pr_reviewer_prompts.toml` L92–97; `pr_agent/algo/utils.py` L655–677 | **partly** | UNVERIFIED exists; tagging which ACs need *human* (non-executable) verification is not described |
| 23 | **Quotes checked to actually occur in the cited artifact** (PR-Agent CI-artifact findings) | `review.md` (`require_artifact_findings`) | **unclear** | Not in the summary |
| 24 | **Tests designed blind to the code by a separate agent**, with a measured test-accuracy gain (AgentCoder) | `src/test_designer_humaneval.py`; arXiv 2312.13010 RQ6 | **yes** | The independent reproduction test from the kickoff, by a different model family, sealed before implementation |
| 25 | **Best-of-N candidate selection by count of independent test sets passed**, with a threshold (AgentCoder) | `src/test_executor_humaneval.py` | **no** | The summary describes verifying one candidate, not selecting among several |
| 26 | **Executable-feedback attribution (is the code or the test wrong?)** (MetaGPT) | `metagpt/actions/run_code.py` prompt | **unclear** | In MetaGPT an LLM decides this; mini-ork's sealed test implies "the test is fixed", but the summary does not say |

### Anti-patterns observed (useful as negative examples)
- An iteration cap that falls through to "done" without a failing state: MetaGPT QA ("Exceeding 5 rounds of tests, stop"), ChatDev Test (≤ 3 cycles).
- An executability proxy as "test": ChatDev 1.0 runs `main.py` for 3 s and greps for "Traceback"; the exit code is effectively ignored.
- A feature flag that silently no longer does anything: MetaGPT `--run-tests` (the QaEngineer hire is commented out).
- Rules written as "deterministic" pseudo-code inside prompts, which the LLM may not follow: BMAD v4 gate rules, and the TEA skill run without its CLI.
- Prompt-level "mandatory hooks" the agent must remember to run: Spec Kit extension hooks.
- A trace gate whose PASS means tests are *mapped*, not *passing*: TEA trace never runs tests; execution is left to CI.
