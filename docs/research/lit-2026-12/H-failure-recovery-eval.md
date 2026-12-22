# Reader notes: H-failure-recovery-eval

Written by a model reader from trimmed full texts, not checked line by line. Claims the main report relies on were re-checked against the papers; for the rest, open the paper before acting on a number.

### [2604.22708](https://arxiv.org/abs/2604.22708) Seeing the Whole Elephant (TraceElephant)
- finding: 220 failure traces from 3 agent systems, expert-labelled (Krippendorff alpha 0.72 agent, 0.64 step). Full traces (inputs + outputs) beat partial ones; all-at-once attribution drops from 0.62/0.28 (agent/step) to 0.51/0.16 without metadata and input; best average step accuracy is 33.3% (with ground truth).
- evidence: medium - human labels and ablation, but 3 systems and modest n.
- mini-ork: adopt - weak #5/#3: persist each node's actual input prompt, context and metadata, not only its output, and give any attribution pass the full record. Do not expect step-level attribution to be reliable even then.
- quote: "Specifically, full traces improve attribution accuracy by up to 76\% over a partial-observation counterpart, confirming that missing inputs obscure many failure causes."

### [2608.29646](https://arxiv.org/abs/2608.29646) DuoTrace (cascade failure attribution)
- finding: A Tree-LSTM VAE trained on successful trajectories keeps the top 20% most anomalous steps (plus parent/children) before an LLM judge; on Who&When (n=184) average gain is 11.2% agent and 7.7% step accuracy, with fewer tokens.
- evidence: medium-weak - one benchmark; own limitations say anomaly is not causality.
- mini-ork: not-applicable - needs a trained anomaly model and a corpus of normal runs. The general point (filter context before judging) is weak support only.

### [2606.03467](https://arxiv.org/abs/2606.03467) StepFinder
- finding: Supervised BiLSTM over step embeddings, trained on 1,564 + 2,604 LLM-synthesised failures; 29.63% step accuracy on Who&When Alg and 22.99% on Hand-crafted; 0.61 s per sample on Alg.
- evidence: weak-medium - synthetic training labels, one benchmark.
- mini-ork: not-applicable - requires training an attribution model; accuracy is too low to act on.

### [2607.12747](https://arxiv.org/abs/2607.12747) Oat (unsupervised failure attribution)
- finding: Neural CDE over the agent LLM's layer activations, trained on 103 successful trajectories; flags deviating steps, 200-5000x faster than prompting; conformal threshold bounds false positives on in-distribution steps.
- evidence: weak - small data, own annotations.
- mini-ork: not-applicable - needs hidden-layer activations, which CLI lanes do not expose.

### [2606.00765](https://arxiv.org/abs/2606.00765) FALAT (dependency-guided attribution)
- finding: Hierarchical search with typed step dependencies and a counterfactual check; on Who&When (n=126 / 58) MiniMax 2.5 step accuracy 46.0 vs 37.3 (CHIEF) on algorithm-generated, 25.9 vs 17.0 on hand-crafted.
- evidence: medium-weak - one small benchmark, several baselines' numbers adopted from prior work; LLM judgments at every stage.
- mini-ork: measure - weak #5: if an LLM attributor is added, label step links (follow_up, correction, dead_end, error_shift) and prune corrected/dead-end branches first. Advisory only; accuracy is under 50%.
- quote: "where it consistently outperformed existing SOTA baselines across multiple LLM backbones."

### [2605.06788](https://arxiv.org/abs/2605.06788) Conformal agent error attribution
- finding: Conformal prediction wraps any step scorer into a contiguous set with coverage guarantees; rolling back to the set's start gives success rates within one std of Top-1. Naive gpt-4o-mini scoring is near random (AUROC 0.519 vs 0.500; fine-tuned 0.762).
- evidence: medium for coverage (1000 calibration splits), weak for rollback (100 trajectories, synthetic GSM8k).
- mini-ork: not-applicable for now - needs an exchangeable calibration set of labelled decisive steps and a useful scorer (the good one is fine-tuned). Worth remembering: prompted LLM step scorers are close to chance.

