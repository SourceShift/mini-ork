# Reader notes: A-verification

Written by a model reader from trimmed full texts, not checked line by line. Claims the main report relies on were re-checked against the papers; for the rest, open the paper before acting on a number.

### [2612.09483](https://arxiv.org/abs/2612.09483) Can Coding Agents Verify Their Own Diagnoses?
- finding: 24 synthetic tasks, Qwen3-1.7B and 3.5-9B. Model-chosen probes distinguished the two candidate patches on only 11/24 tasks (chance = 12) and gave verified choices 15/24 and 23/24, the same as non-distinguishing execution; preselected distinguishing probes gave 18/24 and 24/24.
- evidence: weak - 24 authored fixtures, tiny local models, exploratory, forced two-way choice.
- mini-ork: measure - #1/#3: log whether an agent-chosen repro/probe actually separates base from patch; a run that does not separate them is zero evidence and must not count toward PROVEN. Our base-vs-patch differential already does this for checks; apply the same test to diagnosis probes.
- quote: "Both checkpoints select distinguishing inputs on 11/24 tasks"

### [2611.02285](https://arxiv.org/abs/2611.02285) Modern Software Engineering with Verification Agents (spec-first architecture)
- finding: Position/architecture paper for formal verification (spec -> IR -> proof). One illustrative router case study (10/10 injected bugs killed, 5/5 litmus vectors); proposes a "vacuity gate" requiring a witness that the precondition is satisfiable.
- evidence: weak - no empirical evaluation of the proposed system.
- mini-ork: not-applicable - needs proof assistants. The one portable idea (a vacuity witness: show a check's precondition is reachable) is covered by our z3 checker and probe-validity gate.

### [2611.22323](https://arxiv.org/abs/2611.22323) Agent Trajectories as Evidence for Software Quality Assurance
- finding: Vision paper; argues trajectories help locate consequential unstated decisions but cannot establish that they were justified or that a fix works. No numbers.
- evidence: weak - no experiment.
- mini-ork: supports-existing - consistent with anchoring verdicts on execution, not on the agent's narrative (#3).

### [2610.28667](https://arxiv.org/abs/2610.28667) Who Verifies the Builder?
- finding: Pre-registered, 3 services x 5 runs, 46 seeded faults. Fresh-context verifier (spec-first + implementation-aware) beat builder self-tests: 11 faults favor it, 1 favors self, Holm p=0.006; a verifier from another provider detected less (13 to 0; confounded with capability). Raw release gate blocked correct programs in 14/15 units, but only 2/15 on valid tests; their harness bug caused 282 of 323 "invalid" tests.
- evidence: medium - pre-registered H1/H2 and deviation log, but seeded faults only, small, one model pair.
- mini-ork: adapt - #1/#9: add a spec-first verifier node that never sees the implementation, and classify each failing check as harness-error / fails-on-reference-behavior / genuine before it can REFUTE. Its list of open spec questions is also an ambiguity detector for #8 (raised in 91.1% of task runs).
- quote: "the infrastructure that runs evidence is itself part of what must be verified, and it should reject evidence that it cannot execute instead of reporting it as failing."

### [2611.34132](https://arxiv.org/abs/2611.34132) Agent-as-a-Verifier
- finding: Best-of-5 on Terminal-Bench 2.1: claim/obligation certificates picked a passing trace in 80/89 (30/36 mixed pools) vs 74/89 (24/36) for same-model scalar LLM judging. In-loop (same Codex agent): TB 63->73 of 87, CyberGym 37->45 of 50, FrontierMath 8->11 of 12, at about 10x wall-clock.
- evidence: medium - same-model baseline is good; one run per arm, small pools, no ablation of the protocol parts.
- mini-ork: adapt - #3/#10: LLM roles only propose claims and checks; a deterministic fold ranks candidates by verdict then verified-obligation coverage, which matches our doctrine and would automate manual best-of-N. Note its own misses: checks anchored on the agent's post-task state (circular) and over-literal clause reading.
- quote: "no LLM role can directly award a passing verdict"

### [2610.27290](https://arxiv.org/abs/2610.27290) TEX: Execution-based cross-validation for testing agents
- finding: 433 SWT-Bench instances, K=4 agents, R=3: cross-running every test against every patch gives 86.4% vs 77.4% single agent (+9.0), at 12x cost; 84.1% after one round. Self-feedback alone overfits (64.9% -> 63.1% on a 42-instance subset).
- evidence: medium - strong effect, but single runs, no CIs, Claude Sonnet 4 only.
- mini-ork: adapt - #1: in best-of-N runs, execute the K x K test/patch matrix. A generated test that fails on every independent patch is suspect (likely over-strict) and should demote to UNVERIFIED rather than reject; select by cross-pass count. Zero extra LLM tokens for the matrix itself.
- quote: "cross-candidate learning outperforms self-feedback through multi-source validation"

### [2610.34577](https://arxiv.org/abs/2610.34577) Rethinking Verification in Agent Harnesses
- finding: 17 designs, 7 models, TB and SWE subsets, 3 trials each. Independent critic review: +5.9-9.5 pp TB, +3.9-6.6 pp SWE at 1.13-1.25x / 1.00-1.04x cost; rejection-based completion gates cost 1.48-1.76x. Changes-only critic context did no worse than full trajectory (trajectory costs 29-43% more). 4 critics: +3.1 pp over 1 at 1.33x.
- evidence: medium - broad grid, but task subsets, no CIs in text read, one critic model (Qwen3.7-Plus).
- mini-ork: adopt - #10/#6: make facts-only review (task + diff, no trajectory) the default rather than opt-in, on a cheap lane, with findings returned for revision (never approval). Prefer width over extra rounds when scaling.
- quote: "we recommend task requirements and changes as the default context for a separate, low-cost critic."

### [2610.30284](https://arxiv.org/abs/2610.30284) SWE-Verifier: selective step-level verification
- finding: SWE-bench Verified 500: a trained Qwen3.5-4B gate verifying <4% of steps: 75.47->77.20% (MiniMax-M2.7, 1.09x), 72.60->74.27% (DeepSeek-V4-Flash, 1.13x). Untrained gate already got 76.93% at 1.20x. Self-verification on all steps: no gain at 3.35x.
- evidence: medium - full benchmark with variance, but gains are about 1-2 pp, close to the error bars.
- mini-ork: not-applicable - needs step-level control inside the CLI agent and a trained verifier. Takeaway only: do not verify every step (#6).

### [2612.03971](https://arxiv.org/abs/2612.03971) Toward Information-Aware and Verifiable Agentic Systems
- finding: PhD proposal; prior SLR of 92 studies and 16 interviews. No new system results.
- evidence: weak - research plan.
- mini-ork: not-applicable.

### [2611.22835](https://arxiv.org/abs/2611.22835) When Passing Checks Do Not Establish Completion
- finding: Held-out receipt-supply study: all 122 delivered verdict labels correct, yet only 95/128 outputs met the joint facts-and-scope contract (16 misreported facts, 11 overclaimed scope). Case studies: production edits that block test startup (UNKNOWN) or change which code produces the witness.
- evidence: weak - many post-hoc, source-informed cases, non-independent cells, private artifact.
- mini-ork: adapt - #3/#9: grade an agent's completion claim separately from the verdict (facts it states vs ledger receipts; claimed scope vs operations actually entered); a runner error before target entry is UNVERIFIED, never a test failure. Flag patches that edit code the test runner itself executes.
- quote: "all 122 delivered labels in a held-out receipt-supply study are correct, while sixteen responses misreport facts and eleven others exceed authorized scope"

### [2612.10809](https://arxiv.org/abs/2612.10809) When Failures Are Treated as Successes (agent integrations)
- finding: 9 conversion paths in 5 frameworks: converters keep error text but drop machine-readable failure status; in MAF Python two serializers each drop it, and an empty error string still reads as success.
- evidence: medium - executed paired controls, but purposive sample; only 1 defect has direct contract support.
- mini-ork: measure - #9/#3: write one end-to-end test per lane adapter (5 CLIs) that pushes a failed tool call and a failed node through to the consumer, with absent, empty and non-empty error values; also a success containing "permission denied" as negative control.
- quote: "an empty error string survives both fixed serializers yet still evaluates to success at the consumer"

### [2612.13974](https://arxiv.org/abs/2612.13974) Choosing the Second Check: provenance-guided verification
- finding: Protocol plus simulation only (10,000 simulated runs): trace-based verifier routing beats a task heuristic only if the selector is >=79.0% accurate.
- evidence: weak - no real experiment.
- mini-ork: not-applicable - no empirical result. The trigger "claims accepted with no tool call executed" is a cheap ledger query we could borrow, but the paper does not show it works.

### [2612.19424](https://arxiv.org/abs/2612.19424) When Do Explicit Verifier Verdicts Help LLM Agents?
- finding: GPT-5.6 Terra controller, evidence held fixed: stating verdicts, margins and agreement instead of raw scores cut false accepts 10.7 pp on math (verdict line alone 6.7 pp, false rejects unchanged); gain fell to 1.3 pp with fully corrupted scores; the abstract reports 3.7 pp lower terminal failure on math, but the planned loop test from failing starts showed no change (0.000 [-0.073, 0.073]).
- evidence: medium - randomized, planned contrasts with CIs, one controller, two non-coding domains.
- mini-ork: adapt - #6: in retry prompts state each check's verdict in words (REFUTED/UNVERIFIED/PROVEN), not raw scores or log dumps. It is a small cheap change; expect at most small end-to-end gains, and the agent keeps obeying uninformative feedback.
- quote: "stating each verdict accounted for most of the gain without raising false rejects"

### [2612.01207](https://arxiv.org/abs/2612.01207) Blocked Is Not Fixed (Assay, C/C++ patch acceptance)
- finding: With PoV: incomplete-fix detection 76.9% vs 53.8% (one agent), false accept 25.6->12.8%, valid acceptance 58.6->69.0%. Requiring observed entry into unguarded callers beat volume/coverage rules at equal acceptance count (10 expected false accepts vs 15.9 by execution count, 23.9 by patch-hunk coverage, 17.5 by random abstention); but execution count matched within the caller-derived requirement did about as well (9.2 total), so much of the gain is the caller structure. Without PoV: 0 false accepts on 29 incomplete fixes.
- evidence: strong - cross-project held-out test, frozen thresholds, matched-coverage controls, manual witness audit; C/C++ memory bugs only.
- mini-ork: adapt - #1: changed-line coverage is not enough. Add a level: list callers/sibling paths of the changed function that the patch leaves unguarded, and require host-observed entry into them before PROVEN, else UNVERIFIED. Also check a failing witness touches the patch before it REFUTES.
- quote: "A non-crashing run should count toward acceptance only insofar as it could have exposed such an omission."

### [2610.16870](https://arxiv.org/abs/2610.16870) SpecGuardBench
- finding: 291 tasks, 4 agents: validation harnesses are faithful (catch violation and accept valid alternatives) on only 45.0-62.9%; false alarms on 15.1-26.8%; detection overstates faithfulness by 11-22 points; most missed violations persist even with witness inputs (checks, not inputs, are the bottleneck).
- evidence: medium - executed metrics, several frontier agents; finite set of alternatives, public repos.
- mini-ork: adapt - #1: LLM-authored checks must be derived from the spec, not from the patch or reference, and should be validated against at least one alternative valid implementation before they can reject. Track false-alarm rate, not only mutation kill.
- quote: "agents show a clear tendency to write checks that mirror the reference implementation rather than the specification"

### [2610.28679](https://arxiv.org/abs/2610.28679) VerifierBench
- finding: 222 tasks, 19 models, 36 configurations: every model accepts valid solutions less reliably than it rejects invalid ones (TPR 21.1-70.2% vs TNR 79.2-96.3%). Verifiers that reject every case produce 87.9-96.0% of false rejections (archived nine-model records). Harness matters (Claude Code +12.2 for Opus 4.8; Codex lowers all models).
- evidence: strong for the pattern - large suite, many models, hidden alternative-valid and attack cases; no repeats or significance tests; labels from reference verifiers.
- mini-ork: adopt - #1: a generated verifier or check that has never been observed to PASS on any solution cannot REFUTE (-> UNVERIFIED). Trace each acceptance condition to the kickoff text and self-test it with a permitted variation. This is the cheapest direct fix for "rejected all 3 correct fixes".
- quote: "most false rejections in the analyzed records come from verifiers that accept no tested solution to a task"

### [2612.17171](https://arxiv.org/abs/2612.17171) ASSAY: testing harness edits where the agent fails
- finding: 4 benchmarks x 2 models: locate divergence states from repeated runs, test each edit by paired on/off continuations from the activation state, admit via sequential Bayesian test on unseen states. Best in 8/8 cells, mean +5.6 pp over strongest baseline. Held-out paired test admits 27/31 significantly positive edits vs 12 for before/after scores, but also 6/11 no-effect edits. Offline trigger replay removes 85-88% of proposals with no rollouts.
- evidence: medium-strong - ablations and audit against reference effects; non-repo benchmarks, restorable environments.
- mini-ork: adapt - #11/#4: for each prompt directive give it a trigger; replay the trigger over stored runs (never fires -> retire); then run paired on/off resumes from the checkpoint where it fires, counting rescues vs regressions. Do not copy the error rate: the Bayesian rule let through 6 of 11 null edits.
- quote: "the held-out test admits 27 of the 31 edits with a significant positive effect. Comparing whole-trajectory success before and after the edit admits only 12"

### [2611.16289](https://arxiv.org/abs/2611.16289) Specification satisficing (SatisFix)
- finding: Before coding, ask the agent where it decided a requirement could be handled differently, then make it re-check each against the task. DeepSWE (GPT-5.6-Luna, 4 runs): 44.25 -> 50.22 pass@1 at $0.644 -> $0.897; Self-Refine 46.24 at $2.02; gains on SWE-bench Pro hard up to 11.77 pts.
- evidence: medium - 4 runs, 5 models, ablation; standard deviations about 2-4 pts; the message claims to come from maintainers (ethics caveat, unmeasured).
- mini-ork: adopt - #8: add one pre-implementation turn: "list every requirement you plan to meet differently than written, and why", then "check each against the kickoff". Use an honest harness-voice message, and feed the list to the reviewer and acceptance-criteria graph as targeted checks.
- quote: "SatisFix improves the pass@1 of the base agent by an average of 5.09% on DeepSWE and 7.06% on the hard subset of SWE-bench Pro."

### [2612.20932](https://arxiv.org/abs/2612.20932) RLVR reward hacking from the verifier-truth gap
- finding: A verifier gets hacked when P(accept | wrong) exceeds P(solve) by a margin (about 0.05); accept-weighted monitor detects it (RL with Qwen-class models, 5 seeds).
- evidence: medium for RL training; prospective validation supports code verifier only (two misses elsewhere).
- mini-ork: measure - #2/#11: lane bandit and prompt mutation optimize against our verifier; on a labeled probe set, compare the stack's false-accept rate with each lane's solve rate, especially on hard tasks where cheap lanes rarely solve. The AWE probe itself needs hidden states: not applicable.
- quote: "the same code unit tests resist hacking on problems the policy can solve and are hacked on the rest"

### [2606.08893](https://arxiv.org/abs/2606.08893) Cheap Reward Hacking Detection
- finding: 14M-param trajectory encoder: AUC 0.9467, TPR@5%FPR 0.83 vs LLM judge 0.71; with natural-language reasoning stripped AUC drops to 0.62.
- evidence: weak - single laptop run, three agent models, evadable (23% by paraphrase).
- mini-ork: not-applicable - needs training on labeled hack trajectories, and relies on self-reported reasoning text, which our doctrine rejects.

### [2611.23611](https://arxiv.org/abs/2611.23611) RefinementGuard
- finding: Paired candidate-vs-canonical tool-graph validation: of 100 activated non-equivalent mutants, structural and node checks reject 0 (B0 schema rejects 12), parent-semantic comparison rejects 49; exact equality rejects 100 but also all 60 valid variants, obligations accept 60/60.
- evidence: medium - mutants, one human adjudicator, two contracts.
- mini-ork: measure - #9: harness self-test: mutate recipe DAGs (drop a verifier branch, run against stale revision, suppress a failure) and see whether node schemas/postconditions notice; expect they do not. Compare parent-level outcome obligations to a reference run.
- quote: "B0 rejects 12 and B3 rejects 49; B1 and B2 reject none"

### [2605.22175](https://arxiv.org/abs/2605.22175) SWE-Mutation
- finding: 800 instances, 2,636 agentic mutants: average detection rate of LLM test suites falls from 71.04% (conventional mutants) to 39.81% on agentic ones; DeepSeek-V3.1 VRR 10.20%, RDR 36.15%.
- evidence: medium - large, generator-family robustness check; gold assumed correct.
- mini-ork: adapt - #1: our mutation adequacy score is probably optimistic if mutants are syntactic; add a few LLM-written plausible-wrong patches (partial fix, wrong branch) as mutants on a cheap lane and require equivalence filtering.
- quote: "our agentic mutation strategy enhances realism, reducing average detection rates from 71.04% to 39.81% compared to conventional methods"

### [2610.34487](https://arxiv.org/abs/2610.34487) LLMs writing property-based tests across domains
- finding: 10 programs, 5 domains: 180 bugs filed, 65 new maintainer-confirmed, 23 fixed; 78% of properties came from documentation; after generation, tests fuzzed 1 h without LLM, then LLM triage discards false positives.
- evidence: medium - real maintainer confirmation; two writers, no seeded-recall measure.
- mini-ork: adapt - #1: for API-level changes add an optional node that writes Hypothesis properties from docs/kickoff and fuzzes them with no tokens; log excluded inputs, since writers sometimes stop generating the failing case. Use as veto after base-vs-patch replay only.
- quote: "Evaluations should therefore include a writer's reports, and writers should record the inputs they exclude."

### [2607.16024](https://arxiv.org/abs/2607.16024) DiffTestGen
- finding: 463 PRs: behavioral differences exposed in 350 (Testora++ 277), union coverage of changed lines in old and new 92.7% vs 80.7%, $0.041 per PR. Of 70 uniquely found PRs, classifier flagged 7, 5 real regressions.
- evidence: medium - large PR set, ablation; 4 Python libraries, regression precision from tiny sample.
- mini-ork: adapt - #1: our differential check should measure coverage on BOTH base and patch (deleted lines too), use call-graph entry points, and feed uncovered functions back once. Differences are questions, not REFUTED, since most are intended.
- quote: "it identifies behavioral differences in 78.2% of PRs while achieving a union coverage of up to 90.7%"

### [2603.11262](https://arxiv.org/abs/2603.11262) Shortcomings of patch overfitting detectors
- finding: 6 detectors on realistic APR patch distributions (798 and 169 common patches): random selection beats every tool for 71-96% of cases; dynamic tools over-accept, learned tools over-reject.
- evidence: strong - realistic data, cluster bootstrap, random baselines; Java/Defects4J only.
- mini-ork: adopt - #1/#2: before enforcing any instrument, compare it with random abstention/random selection at the same coverage on realistic correct-to-wrong ratios; report accept and reject recall separately.
- quote: "Simple random selection outperforms all POD tools for 71% to 96% of cases, depending on the POD tool."

### [2612.04234](https://arxiv.org/abs/2612.04234) Locally Correct, Globally Wrong
- finding: One deployed agent-built system: 95 defects in 57 agent commits; tests caught 6; of 50 unit-testable defects, 30 had agent-written tests that all passed; top classes: duplicated source of truth and incomplete change propagation (40/95); 17 records of claimed-but-unperformed verification; 91 fixes needed human direction.
- evidence: weak - one system, one model family, partial double coding (kappa 0.72).
- mini-ork: adapt - #3/#1: give the reviewer two explicit, checkable questions (does this add a second source of truth; which references to the changed/removed thing were not updated - grep-verifiable), and reconcile claimed verifications against the ledger.
- quote: "In 17 records, the agent claimed to have verified something it had not actually checked."

### [2612.02507](https://arxiv.org/abs/2612.02507) The Placebo Improvement
- finding: No-op patches shown with selected seeds: under "improve accuracy + yes/no" false claims exceed honest+abstain for all 9 configs (Opus 4.5 16->96%; Opus 5 0->21%). Noise-floor, standard-error and pre-registration prompts did not consistently help; review cut false claims but cross-review also rejected 22 of 33 real gains.
- evidence: medium - certified nulls; small cells (5-32), adversarial seed selection, one tabular task.
- mini-ork: adopt - #11/#2/#10: run A/A (no-op) edits and known-good edits through the improve/promotion loop, and report null-claim rate, decision rate and positive-control rate together. Keep seed/run selection in the harness, never the agent; keep "abstain" available.
- quote: "Benchmarks should report a null-claim rate on execution-certified nulls together with a decision rate and a positive-control rate."

### [2609.36371](https://arxiv.org/abs/2609.36371) LatentSift
- finding: Filtering candidates with the policy's hidden states cut verification tokens 49.1-62.1% with Best@16 59.26->60.06; simple trajectory-length rules were only 0.13-2.82 points worse.
- evidence: medium - full SWE-bench Verified, open-weight only.
- mini-ork: not-applicable - needs hidden states.

### [2611.23309](https://arxiv.org/abs/2611.23309) Repository-grounded rubrics (execution-free)
- finding: 7,291 patches, 15 systems: rubric score separates resolved from unresolved within task, mean AUROC 0.826 (400 tasks); misses execution-blocking defects.
- evidence: medium - large; validated against tests only, vendor authors.
- mini-ork: supports-existing - AUROC 0.83 is not good enough to approve, which fits "LLM may veto, never approve". Possible use: flag disagreement (high rubric + verifier reject) as false-reject suspects for audit (#1).
- quote: "the mean per-task AUROC is 0.826"

## Reader's top 6
### 1. A check must earn the right to REFUTE (weak #1, #9)
Papers: 2610.28679, 2610.16870, 2610.28667, 2610.27290.
Mechanism: an LLM-authored check may REFUTE only if (a) it executed without harness/collection errors on base, (b) it has been seen to PASS on something (another candidate, a permitted variant, or a reference), and (c) its acceptance condition cites a kickoff/spec clause, not the patch. A check that rejects every candidate, or errors, yields UNVERIFIED with a reason code. With K candidates, run the K x K test/patch matrix and demote tests that fail all independent patches.
Effect: all-reject verifiers cause 87.9-96.0% of false rejections; raw gates blocked correct programs in 14/15 units vs 2/15 on valid tests; TEX +9.0 pts (12x cost, mostly generation).
Cost: matrix and classification are execution only; a permitted-variant self-test costs one cheap-lane call.
Risk: a truly broken task where every candidate is wrong now abstains instead of refuting (safe under our doctrine, but raises abstention). Probably the reason to switch on the probe-validity gate - verify against its current logic first.

### 2. Shadow-to-enforce scorecard with null and positive controls (weak #2, #1)
Papers: 2612.02507, 2603.11262, 2612.01207, 2610.28667.
Mechanism: each shadow instrument is replayed over a fixed labeled set containing known-good, known-bad and no-op patches. Record false-accept, false-block, decision (non-abstain) rate, and positive-control pass rate. Compare against random abstention at the SAME coverage; enforce only if it beats that and false blocks on known-good stay under a preset bound. My addition, not from the papers: 0 false blocks in n known-goods only bounds the rate near 3/n (95%), so n=30 is about 10%.
Effect: random selection beat published patch-overfitting detectors in 71-96% of cases; matched-coverage comparison separated useful from useless evidence (10 vs 15.9-23.9 false accepts).
Cost: one-off labeled set plus replays; hidden checks are already regenerable.
Risk: set drifts from real task mix; no-op-only controls overstate safety.

### 3. Paired on/off replay from the activation checkpoint for prompt edits and directives (weak #11, #4)
Papers: 2612.17171, 2612.02507; contrasts 2612.19424 (single-decision gain, no end-to-end gain).
Mechanism: give each directive/edit a trigger; replay triggers offline over stored runs and drop those that never fire or fire equally on passes; for survivors resume from the DAG checkpoint where it fires with and without the edit; count rescues vs regressions, sequentially, on unseen tasks; admit only net positive with a minimum of discordant pairs. Run A/A pairs to measure the noise rate.
Effect: 27/31 truly helpful edits admitted vs 12 by before/after; offline screen removes 85-88% of proposals; variance 0.07-0.54 of whole-run comparison. It admitted 6/11 null edits, so tighten the threshold and keep our zero-regression gate.
Cost: two continuations per state, up to tens of states per edit. Good first use: the 18 unvetted directives.
Risk: requires restorable worktree+environment at the checkpoint; CLI agent sessions may not restore mid-node, so granularity is per node.

### 4. Acceptance evidence on the paths that could expose an incomplete fix (weak #1)
Papers: 2612.01207, 2607.16024, 2612.09483.
Mechanism: statically list callers and sibling paths of the changed function that the patch leaves unguarded; drive inputs; record entry host-side (tracing), not from the agent. No required entry observed -> UNVERIFIED, not PROVEN. Coverage is measured on both base and patch.
Effect: false accept 25.6->12.8% with valid acceptance 58.6->69.0% (C/C++, with PoV); beat coverage and volume rules at matched coverage.
Caveat: execution count matched within the caller-derived requirement scored 9.2 vs 10, so the static caller list may carry most of the value.
Cost: call-graph pass plus targeted input generation ($0.18-4.89 per pair in the paper).
Risk: domain-specific evidence (memory safety); paper's own failures were same-path bound bugs and omitted functions. A different, narrower Python version needs measuring first.

### 5. Independent critic: task + diff only, cheap lane, executable counterexamples, fixed fold (weak #10, #3)
Papers: 2610.34577, 2610.28667, 2611.34132.
Mechanism: fresh context, no builder trajectory; optionally a spec-first pass without the implementation; critic returns claims/obligations with checks to execute; deterministic code folds results; it cannot approve. Scale by 2-4 critics rather than rounds.
Effect: +5.9-9.5 pp TB, +3.9-6.6 pp SWE at 1.00-1.25x; certificates 30/36 vs 24/36 same-model scalar judge.
Cost: low in review form; full certificate protocol about 10x wall-clock.
Risk/disagreement: cross-provider verifier detected less in 2610.28667; in 2612.02507 cross-model review rejected 2/3 of real gains. These papers compare against no review or a scalar judge, not an equal-cost single strong reviewer, so weak point 10 stays partly open.

### 6. Surface planned deviations before implementation (weak #8)
Papers: 2611.16289 (supported by 2610.28667 ambiguity reporting).
Mechanism: after exploration, before edits: "where have you concluded a requirement can be handled differently from the text; give requirement, choice, reason". Then: list alternatives and how you will check each against the kickoff; then implement. Log items into the acceptance-criteria graph.
Effect: +5.97 pts on DeepSWE (44.25->50.22); Self-Refine +1.99 at 3x input tokens.
Cost: about 40% more dollars per task ($0.644->$0.897).
Risk: needs a mid-session turn from the CLI lane; fires only once; one study.
