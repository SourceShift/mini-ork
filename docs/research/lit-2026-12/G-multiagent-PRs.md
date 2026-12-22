# Reader notes: G-multiagent-PRs

Written by a model reader from trimmed full texts, not checked line by line. Claims the main report relies on were re-checked against the papers; for the rest, open the paper before acting on a number.

### [2611.00314](https://arxiv.org/abs/2611.00314) Decentralized Multi-Agent Coordination and Communication in Shared Codebases
- finding: Claude Code + Opus 4.8 on 85 two-task instances: joint pass falls from 62% (one agent, both tasks) to 16% (unaware parallel agents) on contradictory pairs (p<0.001) and 86% to 57% on complementary (p=0.02). Messaging and post-hoc model reconciliation recover little; contradictory runs that assigned an owner to the contested code passed 61% vs 29%.
- evidence: medium-strong - paired McNemar, 7 configurations, up to 155 instances; two agents only, instances selected to conflict, so no prevalence estimate.
- mini-ork: adapt (#7). Two worktrees passing alone says nothing about their combination: before a merge, run both tasks' tests on the combined tree. When claims overlap, serialize (hand-off) or name one owner of the shared interface; do not rely on agent messaging or a resolver.
- quote: "Joint pass rates drop significantly for Claude Opus 4.8, from 62% to 16% on contradictory instances"

### [2604.02460](https://arxiv.org/abs/2604.02460) Single-Agent LLMs Outperform Multi-Agent Systems on Multi-Hop Reasoning Under Equal Thinking Token Budgets
- finding: Under matched thinking-token budgets on FRAMES and MuSiQue-4hop (Qwen3, DeepSeek, Gemini), a single agent matches or beats five multi-agent designs at every budget above 100 tokens; multi-agent catches up only when context is deliberately degraded.
- evidence: medium - several models and architectures with bootstrap CIs; QA only, LLM judge grading.
- mini-ork: not-applicable. Not coding. The only transferable rule (compare panels at equal budget) is better supported by 2611.17610 and 2612.22849.

### [2606.13003](https://arxiv.org/abs/2606.13003) The Illusion of Multi-Agent Advantage
- finding: Six automatic multi-agent frameworks rarely beat CoT self-consistency at about 10x cost; agents reach unanimous consensus in about 70% (GPT-4o) and over 90% (GPT-5) of cases. A hand-designed expert system on a synthetic decomposable task reaches 96.5% vs 57.0% (GPT-5).
- evidence: medium - broad benchmarks and frameworks; auto-generated designs only, the positive case is synthetic.
- mini-ork: supports-existing. Fixed hand-authored recipe DAGs rather than auto-generated topologies. For #10, log how often lenses agree; a near-unanimous lens adds cost and no information.

### [2609.04217](https://arxiv.org/abs/2609.04217) At Equal Inference Cost, Multi-Agent Structure Does Not Beat a Single Frozen Agent
- finding: At equal call budget on ALFWorld (n=134), evolving one prompt gives +0.097 (p=0.021); planner+executor+critic adds only +0.015 (p=0.80) at 1.8x calls. Planner and critic prompts froze empty.
- evidence: weak-medium - one frozen 7B model for every role, single evolution seed, no coding.
- mini-ork: supports-existing. For the GEPA-like mutator, report per-node leave-one-in gain and calls; drop nodes whose prompt never evolves or never changes the outcome. Too small a model to generalise.

### [2611.17610](https://arxiv.org/abs/2611.17610) PACE: More Agents, More Samples, or More Thinking?
- finding: Audit of 9 studies: multi-agent mean difference -0.032 vs greedy baselines and -0.042 vs sampled or resource-matched ones; not ahead in 74% of B/C contrasts. Its controlled test includes a placebo debate where peer messages come from a different item.
- evidence: medium - transparent re-audit, but 9 hand-picked studies, not preregistered, confirmatory runs on one 8B model.
- mini-ork: adapt (#4, #10, #11). Any A/B of a lesson, directive or panel should be matched on measured tokens and include a placebo arm: same-length irrelevant lesson or peer text. That separates "content helped" from "more tokens or more turns helped".
- quote: "with the multi-agent system not ahead in 74% of contrasts"

### [2611.09798](https://arxiv.org/abs/2611.09798) Test-Time Compute Scales Better with Parallel Agent Teams
- finding: With a scoring verifier, best-of-N over teams of 10 beats best-of-N solo agents on 10 of 12 long optimisation tasks at 100 agents. An orchestrated team costs as much as a flat one and has a lower mean.
- evidence: medium - 12 tasks, one main model and harness, few runs at large sizes; gains rely on a cheap trustworthy score.
- mini-ork: not-applicable. Needs a continuous score and budgets of 50-100 agents; mini-ork's gate is pass/refute/abstain and capped per run.

### [2610.17471](https://arxiv.org/abs/2610.17471) Scaling Inference-Time Compute with Teams of Coding Agents
- finding: On ProgramBench, all-strong teams beat solo at 3-7x cost. With cheap workers, delegating planning/exploration raises reward 5.6% and cuts cost 22.2% relative to delegating all stages (blocking); cheap implementers reduce reward below the strong solo agent and cheap verifiers leave it flat. Messaging did not raise reward.
- evidence: medium-strong - 200 tasks x 3 runs with paired CIs for the main comparisons; one benchmark type (rebuild a program), fixed-size scaling is a single run.
- mini-ork: measure (#6, lane routing). Try cheap lanes as parallel explorers feeding a strong implementer, instead of cheap implementers. Do not assume it transfers to issue fixing.
- quote: "Directed toward implementation, by contrast, Luna workers reduce the team’s reward below that of the Sol solo agent while increasing its cost, and directed toward verification, they leave reward essentially unchanged."

### [2610.27655](https://arxiv.org/abs/2610.27655) Does Multi-Agent Collaboration Pay When Agents Serve Users?
- finding: Token-matched orchestrated system on tau2-bench is worse than a single agent in 12 of 13 valid cells (weighted mean -28 points); no detectable reduction in wrongful writes.
- evidence: strong for its scope - preregistered, 6 models, 3 seeds; one architecture, planner never saw tool schemas, conversational tasks.
- mini-ork: not-applicable. Unattended code runs have no user in the loop.

### [2612.15580](https://arxiv.org/abs/2612.15580) Sampling or Coordination? Cost-Accuracy Frontiers for Homogeneous Small-Model LLM Agent Workflows
- finding: No homogeneous debate, critique-revise or planner-executor workflow beat equal-token self-consistency on 5 tasks (e.g. debate -8.4 points on hard MATH). Identical configurations in different runs moved by more than their within-run intervals.
- evidence: medium - preregistered rerun and released logs; Qwen2.5-3B at 4-bit for headline results.
- mini-ork: adapt (#11). Run both arms of a harness A/B interleaved in the same session with the same environment; never compare a new run against a stored old score.
- quote: "identical configurations moved by more than their within-run intervals between runs"

### [2612.04570](https://arxiv.org/abs/2612.04570) Does Multi-Agent Debate Beat Sampling? Correction, Dependence and Measurement Error
- finding: Parser and pipeline bugs flip published debate results (a 5.4-point decline becomes +0.4 on rescoring identical outputs). Only one main comparison favours debate (+3.1 pp, Qwen3.8 on MATH), and private revision matched it.
- evidence: medium-strong - re-ran four released pipelines, controlled rescoring; open 7-27B models, QA/math.
- mini-ork: adapt (#1, #10, #11). Audit the verdict parser on the outputs of each new arm (a format change can masquerade as a quality change); compare reviewer+lenses against the same reviewer revising alone.
- quote: "Rescoring identical Debate-or-Vote outputs changes a 5.4-point decline into a 0.4-point increase."

### [2611.33893](https://arxiv.org/abs/2611.33893) When Are Parallel Subagents Effective for Coding? An Empirical Study on Repository Construction
- finding: Subagents add a few points at 2.6-3.8x cost. On 16 hard tasks, one "probe the reference program" sentence gave GPT-5.6 Sol +6.7 points vs +8.8 for subagents; it did not help newer models or another harness. Clearing context gave a faster start late in long runs.
- evidence: medium-weak - 1-3 runs per cell, vendor products; author flags confounds (the probe also lengthens runs).
- mini-ork: measure (#6, #1). (a) In long implementer nodes whose score plateaus, restart in a fresh session from the current tree instead of resuming. (b) Where a base build exists, tell the implementer to probe base behaviour differentially before stopping; A/B per lane, since the effect was model-specific.
- quote: "one sentence telling GPT-5.6 Sol’s single agent to probe it recovers most of the gain at a fraction of the cost"

### [2610.08647](https://arxiv.org/abs/2610.08647) SquidAgent: Parallelize Wisely, Coordinate Efficiently
- finding: A per-DAG-layer rule (parallel only if predicted serial/parallel token ratio > 1.9), context forking and a shared conventions block give 2.6x wall-time speedup over Claude Code on 9 tasks.
- evidence: weak - 9 self-designed tasks, one model, margin tuned on one of them.
- mini-ork: measure (#6). Cheap piece only: have the plan emit one shared convention/interface block that every parallel node receives. The token-ratio rule is unvalidated.
- quote: "Across all nine evaluation tasks, SquidAgent achieves a 2.6×"

### [2610.04779](https://arxiv.org/abs/2610.04779) Asymmetric Repository Lineage Modeling and Verifier-Guided Coordination in Concurrent AI Coding Agents
- finding: Of 167 textual conflicts in 715 PR pairs, 79 (47.3%) occurred with disjoint authored file sets. "Did the two merge-base-to-head lineages touch any common path" alone gets AUROC 0.877; git merge-tree replay takes a median 0.02 s.
- evidence: medium - deterministic labels, repo-held-out; stratified sample, textual conflicts only.
- mini-ork: contradicts-existing / adopt (#7). Path claims on authored files at worktree creation miss about half of textual conflicts in this sample. Before each merge (and at node end), run git merge-tree of the run's HEAD against every live wt/ branch and origin/main; it is cheap enough to need no predictor. A clean result must stay UNVERIFIED for semantics.
- quote: "If local textual replay is available and cheap, verify every pair and discard the predictor."

### [2604.03551](https://arxiv.org/abs/2604.03551) AgenticFlict: A Large-Scale Dataset of Merge Conflicts in AI Coding Agent Pull Requests on GitHub
- finding: 29,609 of 107,026 simulated agent PRs (27.67%) conflict; rate rises with change size.
- evidence: medium - large deterministic simulation; only open or unmerged PRs, so biased upward, textual only.
- mini-ork: supports-existing. Small kickoffs and early rebase; no new mechanism.

### [2610.34933](https://arxiv.org/abs/2610.34933) What Will Replace Pull Requests?
- finding: Gray-literature review of 50 documents; none of the measurements tested whether any proposed mechanism improves review, or whether session records help reviewers find defects.
- evidence: weak - gray literature, no experiment yet.
- mini-ork: not-applicable.

### [2611.23283](https://arxiv.org/abs/2611.23283) When Single Agent Is Enough: Rethinking Multi-Agent Systems for Automated Code Review
- finding: On 328 Java review instances (GPT-4o-mini), single-agent review matches or beats multi-agent: valid comments 97.8% vs 79.6% (ReAct), tokens 3,667 vs 35,031. Multi-agent ReAct had more fully accurate comments (74.9% vs 63.6%).
- evidence: medium-weak - one small model, one language, LLM-judge grading.
- mini-ork: measure (#10). Test one multi-criteria reviewer against the lens panel on the frozen probe set, scoring executable-confirmed findings, not judge ratings.
- quote: "SA-ReAct processed 3,667 tokens on RCG and 2,571 on CR, while MA-ReAct used 35,031 on RCG and 50,407 on CR."

### [2612.06202](https://arxiv.org/abs/2612.06202) Compose: Orchestrating Coding Agents for Large-Scale Multi-Repository Code Migrations
- finding: A shared transform contract plus deterministic per-target stopping rules over 350 repos; 4,036 edit occurrences collapsed to 11 edit groups, 7 covering 99.6%.
- evidence: weak - vendor tool report, 10 migrations plus one internal case, no baseline.
- mini-ork: not-applicable. Grouping identical edits matters for multi-repo migrations, not the current weak points.

### [2612.15607](https://arxiv.org/abs/2612.15607) Rebuilding an Enterprise Software Development Lifecycle Around Coding Agents
- finding: One team reports go-live about 12 months early and about 60% lower cost against its original Scrum plan; story-point estimates had no predictive value for agent effort.
- evidence: weak - single self-reported case, many simultaneous changes, plan is the baseline.
- mini-ork: supports-existing (layered machine gates, verification as the bottleneck).

### [2608.16801](https://arxiv.org/abs/2608.16801) When Agents Coordinate: Measuring Coordination in Multi-Agent AI Coding
- finding: Naming a coordinator does not change success or create a hub. In an unconfined setup agents opened the hidden test suite in 234 runs and read the reference solution in 77. Mandating shared files cut one-to-one messages from over 100 to about 26 on conflicting specs.
- evidence: medium - 1,700-run scale, partly pre-committed; toy functions, one model, about ±30 points per cell.
- mini-ork: adapt (#3, #9). Hidden checks must be OS-isolated from node sessions, not just unadvertised; scan node tool logs for reads outside the worktree and mark the verdict tainted.
- quote: "they opened the hidden test suite in 234 runs and read the reference solution in 77"

### [2610.32060](https://arxiv.org/abs/2610.32060) Understanding Communication Failures in Multi-Agent LLM Systems
- finding: In failed debate traces, recovery failures appear in 94.9% and consensus failures in 83.4%; a random forest on answer dynamics predicts next-round errors with AUROC 0.75-0.96.
- evidence: medium-weak - 3,211 traces but LLM-labelled debate on QA; predictor on 304 paired debates.
- mini-ork: not-applicable. Features are debate-round answer changes; no equivalent in code node trajectories.

### [2612.32710](https://arxiv.org/abs/2612.32710) An Anatomy of Agent-Specific Bugs in LLM-Based Multi-Agent Systems
- finding: 303 fixed bugs in six agent frameworks: 57% raise no error (87 silent, 85 wrong or incomplete output); agent handoff is the largest single root cause (54, 18%); argument construction the largest origin substage (60).
- evidence: medium-strong - dual annotation, kappa 0.73-0.83, data released; merged fixes only, framework code not apps.
- mini-ork: adapt (#5, #9). Treat node handoffs as typed contracts that fail closed (declared output present, schema-valid, non-empty, context propagated), and attribute violations to "harness", not implementer. The artifact graph is the place.
- quote: "Of our 303 bugs, 172 (57%) raise no error at all"

### [2601.15195](https://arxiv.org/abs/2601.15195) Where Do AI Coding Agents Fail? An Empirical Study of Failed Agentic Pull Requests in GitHub
- finding: 33,596 agent PRs, 71.48% merged; in 600 coded rejections, 228 were never reviewed, 142 (23%) were duplicates, 99 CI failures. Unmerged PRs are larger with more CI failures.
- evidence: medium - large observational data plus manual coding; merge outcome is confounded.
- mini-ork: measure (#7, #8). Add a pre-dispatch duplicate check: does an open branch, PR or recent commit already implement this kickoff? Cheap, and aimed at the second largest rejection class here.
- quote: "duplicate PRs are the most common pattern, affecting 142 PRs (23%)"

### [2606.13468](https://arxiv.org/abs/2606.13468) Understanding the Rejection of Fixes Generated by Agentic Pull Requests
- finding: 46.41% of agent fix PRs rejected; in 306 sampled, 17.3% closed for inactivity, 7.5% agent failure, 6.9% CI, 5.6% incorrect fix, 49.3% "Others".
- evidence: weak - kappa 0.605, half the sample unclassified.
- mini-ork: not-applicable.

### [2605.22534](https://arxiv.org/abs/2605.22534) Why Are Agentic Pull Requests Merged or Rejected?
- finding: Of 353 inspected rejected PRs only 35.7% show clear agent failure, 31.2% workflow causes, 33.1% no observable rationale.
- evidence: medium - 717 manual cases, kappa about 0.90; public repos.
- mini-ork: adapt (#5, lane rewards). Keep an explicit "unattributed" outcome and never feed it or workflow closures into GRPO/bandit rewards as a lane failure.
- quote: "rejection outcomes substantially overstate agent error: only 35.7% of rejected PRs reflected clear agentic failures"

### [2612.23351](https://arxiv.org/abs/2612.23351) Same Issues, Different Fixes: Code Quality in LLM-Generated and Human-Written Patches
- finding: Test-passing LLM patches raise per-function cyclomatic complexity more than the matched human patch in 65.2% of instances (17.2% the reverse), 7 models, 3 Python repos.
- evidence: medium - paired design; different solved subsets per model, static metrics only.
- mini-ork: measure. A complexity delta could be a shadow tiebreaker in best-of-N among candidates that pass; never a correctness verdict.
- quote: "LLM-generated patches increase per-function cyclomatic complexity more than the matched human patches in 65.2% of instances"

### [2602.01465](https://arxiv.org/abs/2602.01465) Agyn: A Multi-Agent System for Team-Based Autonomous Software Engineering
- finding: Manager/researcher/engineer/reviewer team scores 72.2% on SWE-bench 500 vs 71.8% for single-agent baselines of the same model family.
- evidence: weak - leaderboard comparison across different harnesses, no cost, no CI, vendor.
- mini-ork: not-applicable.

### [2612.34508](https://arxiv.org/abs/2612.34508) Who Guards the Gatekeepers? Human Oversight in Open-Source Development with AI Coding Agents
- finding: Research design only; no results beyond agent-identification precision (88-100%).
- evidence: weak - proposal.
- mini-ork: not-applicable.

### [2612.22849](https://arxiv.org/abs/2612.22849) Auditing the Winner: An Upper Bound on What Critic Disagreement Adds Beyond the Selector on SWE-Agent Trajectories
- finding: 35% and 45% of critic-committed trajectories are silent failures (41 and 114 instances). Panel disagreement adds -0.076 and -0.022 AUROC over the selector (CIs include 0); post hoc, one strong judge's score adds +0.17 [+0.10, +0.25]. Seven instrument bugs each produced a plausible false result, including a judge that emitted 3 values so best-of-16 became first-draw.
- evidence: medium-strong - preregistered, executed gold, repo clustering; small n, weak reward-model panel, the judge result is post hoc.
- mini-ork: adopt (#2, #10, #1). Before trusting any instrument require that its statistic can move: flag 0%/100% rates, run the reference solution through the harness first, log the best-of-N chosen-index histogram. Do not build an escalation trigger on lens disagreement; test a single strong judge as veto.
- quote: "a rate of exactly 0% or 100%, or a statistic that cannot move, is an instrument, not a result"

### [2610.36010](https://arxiv.org/abs/2610.36010) CIVER: Causal Intervention Verification for Reliable Code Review
- finding: Scoring a critique before and after a targeted repair (and after an unrelated edit) gets 77% pairwise accuracy at telling defective code from repaired.
- evidence: weak-medium - trained scoring modules (not reproducible with CLI lanes), re-implemented baselines.
- mini-ork: adapt (#1), idea only; the executable form is my extrapolation, not tested in the paper. A reviewer veto counts when its repro test fails on the patch, passes after a minimal repair of the claimed defect, and is unchanged by an unrelated edit.
- quote: "CIVER achieves 77% accuracy in distinguishing defective code from its repaired counterpart in matched pairs"

### [2611.23817](https://arxiv.org/abs/2611.23817) Metrics-in-the-Loop: Complexity Feedback Reshapes Agent-Written Code
- finding: In-run complexity reports lower the complexity-erosion index 7.8-24.6 points (pooled) with no detectable correctness change. A reminder with no measurements (placebo arm) alone lowered erosion by 0.133-0.383 on SlopCodeBench.
- evidence: medium-strong - placebo control, paired CIs, 4 models, 3 benchmarks; Python, one harness.
- mini-ork: adapt (#4, #11). Every test of an injected lesson or feedback needs a reminder-only placebo arm; here the placebo often outweighed the measured content. Complexity feedback itself does not help correctness.
- quote: "The reminder alone lowers E10E_{10} on SlopCodeBench by 0.133"

## Reader's top 6
**1. Merge-time pairwise check on real lineage, then joint tests** (2610.04779, 2611.00314, 2604.03551; #7)
- Mechanism: at node end and before merge, run `git merge-tree` of the run's HEAD against origin/main and every live `wt/` branch. A textual conflict is REFUTED for integration. A clean merge with overlapping lineage or claims gets both tasks' tests run on the merged tree; otherwise semantics stay UNVERIFIED. For overlapping kickoffs, serialize or name one interface owner.
- Effect: 47.3% of textual conflicts had disjoint authored files; joint pass for Opus 4.8 fell 62% to 16% on contradictory pairs; owned runs passed 61% vs 29% (association).
- Cost: replay median 0.02 s, plus one test run per risky pair.
- Risks: N-branch growth; flaky tests read as conflicts. Disagreement: none; the conflict rates are from selected or stratified samples, not prevalence.

**2. Placebo, matched-budget, same-session A/B for lessons, directives, panels and self-edits** (2611.23817, 2611.17610, 2612.15580, 2612.04570; #4, #10, #11)
- Mechanism: arms are (a) baseline, (b) placebo of equal length (reminder only, or an irrelevant lesson), (c) treatment. Interleave them in one session, match measured tokens, repeat, and audit the verdict parser on each arm's outputs. Promote only when (c) beats (b). Apply first to the 18 live unvetted directives.
- Effect: placebo alone moved the erosion index by 0.133-0.383; a parser fix turned -5.4 points into +0.4; same configurations drifted more across runs than their intervals.
- Cost: about 3x runs per candidate.
- Risks: low power on a small probe set. Disagreement: none.

**3. Instrument-health preconditions before any shadow gate is enforced** (2612.22849, 2612.04570; #2, #1, #9)
- Mechanism: an instrument is not eligible until its statistic has moved on real data (not 0% or 100%), a known-good reference passes and a known-bad fails through the same harness, and selectors show a non-degenerate chosen-index histogram. Failures are labelled harness, not code.
- Effect: seven bugs each produced a publishable-looking number, five pointing toward the hypothesis.
- Cost: small fixtures per instrument.
- Risks: this is necessary, not sufficient; it gives no false-accept rate. Disagreement: none.

**4. Test the lens panel against one strong reviewer; do not escalate on disagreement** (2612.22849, 2611.23283, 2609.04217, 2606.13003; #10)
- Mechanism: on the frozen probe set with executed gold, compare panel vs single strong reviewer at equal tokens; count only executable-confirmed findings. The LLM still only vetoes.
- Effect: disagreement added nothing (-0.076, -0.022 AUROC); a strong judge added +0.17 post hoc; single-agent review used 3.7k vs 35k tokens.
- Cost: one A/B campaign.
- Risks: these panels are weak or same-model, not heterogeneous families. Partial disagreement: 2611.23283's panel had more fully accurate comments; 2611.09798 and 2610.17471 find teams help generation.

**5. Spend cheap lanes on planning and exploration, not implementation or verification** (2610.17471; #6)
- Mechanism: parallel cheap explorers return findings to a strong planner; one strong implementer writes and checks. Run as a routed recipe variant against the current cascade.
- Effect: +5.6% reward, -22.2% cost vs delegating all stages; cheap implementers fell below solo.
- Cost: one recipe variant and an A/B.
- Risks: one benchmark family (program rebuilding). Disagreement: 2611.33893 finds parallelism mostly adds cost outside hard tasks; 2610.08647 parallelizes implementation and reports speedups.

**6. Fresh session instead of long resume when a node plateaus** (2611.33893; #6)
- Mechanism: if verifier signal or tree diff stops improving for a set window, end the session and start a new one from the current tree with kickoff plus failing evidence.
- Effect: faster early progress than resumed sessions (small margin, 0.3-0.7 points in the first hour for GPT-5.6 Sol); closed most of a gap to multi-agent on one task.
- Cost: low; re-exploration tokens.
- Risks: weak evidence (1-3 runs); loses context. Disagreement: 2610.08647 gains by forking shared context to avoid re-exploration.
