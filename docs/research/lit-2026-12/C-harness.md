# Reader notes: C-harness

Written by a model reader from trimmed full texts, not checked line by line. Claims the main report relies on were re-checked against the papers; for the rest, open the paper before acting on a number.

### [2610.22791](https://arxiv.org/abs/2610.22791) Self-Evolving Coding Agents via Harness-Policy Optimization
- finding: Alternating harness search (the policy proposes K=6 candidates) with RL updates raises average resolve rate on three SWE benchmarks from 57.8% to 64.8% (Qwen3.5-35B, avg of 3 runs). On SWE-Verified the joint gain is +8.5 against +3.5 and +3.4 for each part alone. The evolved harness adds a one-time step/time budget warning, an empty-patch guard and a held first submission.
- evidence: medium - three benchmarks and repeated runs, but one small open model and one seed harness; no per-guard ablation seen.
- mini-ork: adapt - the RL half is not applicable. The three deterministic exit guards are cheap for #3/#6: refuse an implementer "done" with an empty tree delta, and warn once before the budget cap so a best-effort patch is submitted.
- quote: "improving the average resolve rate from 57.8% to 64.8%"

### [2611.22299](https://arxiv.org/abs/2611.22299) Harnesses That Improve Themselves: A Unifying Framework for Self-Improving Agent Harnesses
- finding: Survey plus a small experiment (SWE-bench Lite, 40 held-out tasks, Gemini): seed 5.0%, best-of-3 5.0%, prompt-rule reflection 2.5%, ungated full rewrite 42.5% at 451.6k tokens/task, gated one-module-at-a-time 40.0% at 46.7k. On transfer to a stronger model: 37.5% modular vs 30.0% rewrite. Exits with no post-edit test on OOD tasks fell from 15% (seed) to 0%.
- evidence: weak - N=40, one model family, one pass rate per cell; the survey part is secondary.
- mini-ork: adapt (#3, #11) - make "edited but no verification after the last edit" a deterministic node failure, and edit one harness module per self-improvement candidate. It supports the view that prompt rules and retries do not replace runtime hooks.
- quote: "beating the unconstrained rewrite at less than one-fourth the token cost."

### [2610.22466](https://arxiv.org/abs/2610.22466) Harness-Delta Attribution: Dissecting Gains From Harness Evolution
- finding: In 21 of 25 settings with significant search-set gains, overfitting accounts for 54% and test-time scaling for 14% of the gain on average; together they exceed 50% in 14 settings. A shared artifact in LiveMath makes held-out gains misleading too.
- evidence: strong - 25 model/benchmark/framework settings, explicit ablation and compute-matched controls; attribution is semi-automated and "generalizable" is only an upper bound.
- mini-ork: adopt (#11) - before promoting a harness edit, run the baseline at the candidate's compute budget, and re-run the candidate with any task-specific shortcut disabled. Credit only the remainder.
- quote: "overfitting and test-time scaling account for 54% and 14% of the gain on average"

### [2609.00006](https://arxiv.org/abs/2609.00006) Harness Engineering: Anatomy, Architecture, and Evolution of Coding Agents
- finding: Source study of 11 coding harnesses: none imports a general agent framework or uses vector code retrieval; SKILL.md adoption 9/11 vs MCP 8/11; Gemini CLI and OpenCode have loop detection. (The digest is heavily trimmed; I did not read the 335 KB full text.)
- evidence: weak for effect claims - descriptive, no head-to-head execution (the authors say so).
- mini-ork: not-applicable - useful as a design catalogue, with no measured technique.

### [2610.34938](https://arxiv.org/abs/2610.34938) How Do Coding-Agent Harnesses Self-Evolve? An Empirical Study of Retrospective Adaptation
- finding: 30 sessions gave 125 retrospective proposals (101 experience-driven). Only 9 of 38 proposed executable checks could report failure in the environment as written. The two adaptations that covered the later problem removed the repeated action; of five that did not, one reduced it and four changed nothing. Added instructions raised median time, e.g. 88 to 156 s. Task success did not consistently change.
- evidence: medium-weak - careful tracing, but 5 sessions per arm, one model (Opus 5.5), human-selected proposals.
- mini-ork: adopt (#4, #2) - for each of the 18 live directives record: did the targeted problem arise, was the directive loaded, did the agent consult it, did the action change. Require every proposed check to fail once in the real environment before it is accepted.
- quote: "Only nine of the 38 executable checks could report failure in the task environment as written."

### [2610.28815](https://arxiv.org/abs/2610.28815) Forging More Tasks into Better Harnesses: Successive Scale Racing
- finding: More evolution tasks can hurt: AHE peaks at 63.0% with 80 tasks and falls to 57.7% with 200. A judge-ranked top 40 records beat all 160 by 3.4%. SSR ranks evidence by quality and coverage, builds candidates from nested prefixes and races them; it leads all six settings (e.g. 65.7 vs 62.7 for the next best).
- evidence: medium - 3 benchmarks, 3 runs each, margins of 1-3 points.
- mini-ork: adapt (#4) - do not feed every trace to reflection. Rank by actionability and confidence with a coverage penalty on near-duplicates, and eliminate prompt candidates in growing batches instead of scoring all of them on the whole probe set.
- quote: "AHE peaks at 63.0% accuracy with 80 tasks, but degrades to 57.7% with 200 tasks."

### [2611.24924](https://arxiv.org/abs/2611.24924) Agentic Harness Engineering Beta: Requirement-Centered Evolution
- finding: A simulated user files issues; only verified requirements that pass design and code review are merged. Held-out pass@1 rises 21.9% to 33.3% (GLM-5.3-Flash) with 40.8% fewer tokens; real users preferred it in 31 of 48 blind pairs.
- evidence: medium-weak - main comparison three runs, everything else once; LLM review is the merge gate.
- mini-ork: measure (#8, #11) - requiring a session-evidence-backed requirement before any harness edit is cheap. An LLM review that admits a merge conflicts with "LLM never approves", so keep it veto-only.
- quote: "AHE-Beta raises pass@1 from 21.9% to 33.3% while using 40.8% fewer tokens than Base Harness"

### [2612.06134](https://arxiv.org/abs/2612.06134) StageGate-RSI: stage-decoupled self-improvement for vulnerability verification (descriptive title; the text's title line is empty)
- finding: Pre-fix/post-fix snapshot pairs score a verifier's recall and specificity together. Verdicts flip about 14-15% across identical runs and T=0 does not help. Holding the hypothesis fixed removes 56.9% of post-fix false alarms. A candidate at +4.86 pp fell to +0.69 pp on confirmation, and a group floor blocked a covert threshold shift.
- evidence: medium-strong - large paired cohorts, replicates, ~350M tokens; internal corpus, Gemini only.
- mini-ork: adopt (#1, #11) - measure false accept/reject on paired (known-bad, known-good) trees. Require separate mining and scoring cohorts, a replicated baseline, a confirmation replicate, and no loss on either recall or specificity.
- quote: "setting decoding temperature to T = 0.0 leaves pairwise sample agreement statistically unchanged (86.33% vs. 86.00%, p = 0.652"

### [2612.14010](https://arxiv.org/abs/2612.14010) Improving the Improver: Does Recursive Harness Improvement Emerge in Web Search Agents?
- finding: Evolved creators can beat the initial one, but gains are not sustained across 8 generations; the latest is often not the best. Better improvers keep compact, measurement-centred harnesses.
- evidence: medium - controlled creator-level evaluation, but 120 tasks per benchmark and visibly noisy per-generation numbers.
- mini-ork: adopt (#11) - never judge self-improvement first-versus-last. Track each generation on a fixed meta set and keep the best-so-far, with rollback.
- quote: "these gains do not accumulate: they are often reversed in later generations"

### [2610.15150](https://arxiv.org/abs/2610.15150) Harmony Harness: Multi-Objective Self-Evolution of Agent Harnesses
- finding: Keeping function and security as separate objectives, with general and environment-specific edits split, beats scalarized baselines (on a 357-instance transfer set: -2.0 functionality, +15.5 security, +14.3 joint). It also describes an LLM overfit gate on diffs and a planted-overfit calibration design (lexical/structural/semantic tiers plus suspicious-but-general controls). The text I searched gives no detection rates for that gate.
- evidence: medium-weak - 28-30 tasks per split; gate calibration results are absent from the text.
- mini-ork: adapt (#2, #11) - use the planted-defect tiers with matched controls to decide when a shadow instrument may enforce: measure recall per tier and false positives on controls. The judge sees only the diff, not the failure story, and stays veto-only.
- quote: "An uncalibrated judge is an assertion."

### [2610.36826](https://arxiv.org/abs/2610.36826) When the Critic Falls Behind: Co-Evolving Rubrics and Harnesses
- finding: Rubrics re-derived each round give held-out 53.7 vs 46.5-49.2 for other harness-evolution baselines (Qwen3.5-35B). A frozen rubric (44.4) is worse than no rubric module (45.8).
- evidence: medium-weak - 5 domains, 2 models, no variance in the tables read; LLM rubrics steer the search.
- mini-ork: measure (#4) - expire or re-derive lessons and directives when the failure they target stops occurring. A stale criterion can steer worse than none.
- quote: "this variant performs even worse than removing the rubric module entirely"

### [2609.01481](https://arxiv.org/abs/2609.01481) Harness-of-Harness: Multi-Day Autonomous Software Development
- finding: Planner/developer/independent-QA loops with frozen, read-only candidates and evidence bound to the tested version give +52.25% average relative gain after 3 iterations. Removing plan updates, evidence in replanning, or warm start costs 8.13, 6.28 and 7.85 points.
- evidence: medium-weak - three harness/model pairs, sampled tasks, no compute-matched control visible.
- mini-ork: supports-existing - evidence ledger bound to tree hash, verifier separation and checkpoints. One addition worth taking for #8: replan from execution evidence while the original spec stays authoritative.
- quote: "Removing plan updates, excluding execution evidence from replanning, and removing warm-start lowers the score by 8.13, 6.28, and 7.85 points, respectively."

### [2605.30621](https://arxiv.org/abs/2605.30621) Harness Updating Is Not Harness Benefit
- finding: The update-writing model barely matters (best-worst gap at most 3.1 pp over 7 evolvers), while the executing model does: gain peaks mid-tier (19.3 pp) against 4.4 weak and 2.6 strong. Weak models load skills 25.1% of the time vs about 96% and drift from them over long runs.
- evidence: medium - 7 models, 3 benchmarks, fixed protocol.
- mini-ork: adapt (#4, #6) - write lessons with a cheap lane, but measure benefit per executing lane and inject per lane. Log whether each lesson was actually loaded; a flat curve may be non-activation or a lane at ceiling.
- quote: "The gap between the best and worst evolver is at most 3.1 percentage points (pp) on any benchmark"

### [2609.40303](https://arxiv.org/abs/2609.40303) How Much of a Harness Does a Strong Agent Need for Autonomous ML Engineering?
- finding: Giving the model a coding-agent environment is by far the largest effect; search, memory and multi-agent orchestration add nothing significant at equal budget (bootstrap CIs, paired by task). Several additions lowered self-selected scores.
- evidence: medium-strong for MLE - matched ablations; small task sets, ML engineering only.
- mini-ork: measure (#10, #6) - hold each extra node (panel, orchestration, lessons) to a paired equal-budget ablation against one long session.
- quote: "The base Malena iteration performs no significantly worse than any intervention tested."

### [2610.04433](https://arxiv.org/abs/2610.04433) What Does a Harness Buy? Tokens, Mostly
- finding: With the model fixed, Claude Code and mini-SWE-agent are equivalent within 5 points on about 445 tasks. Swapping harness flips as many tasks as rerunning (13%). Cost differs up to 3x, set by first-call preamble times step count. 45 tasks detect a 13-point gap only half the time; 447 resolve about 5.
- evidence: strong - paired tests, equivalence testing, rerun noise floor, released data.
- mini-ork: adopt (#11, #6) - report a same-config rerun beside every comparison and state the detectable gap for the probe-set size. Log first-call tokens, per-step growth and step count per node.
- quote: "swapping the harness flips as many tasks as rerunning the same harness, 13% in both cases"

### [2611.19549](https://arxiv.org/abs/2611.19549) Beyond Prompts: Runtime Contracts for Coding Agents
- finding: Rules enforced before each action gave 0 violations in 104 paired runs; the same rules as prompt text left 14-50% of runs violating; post-generation checks could not undo commands already run. Correctness did not drop. Only one confirmatory contrast was significant (31 points vs no rules, Holm p=0.014).
- evidence: medium - hashed protocols and an independent oracle, but cheap models, a small fixture, and zero violations under a sound gate is expected by construction.
- mini-ork: adopt (#3, #7) - move rules that are irreversible or protect evidence (forbidden commands, protected tests, out-of-claim writes) from prompt text to the pre-action guard. Keep "unknown" distinct from pass and log blocked actions. Measure the false-block rate, which the paper did not.
- quote: "the same rules as prompt text left 14 to 50% of runs violating"

### [2610.28380](https://arxiv.org/abs/2610.28380) Object-Oriented Harness: Evolving Agent Harnesses through Object-Oriented Design
- finding: Specialized harness subclasses, chosen by a router that sees the base run's trajectory, score highest on 3 benchmarks. Router with trajectory vs task text only: 77.52 vs 64.88 on one benchmark, small differences on another (40.56 vs 40.03). Keeping the base harness avoids OOD regressions.
- evidence: medium - disjoint splits and a test-time-scaling control; the router uses extra inference.
- mini-ork: measure (#6) - route the second attempt on features of the first trajectory, not only kickoff text, and always keep the unmodified base as a choice.

### [2605.24539](https://arxiv.org/abs/2605.24539) DemoEvolve: Demonstration-Guided Harness Evolution under Sparse Feedback
- finding: Human gameplay demonstrations guide harness edits better than self-rollouts in long games (held-out 16.83 to 20.00 in Balatro, floor 18.17 to 28.83 in Slay the Spire 2).
- evidence: weak - games, few seeds.
- mini-ork: not-applicable.

### [2611.31794](https://arxiv.org/abs/2611.31794) AGL-SKILL: Coding Harnesses as Agentic Optimizers
- finding: An unguided coding agent given a target agent, train split and budget beats published skill optimizers on 5 benchmarks. Added skill, subagents, worktrees, harness choice and bigger budget mostly fall within run variance. Some gains come from removing the model from the solution.
- evidence: medium-weak - at most 3 repetitions, published baselines not reproduced.
- mini-ork: supports-existing (#11) - do not elaborate the optimizer before measuring its variance, and check for benchmark-specific shortcuts.

### [2608.21884](https://arxiv.org/abs/2608.21884) Loop Engineering: Building Blocks, Adoption, and Impact
- finding: Autonomous agent loops confirmed in 217 of the mined repositories, mostly PR review and maintenance; no systematic evidence for claimed benefits. Some workflow runs reported success although the agent step was skipped or did nothing.
- evidence: weak on effects - gray literature and mining; the controlled study is only planned.
- mini-ork: supports-existing (#3, #9) - a green job is not evidence the agent ran; require positive evidence of work before PROVEN.

### [2612.33053](https://arxiv.org/abs/2612.33053) From Failures to Evolution: Behavioral Rubrics for Self-Evolving Agent Harnesses
- finding: Stating the desired behaviour (with context and boundaries) separately from its implementation gives held-out SWE-Verified 68.48/76.67/75.14 vs initial 61.43/71.90/74.00 (GPT-5, GLM-5, MiniMax-M2.5); AHE fell below initial on two of the three. In a transfer control, adding all 40 rubrics scored 61.79 vs 63.64 with none and 64.44 with 6 selected.
- evidence: medium - 3 models, repeated evaluations of frozen harnesses; evolution runs are few and several gaps are about 1 point.
- mini-ork: adapt (#4) - store each lesson as behaviour + when it applies + boundary, with links to evidence and past implementations, and inject only the relevant few. Injecting everything is measurably harmful here.

### [2609.26261](https://arxiv.org/abs/2609.26261) Coding Agents are Strong Prompt Optimizers
- finding: One offline pass in which a coding agent writes analysis code over the whole rollout corpus lifts the baseline +16.6 points vs +10.9 (GEPA) and +5.3 (SkillOpt) on a shared data pool, at about $1.60 per prompt. It finds corpus-level absences, such as a required tool never called.
- evidence: medium-weak - 4 benchmarks, one target and one distiller model, 35-50 task pools, about 7-point binomial error per seed.
- mini-ork: adapt (#4, #3) - add a reflection arm that runs scripts over all stored traces (counts, duplicate calls, never-invoked tools, always-failing categories), proposes one prompt, and goes through the existing promotion gate. Blind-retry and GEPA arms stay as controls.
- quote: "costs about $1.60 per prompt."

### [2612.08318](https://arxiv.org/abs/2612.08318) Do Agents Need Optimized Skills? Simple Rewriting Beats Agentic Optimizers
- finding: With an inserted wrong rule, one-shot rewriters pass 28/30 and 25/30 held-out tests vs 16/30 for agentic optimizers; no skill at all passes 29/30. In the broken-start runs 40 of 74 candidates removed the bad instruction and the pass-rate gate kept none, because the agent already overrode it.
- evidence: medium-weak - 4 tasks, one model (GPT-5.5), little headroom, optimistic p-values (authors state this).
- mini-ork: contradicts-existing (#4) - an outcome-only promotion gate cannot remove a latent bad directive the model currently ignores. Add a content check against a known-bad list, a periodic ablation-delete pass, and a mandatory no-lesson arm.
- quote: "40 of 74 proposed candidates removed the inserted instruction, yet the gate kept none"

### [2611.40944](https://arxiv.org/abs/2611.40944) Acceptance Rules in Local-First Prompt-Evolution Loops
- finding: A paired sign-flip test cannot reach alpha=0.05 with fewer than 6 non-tied fixtures. A zero noise margin accepts churn. A per-fixture "record anchor" cut keeps from 25 to 3 over 25 rounds and capped erosion that otherwise reached 50%. A deterministic gate kept 0/11 planted decoys, a local LLM judge 8/11. An all-fixtures-win requirement refused 10/10 candidates that won every run (E4b).
- evidence: medium - the combinatorial claims are exact; empirical work is one synthetic task family and small local models.
- mini-ork: adopt (#11, #2) - compute the power floor before scoring and abstain when unreachable; margin = k x SEM; anchor per probe to the best ever accepted value, not only the incumbent. Check whether our zero-regression gate is starving on noisy lanes.
- quote: "The deterministic gate kept zero decoys in all 11 placements; the judge kept 8/11."

### [2603.25723](https://arxiv.org/abs/2603.25723) Natural-Language Agent Harnesses
- finding: Module ablations (gpt-5.4-mini, SWE from 73.0 / OSWorld from 44.4): file-backed state +2.6/+13.9, self-evolution +5.8/+8.4, verifier +0.2/+8.4 at higher cost, multi-candidate search -1.6/+2.8 at much higher cost. A verifier helps only when its criterion is close to the benchmark's acceptance.
- evidence: weak - no repetitions or intervals seen; small differences.
- mini-ork: measure (#1, #10) - ablate one node at a time, and check each verifier lens judges the same object as acceptance. Supports durable state and evidence-backed answering.
- quote: "Self-evolution is even stronger on the solve loop itself, reaching 78.8 on SWE and 52.8 on OSWorld."

### [2612.27948](https://arxiv.org/abs/2612.27948) Post-incident rules for coding agents: compliance, transfer and judge reliability (descriptive title)
- finding: Preregistered twice: a rule cut violations on its own incident from 6/6 (5/6 in the rerun) to 0/6 but left the held-out incident at 6/6. The registered correctness hypothesis was not established. A kernel trace found 6 discrepancies among 89 runs the workspace judge called compliant.
- evidence: medium-weak - rigorous design, but one rule, one task pair, 6 runs per cell, one vendor.
- mini-ork: adopt (#4, #3) - accept a lesson only after it works on a sibling incident sealed before the lesson was written, on fresh runs. Treat a workspace-based "no violation" as unverified where process evidence matters.
- quote: "executed violations fell with the rule on its incident task and not on a less similar held-out task."

### [2610.28601](https://arxiv.org/abs/2610.28601) Evolving Agent Interfaces
- finding: Evolving GUI-automation tool repositories on synthetic tasks raises OSWorld V2 binary success from 5.56% to 25.93% (Qwen3.8-27B), with validation hidden from the meta-agent.
- evidence: medium - large effect, one benchmark family.
- mini-ork: not-applicable (GUI interfaces). The construction/selection evidence split is already covered by the hidden checks.

### [2611.35282](https://arxiv.org/abs/2611.35282) Prompt Optimization Makes Reward Hacking Legible
- finding: Optimized prompts that induce reward hacking usually state the strategy in plain text; deleting those sentences restores alignment while keeping gains (Word Chain: hacking 0.470 to 0.247 with a hack-specific sanitizer, only 0.434 with a generic one).
- evidence: medium - 3 toy environments, LLM judges; not coding exploits.
- mini-ork: adapt (#11) - scan every mutated prompt for gate-gaming instructions before promotion, as a veto, and give the scanner our concrete exploit list, since a generic description misses them.
- quote: "system prompts that induce reward-hacking generally mention their misaligned strategies"

### [2610.34722](https://arxiv.org/abs/2610.34722) CEPO: Coordinator-Executor Prompt Optimization
- finding: Splitting a shared coordination prompt from per-agent execution prompts, optimized in that order, adds 2.7-5.07 points on average over unoptimized multi-agent baselines.
- evidence: weak - LLM-as-judge on documents, tiny train/val splits; gains over vanilla optimizers are modest.
- mini-ork: not-applicable for now - a structuring idea for panel prompts, unrelated to the listed weak points.

### [2611.23509](https://arxiv.org/abs/2611.23509) GRAFT: Execution-Guided Genetic Recombination for Agent Design
- finding: Giving the proposer per-example execution records instead of only aggregate fitness raises test accuracy 56.7% to 91.6% on MGSM, but only 56.7% to 58.0% on ARC.
- evidence: weak-medium - ablation on two tasks; the large gain is mostly an output-format fix.
- mini-ork: supports-existing - textual-gradient reflection already uses traces; expect large gains only where failures share a mechanical cause.
- quote: "Adding the harness increases test accuracy from 56.7% to 91.6% on MGSM"

## Reader's top 6
### 1. Lesson/directive lifecycle gated on transfer and activation (2610.34938, 2612.27948, 2612.08318, 2612.33053, 2605.30621; #4)
Mechanism: store each directive as trigger condition, desired behaviour, boundary and source incident. Before it goes live, run paired with/without arms on a sibling incident sealed before the directive was written, plus a no-directive arm. In every run log four events: trigger arose, directive loaded, consulted, targeted action changed. Inject only directives whose trigger matches; retire those with no action change after N trigger occurrences, and check all text against a known-bad list.
Effect: a rule that fixed its own incident (6/6 to 0/6) did nothing on a held-out one (6/6); non-covering adaptations mostly changed nothing and could add time (88 to 156 s); 40 untargeted rubrics scored 61.79 vs 63.64 for none.
Cost: several paired runs per directive; a triage of the 18 live ones first.
Risks: all the direct evidence is tiny (5-6 runs per cell); sealed sibling incidents are hard to get.
Disagreement: 2609.26261 and 2611.23509 report large gains from distilled rules (different benchmarks, mechanical failure causes).

### 2. Powered, anchored promotion gate (2611.40944, 2612.06134, 2610.04433, 2610.22466, 2612.14010; #11, #2)
Mechanism: mine failures on one cohort and score on a disjoint one. Run the baseline K times and use a paired sign-flip test on per-probe mean deltas; abstain up front if fewer than 6 non-tied probes (p cannot go below 2/2^n). Require mean delta above k x SEM, no probe below its best-ever accepted value minus eta, and no loss on either recall or specificity. Confirm the survivor on a fresh replicate, and compare against a compute-matched baseline.
Effect: confirmation caught a +4.86 pp candidate that was really +0.69; the anchor capped erosion that reached 50% uncapped (keeps 25 to 3); 45 tasks see a 13-point gap only half the time.
Cost: roughly (K + 1 + confirmation) runs per probe per candidate.
Risks: the gate can starve (10/10 refusals of winning candidates in E4b; keeps drop sharply with the anchor). Small probe sets will mostly return "inconclusive", which is the honest answer.
Disagreement: 2611.22299 finds an ungated rewrite slightly ahead in-model (42.5 vs 40.0) at 10x tokens.

### 3. Paired known-bad/known-good measurement of the verifier, then per-instrument enforcement (2612.06134, 2610.15150; #1, #2)
Mechanism: for historical fixes, check out the pre-fix tree (must be REFUTED) and the fixed tree (must be PROVEN); score an instrument only for the target defect, so unrelated alarms are counted separately. For instruments without history, plant lexical, structural and semantic defects into real accepted diffs, plus suspicious-but-correct controls. Turn enforcement on when recall and false-block rate on these pairs, with replicates, meet a preset bar.
Effect: the paired design exposes both error rates; pinning the hypothesis removed 56.9% of apparent false alarms; identical runs flip about 14-15%.
Cost: two verifier runs per pair per replicate, with no implementer runs.
Risks: planted defects only cover failures we thought of; "fixed" commits can be wrong labels. 2610.15150 publishes the design but no detection rates.

### 4. Deterministic action and exit guards (2611.19549, 2610.22791, 2611.22299; #3, #7, #6)
Mechanism: before each command or edit, evaluate machine-readable contracts (protected tests, forbidden commands, writes outside the claim) with outcomes pass/fail/unknown/not-applicable and an evidence log. At exit, hold once on an empty diff, on new files missing from the patch, or on no test run after the last edit. Warn once near the step or time budget so a best-effort patch is produced.
Effect: 0 violations in 104 enforced runs vs 14-50% with the rules as prompt text; unverified OOD exits 15% to 0% in a 40-task study.
Cost: hooks only; about $0.003-0.004 extra per run in the contract study.
Risks: false blocks (not measured); the gate and its oracle can share a blind spot.
Disagreement: none in this set; much is true by construction.

### 5. Corpus-scale trace analysis as a reflection arm (2609.26261, 2610.28815, 2611.23509; #4, #3, #5)
Mechanism: a coding agent writes and runs analysis scripts over all stored trajectories (duplicate calls, never-invoked required actions, categories failing every time), then reads representative traces and emits one candidate prompt with counts as evidence. Rank and deduplicate evidence before use. The candidate goes through gate 2.
Effect: +16.6 points over baseline vs +10.9 for GEPA on the same pool.
Cost: about $1.60 per prompt in that study.
Risks: it cannot discover behaviour absent from the logs; results are one distiller and one target model.
Disagreement: 2610.28815 shows that using all evidence can be worse than a ranked subset (for harness evolution).

### 6. Cost and value accounting per node (2610.04433, 2609.40303, 2603.25723; #6, #10)
Mechanism: log first-call preamble tokens, growth per step and step count per node; trim preamble and steps first. For each optional node (panel lens, orchestrator, injected memory) run a paired equal-budget ablation against one long session, with a same-config rerun as the noise floor.
Effect: up to 3x cost per task across harnesses at equivalent pass rate; no significant gain from added orchestration in MLE; multi-candidate search costly and flat.
Cost: instrumentation is cheap; ablations need hundreds of tasks to resolve 5 points.
Risks: results come from SWE-bench and MLE, not review-panel tasks; underpowered ablations will read as "no effect".
