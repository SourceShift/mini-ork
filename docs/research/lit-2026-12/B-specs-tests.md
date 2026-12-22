# Reader notes: B-specs-tests

Written by a model reader from trimmed full texts, not checked line by line. Claims the main report relies on were re-checked against the papers; for the rest, open the paper before acting on a number.

### [2610.23241](https://arxiv.org/abs/2610.23241) Towards Agentic Proof Harness Engineering (NIER)
- finding: An agent built CBMC harnesses that exposed all 3 historical assertion bugs in curl/libuv; independent soundness and precision guards prevented 11 false-positive reports. Agents also looped, struggled with build configuration and tried to edit developer assertions.
- evidence: weak - 3 hand-picked bugs plus a toy example, no baseline, nondeterministic runs.
- mini-ork: supports-existing - Independent guards that check an LLM-built artifact, and forbidding edits to the specification, match "LLM proposes, execution decides". The guard idea (check that a stub/mock does not exclude real behaviour) has no direct counterpart needed for test-based verification.

### [2605.23772](https://arxiv.org/abs/2605.23772) Isomorphism Is Not Enough: An Agentic Audit of Verified Code Generation in Lean
- finding: Auditing all 161 Clever entries with 3 agent stacks found 80 arguably erroneous reference specs, 4 infeasible and 13 with other valid readings; end-to-end success under the benchmark's own scoring (at most 59/161) rises to 96.2% on sound premises. Isomorphism checking also accepted vacuous equivalences between unsatisfiable specs.
- evidence: medium-strong - 3 stacks, repeated prompts, kappa 0.73/0.81/0.55, benchmark authors accepted the reference findings; one benchmark, and validity of generated specs is the agents' own judgment.
- mini-ork: adopt - (#1, #5) When the verifier rejects, do not assume the patch is wrong: run an adjudicator whose job is to show with an executable counterexample whether patch, check, or kickoff is at fault; a "check defect" or "two valid readings" outcome becomes UNVERIFIED with that label, never PROVEN. Also reject checks whose precondition is unsatisfiable.
- quote: "80 reference specifications are arguably erroneous, 4 entries are infeasible because of their fixed components, and 13 more admit valid readings the reference does not share."

### [2604.00280](https://arxiv.org/abs/2604.00280) Spec-Harness: Assessing and Guiding LLM-Synthesized Formal Specifications Beyond Verifiability
- finding: Of 14,936 verifier-accepted JML specs, 22.7% had no postcondition and 5.6% came with changed code; only 35.6% were both correct and complete at 0.75. Feedback from separate correctness/completeness scores raised adequacy by 3-16 points for three agents, while GEPA prompt optimisation against the verifier did not beat the best hand-written prompt.
- evidence: medium-strong - 6 LLMs, two Java benchmarks, blind human check (the combined score matched human judgment on only 67/100), one run per task.
- mini-ork: adapt - (#1, #2) Score every LLM-proposed check on two separate axes: correctness (accepts known-good behaviour, a false-reject guard) and completeness (rejects mutated/wrong behaviour), with solver/timeout "unknown" counted against neither. The GEPA result is a warning to measure our prompt-mutation gain against the best hand-written prompt, not just the seed.
- quote: "Only 35.6% of the verified specifications reach PostCorr and PostComp ≥0.75, and 25.7% score 0 on every metric."

### [2612.01482](https://arxiv.org/abs/2612.01482) SpecBridge: Natural-Language Formalization Plans for Formal Specification Synthesis
- finding: A learned intermediate "formalization plan" plus prompt refinement on semantic, executable and Lean feedback raised CLEVER verification pass rate from 58.2% to 86.6% (161 tasks, 5-fold); transfer to VERINA (189) also improved. Learned prompts were still growing at round 5.
- evidence: medium - held-out folds and ablations, but alignment is LLM-judged, references may be flawed (see 2605.23772), no CIs reported in what I read.
- mini-ork: not-applicable - Lean spec synthesis. The general note that accumulated learned instructions grow without a length budget is relevant to our 18 directives but was not measured here.

### [2610.30059](https://arxiv.org/abs/2610.30059) Validating Autoformalized Specifications via Contrapuntal Languages
- finding: Having the model formalise intent in two structurally different languages and accepting only solver-proven equivalence raised the share of complete-and-sound accepted specs over the best baseline by 12.0% (HumanEval+) and 42.9% (LiveCodeBench); plurality voting amplified correlated errors (wrong class 8/30 beat the right one 5/30 in the example).
- evidence: medium - two benchmarks, two small/mid models (GPT-5.4 mini, Qwen3.6-Flash), rates are conditional on acceptance and correctness is relative to tests and mutants.
- mini-ork: measure - (#10) Same-prompt voting is weak evidence; diversity of representation (e.g. one lens writes examples, another writes an executable property, compared by running both on generated inputs) is testable as an alternative to our multi-lens panel. Never treat agreement as approval.
- quote: "our method increases the proportion of accepted specifications that are correct, i.e., complete and sound, by 12.0% on HumanEval+ and 42.9% on LiveCodeBench."

### [2605.26457](https://arxiv.org/abs/2605.26457) Verus-SpecGym: An Agentic Environment for Evaluating Specification Autoformalization
- finding: Best agent (gemini-3.1pro) wrote faithful Verus specs for 77.8% of tasks, other frontier 51.1-57.8%, open models 21.5-25.5%; adding adversarial (soundness) cases to the evaluation dropped pass@1 from 77% to 58% (gpt5.3-codex) and 59% to 51% (opus4.6).
- evidence: medium - six models, human-written hacks as negatives, $2.5/75 min budget; competitive-programming only.
- mini-ork: supports-existing - Positive-only examples overstate check quality, which is why hidden negatives and mutation adequacy matter; also a reminder (#8) that cheap/open lanes should not author the checks.
- quote: "pass@1 drops from 77% to 58% for gpt5.3-codex, 82% to 78% for gemini-3.1pro, and 59% to 51% for opus4.6."

### [2606.18619](https://arxiv.org/abs/2606.18619) Code-Augur: Agentic Vulnerability Detection via Specification Inference
- finding: When the agent deems code safe it must commit the supporting assumption as an assertion that a fuzzer then tries to break; this found 34-370% more bugs than Claude Code/Atlantis and 22 new ones, with 36-41% of Claude-backed findings coming from invariant trips. Cost per audit $45.41 vs $16.04 for Claude Code (Sonnet 4.6).
- evidence: medium - two benchmarks with PoVs, two models; the component split is attribution, not an ablation, and cost is about 3x.
- mini-ork: adapt - (#3, #1) Require implementer and reviewer to state each load-bearing "this is safe / unchanged / unreachable" claim as an executable assertion; the verifier runs tests and generated inputs with them on. A tripped assertion REFUTES the claim; a surviving one proves nothing.
- quote: "nearly half (36-41%) of all vulnerabilities discovered by Code-Augur with Claude were found via invariant trips."

### [2605.10005](https://arxiv.org/abs/2605.10005) Hybrid Mechanical and Agentic Specification Inference
- finding: On 26 Move targets, giving the agent a weakest-precondition tool left completeness about equal but cut cost on loop-free targets to 36-60%; a mid-tier model with the tool completed 97/104 cells at 46% of the cost of the frontier model without it (103). Two derived contracts verified yet let a mutant survive.
- evidence: medium-weak - 26 targets, 4 replicates, 6 mutants each, one model family.
- mini-ork: supports-existing - Mutants catch contracts that verify but are incomplete, and deterministic tools let cheaper lanes do more (#6). The method itself is Move-specific.

### [2611.37395](https://arxiv.org/abs/2611.37395) AutoSpec: Towards Verifiable Software Development via Automated Theorem Proving
- finding: Eight agents proving 159 Rust-to-Lean tasks ranged 2.5% to 73.0% (Claude Opus 5.5); case-agnostic library guidance solved 34 of 142 previously failed tasks for DeepSeek V4.1.
- evidence: medium - 159 tasks with a proof checker as oracle, single attempt per task, different harnesses per model.
- mini-ork: not-applicable - Theorem proving. The one transferable point (short, factual lookup guidance helps where the failure is finding library knowledge) is domain-specific.

### [2611.32973](https://arxiv.org/abs/2611.32973) SpecEngineeringBench: Coding Agents as Autonomous Specification Engineers
- finding: Given only a requirements document, 7 frontier agents wrote tests that passed on the fixed code (91.47%) with high change coverage (80.48%) but only 26.36% failed on the buggy code and passed on the fix; 67.44% of tests ran on both and detected nothing, often because they encoded existing outputs as assertions.
- evidence: strong-medium - 100 instances, 531 real defects, 7 models, deterministic fail-to-pass scoring; Python only, preprint.
- mini-ork: adopt - (#1, #3) A test an agent wrote counts as evidence only if it discriminates: it fails on base and passes on patch. Changed-line coverage must not be read as adequacy, and test authors should derive oracles from kickoff text before reading the implementation.
- quote: "Agents achieve high Head Pass Rates (91.47%) and Change-focused Coverage (80.48%), while the Fail-to-Pass Rate is 26.36%."

### [2610.11725](https://arxiv.org/abs/2610.11725) Implementing the Spec Growth Engine
- finding: Design description of a deterministic spec-code drift gate under an agent layer, demonstrated on a number-guessing game (43 tests); unsupervised runs still stopped for the human, and the engine's weak spots showed up as UNCHECKED/ASKING, never silent DONE. No comparative numbers.
- evidence: weak - one toy example, same model reviewing its own drafts, no baseline.
- mini-ork: supports-existing - Matches "no silent pass" and abstention. A per-module declared-dependency drift check is an idea for #8 but carries no measured effect.

### [2609.09671](https://arxiv.org/abs/2609.09671) Consort: Spec-First Agent Framework with Enforced TDD on Live Database Branches
- finding: Argues that rules an agent can ignore are not controls; tests are immutable and gates deterministic. The output-quality claim is stated as a pre-registered hypothesis, not tested.
- evidence: weak - analytic comparison by the framework's author, no experiment.
- mini-ork: supports-existing - Same position as our edit-time guard and hidden checks. No measured result to act on.

### [2612.32969](https://arxiv.org/abs/2612.32969) Generative Verified File Systems via Joint Code-and-Proof Generation (Gyres)
- finding: Co-generating Rust code and Verus proofs from a shared spec DSL verified all 171 functions, with 43-81% fewer tokens than generate-then-verify in the evolution phase and up to +32.6 points verification rate.
- evidence: medium-weak - one system (a file system), own DSL, author-run baseline, human spec review still required.
- mini-ork: not-applicable - Needs a DSL and Verus. "Make check requirements visible before code is written" is the only transferable idea and our acceptance graph already does it.

### [2603.25810](https://arxiv.org/abs/2603.25810) ExVerus: Verus Proof Repair via Counterexample Reasoning
- finding: Synthesising concrete counterexamples, validating them with the prover and using them to filter repair candidates beat iterative refinement and AutoVerus, at $0.04/task (4.25x cheaper, 4x faster), staying above 73% under obfuscation (baseline below 50%).
- evidence: medium - several Verus benchmarks and models; main success table trimmed from the digest and I did not extract it.
- mini-ork: supports-existing - A validated concrete failing input is better repair feedback than an error log (#6); we should hand retries the failing input from differential/metamorphic checks. Verus specifics do not transfer.

### [2612.04376](https://arxiv.org/abs/2612.04376) Verifier-Guided Repair of LLM-Generated TLA+ Specifications (NASA DDMR-26)
- finding: One repair attempt raised TLC executable pass from 20/100 to 88/100, but the generated configs omitted the invariants in 87 of 88 passing runs; re-checking gave 75/100, with 12 of 68 rescues violating the property. 12 of 17 registry skills never fired and no no-skill control exists.
- evidence: weak - one requirement, GPT-4o, order-dependent trials; honest self-audit.
- mini-ork: supports-existing - (#2, #4) Audit that the gate actually ran the property it claims (record which checks executed in the ledger; zero executed = UNVERIFIED). Skill gains cannot be attributed without a no-skill control arm.
- quote: "twelve EP rescues violate DDMR26, which the loop could not observe."

### [2610.30725](https://arxiv.org/abs/2610.30725) From Natural Language to Verified C (VeriGen-C)
- finding: Joint code/ACSL generation with routed repair raised verified, requirement-aligned success from 5.5/44.3/6.5% (one-shot) to 44.5/80.0/58.7%; a requirement-alignment filter (deterministic prescreen for shell-only contracts, then clause-by-clause LLM) agreed with an auditor on 290/298 accept/reject decisions.
- evidence: medium - three benchmarks, but one auditor, function-level tasks, one main model.
- mini-ork: adapt - (#1, #8) Before running a verification plan, reject deterministically any plan whose checks are only shape/safety (exit code, import, type) with no behavioural assertion, then have an LLM map each kickoff clause to a check and list uncovered ones; the LLM can only veto. We have plan coverage, so the addition is the shell-only prescreen.
- quote: "The auditor and checker agreed on 289/298 category labels (97.0%, κ=0.96)"

### [2607.18886](https://arxiv.org/abs/2607.18886) TraceDev: Traceability-Driven Multi-agent Requirement-to-Code
- finding: A requirement-design-code traceability graph with missing-edge feedback reached 53.63% success on eTour and 56.82% on SMOS, far above ChatDev/MetaGPT.
- evidence: weak - weak 2023-era baselines, mid models, tests LLM-generated from ground-truth code.
- mini-ork: supports-existing - Missing requirement-to-code links as feedback is what our acceptance-criteria graph and plan coverage do. The large relative gains are against weak baselines.

### [2603.26233](https://arxiv.org/abs/2603.26233) Ask or Assume? Uncertainty-Aware Clarification-Seeking in Coding Agents
- finding: On underspecified SWE-bench Verified, a separate agent that only decides "is something missing?" raised Claude Sonnet 4.5 from 54.8% (hidden spec) to 69.40%, level with full-spec, asking 3.06 questions per task.
- evidence: medium - 500 tasks, permutation tests, two models; answers come from a cooperative LLM user simulator and the underspecification is synthetic.
- mini-ork: measure - (#8) Unattended runs cannot ask, but a dedicated underspecification detector before implement could list the missing facts, answer them from repo evidence, and record the rest as assumptions that cap the verdict or park the run. The measured gain assumes answers exist, so measure before adopting.
- quote: "It achieves a 69.40% resolve rate, yielding a significant improvement over UA-Single (p<0.001)"

### [2605.17029](https://arxiv.org/abs/2605.17029) Task Abstention for LLMs in Code Generation (CodeRefuser)
- finding: Calibrating a refusal threshold with Learn-Then-Test gives a distribution-free bound on admitting tasks the model cannot solve; it beat the best competitor by 26.5 points abstention precision on average, and on MBPP refused 30% of tasks versus over 80% for perplexity at tolerance 0.2.
- evidence: medium - two small Python benchmarks, deterministic functions, guarantee assumes i.i.d. calibration data.
- mini-ork: adapt - (#2) Use the calibration principle, not the code clustering: turn a shadow instrument to enforcing only when an upper confidence bound on its false-reject rate, over labelled runs, is below a set tolerance; re-check when the task mix shifts.
- quote: "our method achieves 26.5% absolute improvement compared to the best existing competitor in terms of abstention precision."

### [2603.17973](https://arxiv.org/abs/2603.17973) TDAD: Test-Driven Agentic Development via Graph-Based Impact Analysis
- finding: A static code-to-test map file plus a 20-line instruction cut pass-to-pass failures 562 to 155 (test-level regression 6.08% to 1.82%) on 100 SWE-bench instances, while TDD instructions without the map raised it to 9.94%. Instance-level regression did not improve (30.2% vs 33.3%), and more patches were empty (26% vs 14%).
- evidence: medium-weak - small quantised local models, temperature 0, single runs, Phase 2 only 25 instances (resolve 24% to 32%).
- mini-ork: measure - (#1, #4, #9) Generate an impacted-test list from codegraph and give it to implementer and verifier, A/B against the current touched-files scoping; count instance-level regressions too. Also supports pruning procedural prompt directives.
- quote: "GraphRAG+TDD achieved a 72% reduction in P2P failures (562 → 155)"

### [2601.03556](https://arxiv.org/abs/2601.03556) Do Autonomous Agents Contribute Test Code? Tests in Agentic PRs
- finding: Across 33.5k agent PRs, test inclusion rose from 31% to 52%; test PRs are larger and slower to close with similar merge rates.
- evidence: medium for description, none for effect - observational, filename heuristics, no test quality.
- mini-ork: not-applicable - No intervention and no quality measure.

### [2603.13724](https://arxiv.org/abs/2603.13724) Testing with AI Agents: Test Generation Frequency, Quality, Coverage
- finding: Agents authored 16.4% of 2,232 test-adding commits in 10 TypeScript projects, with higher assertion density and coverage gains comparable to humans (tiny changes, fractions of a point).
- evidence: weak - coverage measured on only 3 projects, no mutation or fault detection.
- mini-ork: not-applicable - Coverage is not discrimination (see 2611.32973).

### [2606.20585](https://arxiv.org/abs/2606.20585) Turning Intent into Specifications (SpecBench and Buddy)
- finding: An interactive spec-writing agent that pre-resolves decisions with simulated users scored 4.28 vs Claude Code 4.24, Cursor 4.19, Gemini CLI 3.52 while asking fewer questions.
- evidence: weak - LLM judges and simulated users, 0.04 gap to the next agent. Most of the digest block was prompt templates.
- mini-ork: not-applicable - No execution-anchored outcome and our runs are unattended.

### [2607.16680](https://arxiv.org/abs/2607.16680) Specification-Driven Development as the Foundation of AI-Native Enterprise Software Engineering
- finding: Literature synthesis proposing a specification governance reference model; no new experiments, and the author notes the strongest quantifications rest on unreplicated case studies.
- evidence: weak - analytic position paper.
- mini-ork: not-applicable - Nothing to implement or test beyond what we have.

### [2608.25399](https://arxiv.org/abs/2608.25399) Effects of Task Specifications on Token Spend in Agentic Coding
- finding: Cutting a full spec to a bare description raised cost 29.7% and turns 16.4% (on one task 115%); acceptance scenarios were the only single section that mattered (+7.0% turns). Predicting a new task's cost was 161% off with no probe and 36% with one $0.11 low-effort run.
- evidence: medium - 2,390 solved runs with credible intervals, but 5 tasks and one model.
- mini-ork: adapt - (#6, #8) Require Given/When/Then acceptance scenarios in kickoffs; for expensive or repeated jobs, set per-node budget caps from a cheap probe run instead of a flat cap. Measure skill/directive payload cost against benefit at high effort.
- quote: "A single run at 0.11 USD reduces that to 36%."

### [2612.00686](https://arxiv.org/abs/2612.00686) LASSI-Verify: Adaptive Empirical Verification of LLM-Generated Parallel Code
- finding: The authors first grade each benchmark's built-in check (gold/broken/absent), then score the verifier: on 350 variants 3-tier execution checks had 0 false accepts, 19 false rejects (soundness 13/13, completeness 0.944) versus an LLM judge with 3 false accepts and 28 false rejects. On 37 zero-shot variants results were worse (FA 1, completeness 0.758).
- evidence: medium-weak - 16 GPU kernels, only 13 negatives (95% interval 0.75-1.00), checks hand-curated by authors.
- mini-ork: adopt - (#1, #5) Publish a verifier confusion matrix (TA/FA/FR/TR with exact binomial intervals) by running the stack on labelled candidates, and before using any check as ground truth run it on a known-good tree: a check that fails there is "broken" and yields UNVERIFIED, not REFUTED.
- quote: "Because the soundness denominator is only 13, the exact 95% binomial interval on the 13-of-13 rejection rate is [0.75,1.00]."

### [2610.25308](https://arxiv.org/abs/2610.25308) From Software History to Executable Regression Tasks (EReg-Factory)
- finding: Mining introducing/fixing commit pairs with test transplant, independent replay and evidence review yielded 172 validated instances from 522 candidates; 141 did not fail on the introducing version and 48 failed on the fix.
- evidence: medium - Python/pytest only, manual curation of the 83 evaluated instances; construction numbers are direct counts.
- mini-ork: adapt - (#1, #11) Build a labelled oracle set from our own repo history: replay fix commits' tests on introducing and fixing trees, keep those with a clean contrast, and use them to measure verifier false accept/reject far beyond n=21. Public history may be in model training data, which matters for agent scores, less for scoring the verifier.
- quote: "141 candidates do not fail on the introducing version, while 48 fail on the fixing version."

### [2611.21797](https://arxiv.org/abs/2611.21797) Can Coding Agents Write and Transpile Unit Tests
- finding: Agent suites beat human suites on coverage and mutation score over 240 projects, mostly by writing more tests, and degrade with project size; translated suites regressed on about 55% of projects. Traces showed partial reading, implementation-anchored oracles and unused coverage feedback.
- evidence: medium - 240 projects, 3 frontier agents, mutation-based; LLM-judge for behaviour metrics, trace analysis on Codex only.
- mini-ork: supports-existing - Mutation adequacy and vacuity checks are needed on agent-written tests; the cheap extra is their "vacuous test" metric (tests that still pass against a stubbed implementation), an easy veto if mutation is not already covering it.
- quote: "translated suites frequently diverge from their sources and regress on about 55% of projects."

### [2612.23840](https://arxiv.org/abs/2612.23840) SWE-sweep-GUI: Long-Horizon GUI Software Testing for Coding Agents
- finding: Best of 21 configurations found 13.06% of 2,312 historical bugs; on 24 targets, naming the functional area raised discovery from about zero to 17-25%, and giving the triggering scenario to 71-92%. Agents sometimes observed the wrong result and explained it away.
- evidence: medium - large benchmark; the diagnostic is 24 targets, 2 models, LLM judge matching.
- mini-ork: adapt - (#8, #3) Put concrete trigger scenarios (inputs, sequence, expected observation) in kickoffs and verification plans, not just the area to check. A verifier that observes an anomaly must report it as open, not dismiss it in prose.
- quote: "further providing the triggering scenario makes it jump to 71%–92%."

## Reader's top 6
1. **Grade the check before trusting it, and publish the confusion matrix** (2612.00686, 2605.23772, 2610.25308).
Mechanism: run every LLM-authored or project check first on a known-good tree (base for "must stay green", reference fix in evaluation). A check that fails there is `check_broken` and returns UNVERIFIED. On a rejection, an adjudicator must produce an executable counterexample assigning fault to patch, check, kickoff or environment. Build the labelled set from historical introducing/fixing pairs and report TA/FA/FR/TR with exact binomial intervals.
Effect: 80 of 161 benchmark references were arguably wrong (2605.23772); execution tiers 0 FA / 19 FR on 350 vs LLM judge 3 / 28 (2612.00686); 172 of 522 history candidates validated (2610.25308).
Cost: extra check runs, one adjudication per rejection, one-off dataset build. Risk: the adjudicator talks a correct rejection away, so it may only relabel to UNVERIFIED, never to PROVEN.

2. **Calibrated switch from shadow to enforce** (2605.17029).
Mechanism: fix a tolerated false-reject rate alpha and confidence 1-delta per instrument; on labelled shadow runs compute an upper confidence bound of the rate; enforce only when the bound is at most alpha; if several thresholds are tried, correct for multiple testing as Learn-Then-Test does; recalibrate on drift. My own arithmetic, not from the paper: with zero observed false rejects, alpha=delta=0.10 needs 22 known-good runs, 0.05/0.05 needs 59.
Effect: +26.5 points abstention precision; 30% refusal vs over 80% for the perplexity baseline (different use of the same statistics, so the mini-ork effect is unmeasured).
Cost: labels, no model spend. Risk: i.i.d. assumption; false accepts need their own separate bound.

3. **Tests count only if they discriminate** (2611.32973, 2611.21797, 2604.00280).
Mechanism: for each agent-written test record base/patch outcomes; only fail-on-base and pass-on-patch is positive evidence for the change. Score a check separately for correctness (accepts good) and completeness (rejects mutants or a stubbed implementation). Coverage is never reported as adequacy.
Effect: 91.47% pass-on-fix and 80.48% change coverage, but 26.36% fail-to-pass; 35.6% of verifier-accepted specs adequate.
Cost: one base run per test plus stub runs. Risk: refactors and pure additions have no meaningful red state and need another evidence route.

4. **Concrete scenarios and implementation-blind oracles** (2612.23840, 2611.32973, 2608.25399, 2610.30725).
Mechanism: kickoff guard requires Given/When/Then triggers; the check author derives expected values from the kickoff before seeing the patch; a deterministic prescreen rejects shape-only plans, then an LLM lists uncovered clauses (veto only).
Effect: discovery 17-25% (area) to 71-92% (scenario); removing scenarios +7.0% turns.
Cost: small prompt and guard change. Risk: invented scenarios over-constrain and raise false rejects. 2606.20585 and 2603.26233 get gains via simulated users, which we do not have unattended.

5. **Falsifiable claims from agents** (2606.18619).
Mechanism: each load-bearing assumption from implementer or reviewer becomes an assertion, run during tests and input generation; a trip refutes the claim and feeds the retry; survival proves nothing.
Effect: 36-41% of Claude-backed findings came from assertion trips; 34-370% more bugs than baselines.
Cost: about 3x per audit in the paper ($45.41 vs $16.04). Risk: assertions left in the diff, wrong assertions causing noise; must be applied to a scratch tree.

6. **Impacted-test map** (2603.17973).
Mechanism: build code-to-test edges (codegraph), write a small file of at-risk tests for the changed files, instruct "fix, grep, verify"; verifier runs the same list.
Effect: P2P failures 562 to 155; TDD prose alone made it worse (799). Instance-level regression did not improve.
Cost: index plus one file. Risk: weak models and small sample; static maps miss dynamic dispatch.

Disagreements worth knowing: 2604.00280 found prompt optimisation against verifier feedback did not beat the best hand-written prompt, while 2612.01482 reports large gains from prompt refinement with layered feedback (different baseline and task). 2610.30059 finds same-representation voting amplifies correlated errors, which weakens agreement-among-lenses as evidence (weak point 10).