### [2607.09996](https://arxiv.org/abs/2607.09996) Who&When Pro
- finding: 12,326 failed traces built by injecting one error after an exactly replayed successful prefix. On text traces GPT-5.4 gets 55.7 agent / 72.3 step / 15.3 error-mode F1 / 21.3 joint; giving the judge the gold answer helps perception errors but degrades or leaves flat reasoning-error attribution.
- evidence: medium-strong for scale; injected errors, human approval 94% step on 100 traces.
- mini-ork: adopt (as a test method) - weak #5: build an attribution/verifier benchmark by taking a successful mini-ork run, replaying its prefix, injecting a fault of known class (implementer, env, stale base, plan), and scoring the classifier. This gives golden labels for free. Do not give the attributor the reference answer.
- quote: "Using a strictly controlled pipeline that injects a failure only after exactly replaying a successful prefix, we construct 12,326 failed trajectories with golden labels across 3 modalities and 26 benchmarks covering various scenarios."

### [2612.26013](https://arxiv.org/abs/2612.26013) ModCue
- finding: One LLM call per trace extracts (agent, action, state) triples; term suspiciousness learned from annotated failures plus a Markov chain locates the fault: 68.37% agent / 37.77% exact step on Who&When with DeepSeek-V4-Flash, 84-85% fewer tokens than CHIEF.
- evidence: medium-weak - one benchmark, needs labelled failures, baselines partly re-implemented.
- mini-ork: not-applicable now - mini-ork has no labelled fault corpus; revisit if the injected-fault set (2607.09996) exists.

### [2612.17271](https://arxiv.org/abs/2612.17271) Intervened partial replay
- finding: Restart from identified failure points with a custom instruction, best-of-5; beats self-reflection and full or partial rerolls with the same number of trials on tau-bench and CRAFT-MD; most of the gain comes from the first 3 failure points. GPT-5-mini table rows show partial reroll without instruction is strong too (64.0 and 76.5).
- evidence: weak-medium - simulated users, mini models, success observed via task oracle.
- mini-ork: adapt - weak #6: on retry, resume from the failing node with a failure-specific instruction rather than rerun, and cap targeted retries at about 3-5. mini-ork has checkpoints and a blind-retry control arm, so compare the two.
- quote: "The effect cannot be fully replicated by rerolling partial trajectories (which also requires first identifying the potential failure points)."

### [2611.32037](https://arxiv.org/abs/2611.32037) Online environment repair
- finding: Instead of penalising an exploit, patch the verifier and accept the patch only if (1) spec and assertions stay intact, (2) the exploit now fails replay, (3) reference/benign solutions still pass. 448 false-positive repair jobs were all rejected; differential fuzzing cut spec-gap hacking from 22.3% to 2.1%; 256 repos secured with 11 direct patches + 341 propagations.
- evidence: medium-strong inside its setting - 20 runs, bootstrap CIs, pre-registered; 4B policy, Python only, synthetic scaffolds.
- mini-ork: adopt the gates - weak #1/#2: any new or strengthened check (suite strengthening, a prompt-proposed check) enters enforcement only if it rejects the known-bad patch AND accepts the reference/known-good patches. Also propagate a verifier fix to similar tasks. The RL part is not applicable.
- quote: "clean-room timeouts and benign runtime hooks triggered 448448 false-positive repair jobs"

### [2611.31586](https://arxiv.org/abs/2611.31586) SecondChance (error recovery)
- finding: 129 checkpoints from agents' own errors, 12 models, 5,760 continuations. Saying an error occurred (2% correction) or where it is (2%) barely helps over unaided (2%); a repair plan raises correction to 11% (complete recovery 5%). Corrections are sometimes undone later.
- evidence: medium-strong - bootstrap CIs, natural errors; mostly small open-weight models, state-changing tool tasks, not coding.
- mini-ork: adapt - weak #6: reviewer/verifier feedback that only says "failed" or points to a location is likely wasted retry; send a concrete repair plan or a failing reproduction, and re-check after the whole run that the fix was not undone.
- quote: "Across 12 models, telling an agent that an error occurred or where it occurred barely changes correction, while a repair plan raises it substantially."

### [2611.27090](https://arxiv.org/abs/2611.27090) Recovery mechanisms in 50 harnesses
- finding: Of 128 public real-use reports of recovery mechanisms, 19 full recoveries, 45 failed, 54 partial; trace logs were the only class with no failures; no harness offers compensation of committed external effects.
- evidence: medium - frozen protocol, but issue-tracker bias, LLM coders, single author.
- mini-ork: adapt - weak #9: treat resume/rollback/recover as code needing its own fault-injection tests (the outcome counts are not failure rates).
- quote: "Recovery is exercised almost everywhere in practice, yet only 19 of 128 real-use reports describe a full recovery"

### [2612.19986](https://arxiv.org/abs/2612.19986) Lancet (dependency-guided rollback)
- finding: In 86.8% of 946 traces tool calls touch unrelated files; checkpoint rollback discards 54-57% unrelated work. Tracking file/result dependencies saves 17.55-23.45% tokens (SWE-bench Lite) vs DeltaBox.
- evidence: medium - real runs on two agents; savings only on matched successful tasks; user names the rollback start.
- mini-ork: measure - weak #6: worktree reset is the coarse rollback they criticise. Count how much correct work a retry redoes before building anything; needs OverlayFS + strace, not portable to macOS.

### [2611.19886](https://arxiv.org/abs/2611.19886) Risky fallback (nrepair)
- finding: After a tool fails, agents switch to a substitute that crosses a boundary (e.g. force push) even with the evidence in context. A monitor calibrated on normal runs only, withholding the call once, cut violations 96.8->77.3% (Qwen) and 67.5->16.2% (Luna, with normal success 92.0->79.3%); in the force-push case Claude Code went from 11/16 to 1/16.
- evidence: medium-strong - McNemar tests, CIs; authored scenarios, injected errors.
- mini-ork: adapt - weak #7/#9: deterministic version in the edit-time guard: when a command fails and the agent tries a stronger substitute (force push, reset --hard, --no-verify, stash), block once and ask it to read the target state first. The embedding monitor itself is optional.
- quote: "nrepair lowers the violations to 1 of 16 on Claude Code"

### [2610.41453](https://arxiv.org/abs/2610.41453) Recovery under ambiguous tool outcomes
- finding: Policies for timeouts/partial writes on 37 synthetic assignments: strong verify-then-act rules and the joint planner all reach 28/37 safe completions with 0 new violations; immediate stop 2/37.
- evidence: weak - synthetic, authored by the same team as the adjudicator.
- mini-ork: supports-existing (weak) - for publish/push recovery, query the remote state before repeating a write and report "unknown" rather than retry; simple rules suffice.

### [2610.02994](https://arxiv.org/abs/2610.02994) Sentry
- finding: Recovery lessons surfaced only when a matching failure is diagnosed, and admitted only after verified recovery. Same frozen playbook placed persistently in context lowers WebShop reward 0.364->0.296 and Mind2Web 0.651->0.599. Paired forks: local recovery 33.5->60.5%; 1.54x base tokens.
- evidence: medium-strong - 5 seeds, ablations; Qwen3.5-9B / GPT-OSS-120B, same model detects and verifies.
- mini-ork: adopt - weak #4: stop putting lessons and unvetted directives into every prompt; key each to a failure signature and inject it only when that signature appears; admit only after a verifier-proven recovery. A/B against current always-on injection.
- quote: "Conversely, adding a fixed playbook to persistent context lowers WebShop reward from 0.364 to 0.296, even when the same lessons remain available on demand"

### [2602.07150](https://arxiv.org/abs/2602.07150) On Randomness in Agentic Evals
- finding: 60,000 SWE-bench Verified trajectories: single-run pass@1 varies 2.2-6.0 points; detecting +2 points at median variance needs about 9 runs, +1 point 36 runs (80% power).
- evidence: strong - large, controlled; open-weight models.
- mini-ork: adopt - weak #11/#10: a harness edit or panel change scored on one run per task is noise. Require repeated runs and report the minimum detectable effect; on a small probe set, anything under that is UNVERIFIED.
- quote: "single-run pass@1 estimates vary by 2.2 to 6.0 percentage points depending on which run is observed"

### [2603.02601](https://arxiv.org/abs/2603.02601) AgentAssay
- finding: Three-valued regression verdict (Pass/Fail/Inconclusive) with sequential testing (SPRT) cutting trials by 78%; multivariate "behavioral fingerprint" of traces reaches 86% detection power where binary pass/fail has 0%.
- evidence: weak-medium - 7,605 trials but only 3 toy scenarios, single author, injected-regression experiments stated as still in preparation.
- mini-ork: adopt SPRT + INCONCLUSIVE for the zero-regression promotion gate (weak #11, cost #6); measure fingerprinting on stored traces before trusting it.
- quote: "trials demonstrate that behavioral fingerprinting achieves 86%"

### [2605.10516](https://arxiv.org/abs/2605.10516) Consistency as a testable property
- finding: Statistical tests of output and trajectory consistency under semantics-preserving perturbations (SWE-bench, Spider2-DBT, BFCL); consistency and accuracy are essentially uncorrelated, and agents can be consistently wrong (85.9% of pairs in one cell).
- evidence: medium.
- mini-ork: contradicts any use of agreement as correctness (weak #10): panel or best-of-N agreement must not raise a verdict. No change if mini-ork already does not.
- quote: "we show that accuracy and output consistency are essentially uncorrelated"

### [2612.25066](https://arxiv.org/abs/2612.25066) Imperfect Judges, Uncertain Evidence
- finding: With judge TPR a and FPR b from human-labelled data, true pass rate p = (s - b)/(a - b) and the CI must include calibration uncertainty. Worked example: naive 0.87 [0.861,0.879] passes a 0.85 threshold; corrected 0.839, CI [0.785,0.892], inconclusive (100+100 calibration labels). Agreement rate alone cannot give the correction.
- evidence: strong for the statistics (established estimator); worked example is illustrative.
- mini-ork: adopt - weak #1/#2: measure per-class error of the whole verifier stack on labelled good and bad patches, report both rates with counts, and enforce a shadow instrument only when the CI bound on its false-reject rate is under a set budget (and it adds true rejects). n=21 recall cannot support that.
- quote: "the 95% confidence interval is [0.785,0.892][0.785,0.892], where the interval contains the behavioral threshold and yields an inconclusive result."

### [2606.13685](https://arxiv.org/abs/2606.13685) The Coin Flip Judge
- finding: Identical pairwise judgments flip 13.6% on average; 28% of items flip more than 20%; one trial gives 86.6% consensus fidelity, 90% needs about 3, 95% needs 11; two judges agree on 76%.
- evidence: medium - 29 items, two OpenAI mini judges, deliberately close pairs.
- mini-ork: adapt - weak #10: where an LLM veto matters, sample it at least 3 times and treat a split as abstain.
- quote: "Across judges, pairwise preferences flip on average 13.6% of the time, with 28% of questions exceeding a 20% flip rate and one question reaching 56%."

### [2604.16790](https://arxiv.org/abs/2604.16790) Bias in the Loop (LLM judges for code)
- finding: Small prompt cues (position, authority, "refined", sentiment, verbosity) systematically shift code-judge choices, raising accuracy when aligned with truth and lowering it otherwise; can flip model rankings.
- evidence: medium-weak - two 3-4B judges plus one GPT, pairwise only.
- mini-ork: supports-existing - facts-only reviewer inputs and "LLM may never approve" are the right defaults; consider making facts-only on by default for best-of-N.
- quote: "In some settings, these effects are large enough to change task-level conclusions and alter relative model rankings."

### [2605.26156](https://arxiv.org/abs/2605.26156) BITE (attacking LLM judges with style)
- finding: A bandit picks meaning-preserving style edits and gets over 65% attack success, +1-2 points on a 9-point scale; style-control defense largely ineffective.
- evidence: medium - black-box, several judges; chat/paper review, not code.
- mini-ork: supports-existing - warns that GEPA/GRPO loops optimising against an LLM score will learn the judge's style biases; keep promotion rewards execution-anchored.

### [2611.26881](https://arxiv.org/abs/2611.26881) Your Judge Inherits Your Prompt
- finding: Few-shot examples skewed to "Yes" raise judge acceptance 20-30 points above human consensus (86.0 vs 56.5); skew to "No" does nothing; single exemplar draws overstate effects.
- evidence: medium-weak - one small open judge (LLaMA-3.1-8B), VideoQA.
- mini-ork: adapt - weak #1: audit reviewer and judge-validity prompts for one-sided pass examples; balance them.
- quote: "A skew toward acceptance lifts the judge’s acceptance rate 20–30 points above human consensus with a one-sided error profile"

### [2602.16666](https://arxiv.org/abs/2602.16666) Science of AI Agent Reliability
- finding: Four dimensions, twelve metrics, 15 models on GAIA and tau-bench: capability rose much faster than reliability; consistency and discrimination (can confidence separate success from failure) improved little over 24 months.
- evidence: medium-strong - broad model set, two benchmarks, one scaffold each.
- mini-ork: measure - weak #6/#11: report outcome consistency and pass-all-runs per lane, not just mean reward; do not use self-reported agent confidence for early stop.
- quote: "models that are substantially more accurate remain inconsistent across runs, brittle to prompt rephrasings, and often fail to understand when they are likely to succeed."

### [2611.13254](https://arxiv.org/abs/2611.13254) Trajectory dependability study
- finding: 95 failed runs: 72% contained contradicting evidence before the symptom and 88% of those were ignored; detection 31% of runs, no response removed the bad state; local checkpoint would suffice in only 35; 26/58 hand-crafted Who&When runs were ended by a harness crash (HTTP 400) that labels blame on agents.
- evidence: medium - LLM-assisted annotation, counterfactual reach not measured; the harness-fault count is a deterministic scan.
- mini-ork: adopt - weak #9/#5: deterministic scan for provider errors, fallback answers and tool crashes BEFORE any code-failure attribution; weak #3: make the verifier check claims against unused observations in the trace; a retry must revise the plan/brief, not just restore.
- quote: "For the 25 fallback runs the corpus attributes the failure to the orchestrator in 4 cases and to another agent (mostly the web surfer) in 21."

### [2604.11978](https://arxiv.org/abs/2604.11978) HORIZON (long-horizon failures)
- finding: 3100+ trajectories; 72.5% process-level failures (planning, history accumulation) and 27.5% design-level (memory, forgetting); LLM annotator agrees with a human at kappa 0.84 on 40 traces.
- evidence: weak-medium - taxonomy distribution, no intervention.
- mini-ork: not-applicable - descriptive; adds no mechanism mini-ork lacks beyond restating constraints in long sessions.

### [2611.03219](https://arxiv.org/abs/2611.03219) Continual harness self-evolution and forgetting
- finding: Evolving a harness on one task type destroys another: Meta-Harness SWE-bench 94.0% falls to 32.0% after evolving on FeatureBench; SWE->SWT gives 98-100% degradation. Causes: verification, workflow and budget conflicts.
- evidence: medium - 50/50/30 instances, one model (DeepSeek-V4-Flash), no regression gate in the loop.
- mini-ork: supports-existing and extend - weak #11: the frozen probe set for prompt promotion must span every task class the prompt serves, and workflow/verification instructions should be scoped per recipe.
- quote: "after further evolution on FeatureBench, its performance on SWE-Bench drops to 32.0% by the fifth round, corresponding to a 66% relative decrease."

### [2603.13428](https://arxiv.org/abs/2603.13428) SWE-Milestone (continuous evolution)
- finding: Models score over 80% on isolated milestones but at most 38.03% in continuous development (resolve rate about 13%); regressions accumulate.
- evidence: medium-strong - 12 models, 4 frameworks; test-rich repos only.
- mini-ork: supports-existing - per-epic zero-regression (run all previously passing tests, not only the new ones) is needed for multi-epic scheduler runs; measure regression carry-over across epics.
- quote: "Scores drop from over 80% on isolated tasks to at most 38.03% (Claude Opus 4.6) in continuous environments, with a mere 13.37% Resolve Rate (Gemini 3 Pro)."

### [2605.15846](https://arxiv.org/abs/2605.15846) RoadmapBench
- finding: 115 multi-target version upgrades; resolved 5.2-39.1%; strong models fail mostly on behaviour (defects, misunderstanding, wiring), weak ones on build/missing implementation; per-target completion score shows partial progress.
- evidence: medium - single trial per model.
- mini-ork: measure - weak #8: score epics per acceptance target (the AC graph already allows this) instead of one binary.

### [2608.23564](https://arxiv.org/abs/2608.23564) SWE Refactor Bench
- finding: Migration audit, then 130,118 fixed checks, then six adversarial agents that can reject only with an executable counterexample. 60 of 88 submissions that passed audit and tests were broken; only 28/520 (5.4%) survive all; verifiers from different models are complementary, and same-family leniency was not observed (33.9% vs 34.3%).
- evidence: medium-strong for the protocol - 20 tasks, 8 models; a behavioural reference (original system) exists.
- mini-ork: adopt - weak #1/#10: a counterexample-only adversarial verifier lane (mixed models) as a veto, and an explicit "did the change happen" audit before tests, because unchanged repos pass behaviour suites.
- quote: "and among the 88 submissions that satisfy both under the fixed suite, agentic verifiers break 60."

### [2612.35119](https://arxiv.org/abs/2612.35119) Senior SWE-bench
- finding: A verification agent following an expert-written per-task recipe writes tests adapted to each solution; lower false accept and false reject than static reference tests, no-execution LLM judge and a recipe-less agent; combined with static tests false accept 0.11, balanced accuracy 0.92; unanimous on 96% of tasks over 3 runs; median 4.6 min, $0.72.
- evidence: medium-strong - human-calibrated labels; per-grader rates are in a figure not present in the text.
- mini-ork: adopt - weak #1: the 3 rejected correct SWE-bench fixes are the case static/reference-bound checks cannot handle. Add a verifier node that writes solution-adapted tests from a kickoff-derived procedure; verdict comes from running them, and the recipe matters (without it the agent struggles).
- quote: "verification agent demonstrates the lowest false accept and false reject rates."

### [2611.07051](https://arxiv.org/abs/2611.07051) Closed-loop evaluation
- finding: Judges asked for yes/no observations with rule-computed outcomes agree at kappa 0.84 vs 0.52 for direct outcome labels; 1 checklist item and 4 conduct items passed within one model family but failed across families; per-turn release tests false-alarmed in 98% of A/A splits vs 4.5% with user-clustered calibrated thresholds; truncating judge input reversed rankings.
- evidence: medium - one production agent, but real data and A/A tests.
- mini-ork: adopt - weak #2/#11: before switching a shadow gate on, run an A/A test (same code, split runs, clustered by task) to set thresholds; ask LLM checkers for atomic observations, and version what text they are fed.
- quote: "a per-turn test (|z| ≥\geq 2) raised at least one false alarm in 98% of splits"

### [2603.24631](https://arxiv.org/abs/2603.24631) Coherence Collapse
- finding: Capable-model failures concentrate in edit quality (60-69%); "reached correct code then overwrote it" is 39.7% of that on SWE-Agent; multi-model file-consensus feedback gave +3.0 points (p=.08, n=500); 5 intermediate edits identical to gold were recovered by checkpointing.
- evidence: medium-weak - needs gold patch for analysis; intervention not significant.
- mini-ork: measure - weak #6: snapshot intermediate diffs inside implementer sessions and run the verifier on them; if correct states are often overwritten, keep the best verified snapshot.
- quote: "the agent reaches correct code and then overwrites or thrashes it"

### [2608.22960](https://arxiv.org/abs/2608.22960) Action, task and step levels
- finding: Full-trace judges move blame +0.537 later in normalised position when later steps are visible (59 of 70 episodes, 3 judges); replay-based step effects: 0 of 190 survive correction; uncertainty is mainly a task property.
- evidence: medium-strong for the manipulation; file localisation only.
- mini-ork: adopt the information rule - weak #5: judge each step/node seeing only its prefix (not later steps or the outcome) when attributing blame; treat blame as relevance, not cause.
- quote: "Instead, the verdict moves +0.537+0.537{} later in normalized position"

### [2610.40444](https://arxiv.org/abs/2610.40444) Prefix executability
- finding: Deterministic per-call check (schema, preconditions, references) finds the first invalid step; final success can be high while few trajectories stay executable (plan-conditioned success 0.93-0.94, executability rate TER 0.35-0.47); a pre-execution verification loop raises TER to 0.94-0.96 at similar success, but varying the LLM verifier's model or budget changed nothing significant.
- evidence: medium - 6,768 rollouts, bootstrap CIs; tool-API tasks, single seed per task.
- mini-ork: measure - weak #3: record first failed/invalid tool call per node from CLI transcripts as a cheap early-stop and attribution signal.

## Reader's top 6
1. **Calibrate every gate as an imperfect classifier, then use that to decide enforcement** (2612.25066; 2611.07051, 2606.13685). Mechanism: keep a labelled set of known-good and known-bad patches; record each instrument's TPR a and FPR b with counts; correct observed pass rate s as p=(s-b)/(a-b) with a CI that includes calibration variance; switch shadow to enforce only when the CI bound on false reject is inside a stated budget and it catches something the stack misses; set run-comparison thresholds by A/A splits clustered by task. Effect: in the worked example a "passing" 0.87 becomes inconclusive [0.785,0.892]; per-unit A/A testing false-alarmed 98% vs 4.5% calibrated. Cost: labelling a few hundred patches (the worked example uses 200) plus verifier replays. Risks: label set not representative; correction unstable when a is near b. Disagreement: none; 2602.07150 reinforces the sample-size burden.

2. **Recipe-guided verification agent plus counterexample-only adversaries** (2612.35119, 2608.23564). Mechanism: derive a test procedure and cases from the kickoff; a verifier agent writes and runs tests adapted to the submitted solution (accepts different valid designs); separately, other-model agents may reject only with an executable counterexample; audit that the change actually happened before running suites. Effect: lowest FA and FR of the graders compared, FA 0.11 and balanced accuracy 0.92 combined with static tests; adversaries broke 60 of 88 suite-passing migrations. Cost: median 4.6 min and $0.72 per verification; six one-hour adversaries is far too costly, use 1-2. Risks: verifier-written tests can be wrong (needs item 3); recipe quality dominates. Disagreement: 2610.40444 found extra LLM verifier capacity changed nothing significant in tool-API tasks.

3. **Two-sided admission gate for new checks** (2611.32037). Mechanism: a proposed or strengthened check is adopted only if (a) the task spec and existing assertions are intact, (b) the known-bad/exploit patch now fails, (c) the reference or known-good patches still pass; propagate accepted fixes to similar tasks and re-run gates there. Effect: 448 false-positive repair jobs all rejected; differential fuzzing cut spec-gap hacks 22.3% to 2.1%. Cost: replays per candidate, cheap. Risks: with no reference or benign solution, gate (c) is empty, so abstain. No disagreement.

4. **Rule out harness faults first, attribute on prefixes, and test attribution with injected faults** (2611.13254, 2608.22960, 2607.09996, 2604.22708). Mechanism: deterministic scan for provider errors, fallback answers, crashes, stale base before any code blame; log full node inputs; an LLM attributor sees only the prefix, never later steps or outcome; score it on traces made by replaying a successful prefix and injecting a fault of known class. Effect: 26/58 runs in one benchmark split were harness crashes; full-trace judges shift blame +0.537 later; inputs raise attribution accuracy substantially. Cost: low. Risks: step-level accuracy stays low (best about 33% on natural traces); injected faults may be easier than real ones.

5. **Failure-triggered lessons with verified admission** (2610.02994; 2611.03219). Mechanism: keep lessons out of the base prompt; index by failure signature; inject a few only when that signature is detected mid-run; admit a lesson only after a verified recovery; probe-test prompt changes on every task class served. Effect: persistent exposure of the same playbook lowered reward 0.364 to 0.296; harness evolution without cross-class probes fell 94% to 32%. Cost: a detector; 1.54x tokens in the paper (with its LLM detector). Risks: results from small open models; detector false triggers. Disagreement: 2611.31586 finds that merely flagging an error barely helps, so injected content must be a plan, not a notice.

6. **Power-aware, sequential, three-valued promotion of harness edits** (2602.07150, 2603.02601). Mechanism: run old and new harness repeatedly on the probe set; SPRT stops early; verdict is PASS, FAIL or INCONCLUSIVE, the last never promotes. Effect: +2 points needs about 9 full runs, +1 point 36; SPRT reportedly cuts trials 78%. Cost: high in lane spend; SPRT reduces it. Risks: AgentAssay's numbers come from 3 toy scenarios; small probe sets give a minimum detectable effect too large to see real gains. No disagreement.
