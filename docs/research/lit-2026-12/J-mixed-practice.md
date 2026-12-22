# Reader notes: J-mixed-practice

Written by a model reader from trimmed full texts, not checked line by line. Claims the main report relies on were re-checked against the papers; for the rest, open the paper before acting on a number.

### [2606.13174](https://arxiv.org/abs/2606.13174) TellOnce: Correcting Coding Agents Once, Improving Their Future Actions
- finding: User corrections are compiled into scoped, revisable rules plus execution-time checks. Preference violations fell 19.3-42.3 points on ClawArena and 3.0-22.9 on MemoryArena with broadly similar task scores (3 models: GPT-5.6 Luna/Sol, Haiku 4.5). In the ablation, "final repair" added 2.1-5.2 points; Sol MemoryArena went 16.9 (all rules as text), 14.1 (selected text), 13.6 (before repair), 12.6 (full).
- evidence: medium - two benchmarks and three models with spread reported, but the users are simulated and the extra compute is not matched.
- mini-ork: adapt (#4). For each of the 18 unvetted directives, require a scope plus either a deterministic check or an explicit "guidance only" label. Inject only the scoped ones, and run checkable ones as a veto at node end with one repair round.
- quote: "TellOnce reduces violations by 19.3–42.3 percentage points on ClawArena"

### [2608.09290](https://arxiv.org/abs/2608.09290) OpenCodeReview: Determinism over Non-Determinism for Cost-Effective Agent-Based Code Review
- finding: Rule-guided dispatch, bounded tools and a delete-only reflector that sees only the diff gave SEM-F1 up to 2.17x higher with 5-15x fewer tokens than Claude Code /code-review on 200 PRs. With Opus 4.6: precision 33.9% vs 7.2% and 385K vs 5,664K tokens, but recall was lower (20.0% vs 28.9%).
- evidence: medium - large, expert-validated ground truth (1,505 comments), but vendor's own system, LLM-judge matching and no component ablation in the text I searched.
- mini-ork: adapt (#10, #6). A reviewer filter that may only delete findings directly contradicted by the diff matches our veto-only doctrine. Measure it on our lens panel, and do not assume the precision gain keeps recall.
- quote: "up to 2.17× higher SEM-F1 and 5–15× fewer tokens."

### [2609.30328](https://arxiv.org/abs/2609.30328) When Is a Multi-Agent Code Judge Actually Grounded?
- finding: A solver/proposer/checker pipeline asked identical questions about both solutions on 76.6% of comparisons, and the checker agreed with 80.7% of claims. It reached 4.4% accuracy vs 43.7% for the same model asked directly. Gating out identical-question cases raised accuracy 20.7 to 36.9% at about half coverage, still below the direct judge (73.4% where it answers all).
- evidence: medium - 54 cells and about 2,000 comparisons, but small Qwen3 judges only.
- mini-ork: measure (#10, #2). Log for each review panel whether its checks differ between candidates and how often the checker agrees. Treat identical checks as UNVERIFIED, and keep a single-strong-reviewer control arm.
- quote: "it declares the two solutions equally good on 78 to 95% of comparisons, reaching 4.4% accuracy where the same model asked directly reaches 43.7%"

### [2611.04367](https://arxiv.org/abs/2611.04367) Do Coding Agents Follow AGENTS.md? The Effect of Policy Wording on Instruction Compliance
- finding: On 86 tasks and four harness-model pairs, conditional wording was followed less than direct or explanatory wording (Opus 5 on Claude Code: 78.0% / 77.2% vs 64.2%). The best style did not transfer: the spread across styles was 14 to 54 points, and Qwen3-Coder-Next stayed below 1.5% in every style.
- evidence: medium - controlled with Holm correction, but one policy (a marker comment), one text per style, 10 repos.
- mini-ork: adapt (#4). Phrase injected directives as unconditional imperatives; apply the condition in the selector, not in the prompt text. Measure compliance per lane before trusting any directive.
- quote: "compliance was 78.0% and 77.2% for Prescriptive and Explanatory but only 64.2% for Conditional"

### [2610.33129](https://arxiv.org/abs/2610.33129) Speculative Forking: parallel exploration for repository environment setup
- finding: Racing different planned setup routes, and preparing a repair while a long command runs, raised success over the best baseline by 6.4-12.0 points and cut time 22.4-41.6% (334 tasks, 3 models). On DeepSeek: sequential 22.2%, naive best-of-N 24.8%, planned diverse routes 29.9%, plus command speculation 30.8%.
- evidence: medium - paired tests with p<0.005, single benchmark, wall-clock only, API cost higher.
- mini-ork: measure (#6, #9). If best-of-N is used, make candidates differ by a planned route (different assumption), not by re-sampling. Command-level speculation is not worth it for us.
- quote: "a gain of 6.4 to 12.0 percentage points."

### [2611.33098](https://arxiv.org/abs/2611.33098) Delegent: A Multi-Agent Harness That Reduces Cost without Sacrificing Performance
- finding: A frontier lead that delegates tool-heavy legwork to small local models spent 33-44% of the frontier cost on SWE-bench Pro and DeepSWE with the same solve counts (for example 63/75 vs 63/75). Savings shrink on short tasks (about 60% relative cost under 25 calls, and 11% of those cost more). Opus 5.5 saved less (to 69%); DeepSWE median time rose 25 to 38 minutes.
- evidence: medium - cached baseline and three coding sets, but small samples (50-75), solve-count parity only, SLM compute not fully priced.
- mini-ork: measure (#6). For long implementer sessions, test an instruction that delegates locating, reproducing and test-running to a cheap lane. Compare total cost against a cached baseline.
- quote: "frontier cost falls by more than half in eight of nine evaluations while task performance holds."

### [2612.13801](https://arxiv.org/abs/2612.13801) MiniMax Code: Harness Engineering for Agent Efficiency
- finding: One model in eight harnesses over 230 tasks: the top six were within 1.31 points but spent 20.68M to 48.23M tokens per task. The paper gates any saving on non-inferior quality (95% CI above baseline minus a margin). Its pre-delivery check copies goal and criteria from stored state to the reviewer instead of the coordinator retyping them.
- evidence: weak to medium - vendor report on its own harness; many claims, few controlled comparisons of single mechanisms in what I read.
- mini-ork: adapt (#2, #11). Use a pre-declared non-inferiority margin as the promotion rule for cost-only harness edits, instead of "zero regression" on a noisy set. The stored-criteria handoff to the reviewer is a cheap anti-drift rule.
- quote: "Savings count as valid optimizations only when the 95% CI stays above Q0−ε."

### [2607.04697](https://arxiv.org/abs/2607.04697) AI Agent Pull Requests on GitHub: Frequency, Structure, and Merge Conflict Rates
- finding: Replaying 716 pairs of concurrently open agent PRs gave textual conflicts of 19.8% for same-agent pairs (119/601) and 41.7% for cross-agent pairs (48/115). modify/delete was 26.8% of conflict reports, and 84.4% of conflicted files were source.
- evidence: medium - direct merge-tree replay with intervals, but cross-agent sample is small, uncontrolled, and textual conflicts only.
- mini-ork: adapt (#7). Run `git merge-tree` between live worktree branches at node boundaries, not only claim checks at creation; our mixed-lane setup resembles the higher-conflict stratum (association only). It does not detect semantic conflicts.
- quote: "Cross-Agent Pairs (115 evaluatable out of 122): 41.7% textual conflict rate"

### [2611.09802](https://arxiv.org/abs/2611.09802) When Instruction Files Go Stale: Documentation Debt and Hidden Cost in Coding Agents
- finding: 732 runs, 3 stale instructions, 2 Claude models. The stale test command collected zero tests yet was reported as success because output was piped through tail/head (64 of 80 stale runs had such a call). 19 of 40 Sonnet stale runs first "verified" with a test run that ran no tests, vs 0 of 40 corrected. Fix rates did not change (p=1.0); no run repaired the file.
- evidence: medium - controlled three-arm design, but only 3 cases, one vendor, one harness.
- mini-ork: adopt (#3, #9). Three cheap checks: flag non-existent paths in AGENTS.md/CLAUDE.md/directives at run start, set pipefail in verifier shells, and grade "0 tests collected" as UNVERIFIED/harness fault. Also never count an agent's test call as verification without a nonzero test count.
- quote: "19 of Sonnet’s 40 stale runs first checked their fix with a test run that ran no tests, against none of its 40 corrected runs."

### [2611.05650](https://arxiv.org/abs/2611.05650) Attributing Agent Failures to Their History Needs an Executed Counterfactual
- finding: Cause claims should come from executed interventions on restored states with a measured replay certificate. Hash-identical snapshots restored into identically seeded processes agreed with each other 24/24 yet differed from the live run in 9 and 20 of 24; restoring the random-stream position fixed it. A taxonomy "concentration" result was an artifact of benchmark construction (adjusted OR 1.15, CI 0.627-2.016).
- evidence: weak to medium - position paper with two small model-free or non-evaluable measurements.
- mini-ork: adapt (#5, #3). Mark LLM-judge failure attributions as hypotheses. Promote one to fact only after a replay from checkpoint with that factor changed, with replicated unchanged-control runs beside it, since hosted models cannot replay exactly.
- quote: "agreed with one another in 24 of 24 states while differing from the live continuation in 9 and 20 of 24."

### [2612.33685](https://arxiv.org/abs/2612.33685) Diluted, Not Removed: How System Limits Slow Down AI Coding Agents
- finding: 2,199 runs: the model wait is 65-78% of small runs, so only part of a machine slowdown reaches wall time (50% machine cost shows as 10-15%). The kernel can OOM-kill the agent itself with no message, and a child cgroup for tools prevented it. Throughput stops growing near 4 agents per vCPU, and printed slow test times made a small model do extra work (2.1-2.6x run time).
- evidence: strong for its scope - kernel traces, confirmatory reruns on other machines; small tasks.
- mini-ork: adapt (#9, #6). Record OOM/process-limit kills from cgroup or exit signal and classify them as environment faults, not code failures. Cap concurrent nodes by CPU if placed on shared boxes.
- quote: "The kernel can kill the agent itself, and the user gets no message."

### [2611.21056](https://arxiv.org/abs/2611.21056) Evaluation-Free Recursive Self-Improvement for Coding Agents (Elite)
- finding: Implementing 7 hypotheses from one parent and merging mechanisms, with only structural/operational gates, took DeepSeek-V4-Flash from 60.0% to 85.6% on a 60-task Pro subset (DGM 86.7%, HGM 88.3%, which use task feedback), with better transfer to Verified/Polyglot.
- evidence: weak to medium - 3 runs, small task subsets, very large gains from a weak starting scaffold, downstream scores fluctuate across accepted updates.
- mini-ork: not-applicable (#11). Accepting edits without outcome evaluation conflicts with our doctrine. The one borrowable idea is integrating compatible mechanisms from several sibling edits, still behind our promotion gate.
- quote: "Elite improves Pro performance from 60.0% to 85.6%, slightly below DGM and HGM at 86.7% and 88.3%"

### [2610.15093](https://arxiv.org/abs/2610.15093) TurnCost: Turns, Not Observations: Cache-Aware Loop Engineering for Coding Agents
- finding: Over 600 published trajectories, median tool observation was 118-286 tokens; turn count explained 84% of log-cost variation and observation size 4%. Flat pricing overstates loop cost about 7.1x under near-ideal caching. Guided truncation led to narrowing the query next in 76.9% of cases vs 44.0% for bare truncation.
- evidence: medium - reproducible, but cost is reconstructed, the turn relation is partly mechanical, and capped runs were excluded from the corpus.
- mini-ork: measure (#6). Rank cost work by turns, not by log trimming; price with cache read rates in our cost meter. Any truncation we do should say what was cut and how to retrieve it.
- quote: "Turn count accounts for 84% of the variation in log trajectory cost and observation size for 4%"

### [2611.29242](https://arxiv.org/abs/2611.29242) Edit-Induced Dependency Mismatch: Propagation Omissions, Recovery, and Evaluation Blind Spots
- finding: A human audit of 2,879 runs found unadapted consumers left at the end in 16.4% of runs (10.1% undisputed), including passing runs. A post-edit prompt to re-check changed dependencies one by one cut terminal omissions to 2.4%, vs 9.6% for a generic correctness/test check and 10.1% baseline, with success +1 point.
- evidence: strong to medium - large same-checkpoint intervention with matched budget and blinded audit; one model (DeepSeek-V4-Flash) and one corpus, and the authors exclude broad causal claims.
- mini-ork: adopt (#8, #1). Replace or add to the generic "review and test" step in implementer and reviewer prompts with the targeted re-derivation prompt, then A/B it on our frozen probe set. It is one sentence of prompt and it can only veto.
- quote: "The corresponding run shares are 10.1% for normal continuation, 9.6% for general checking, and 2.4% for explicit dependency review."

### [2612.10099](https://arxiv.org/abs/2612.10099) Effort Reallocation in Self-Verifying LLM Agent Teams
- finding: Under stop-at-first-accept, false accepts forfeit attempts, mostly on hard tasks (at false-accept rate 0.3, a 50%-solve task forfeits 23% and a 5%-solve task 85%). On 4,080 attempts: execution-only verifier sensitivity 1.00 / false-accept 0.72; schema 0.71; same-family judge 0.83/0.47; cross-family judge 0.83/0.43. Error rates depended on the agent scaffold.
- evidence: strong for the accounting (closed form, planted-log checks, gold-graded logs); the rates are from ScienceAgentBench, not code repair.
- mini-ork: adopt (#1, #2, #6). Build a log-and-replay audit: keep attempts past first accept on a gold-labelled set, grade every verifier rung, and report sensitivity and false-accept per lane with CIs. Then replay stop rules and enforcement choices offline.
- quote: "our agents’ verifiers accepted 43–72% of benchmark-wrong attempts, at rates that depended on the agent’s scaffold"

### [2612.04274](https://arxiv.org/abs/2612.04274) What Survives Preregistered Testing in Multi-Agent Handoffs?
- finding: Across seven preregistered layers, interface effects (brief vs full, structured vs summary) flipped sign across root sets, and the confirmatory +17 point structured>summary result came from empty summaries. With genuine summaries it was -7.6. A GPT-5.6-luna orchestrator that answered instead of delegating produced that model's contrasts. In the finite development study, local-only checks and concatenation left 12 hard violations on 36 roots, global checks left none.
- evidence: strong on methodology (preregistered, frozen, replications); synthetic conditional-constraint tasks and small models.
- mini-ork: adapt (#7, #11). Verify the merged result against all kickoff conditions jointly, not per node. Add manipulation checks (was the handoff non-empty, did delegation happen) before crediting any prompt or harness edit, and test on fresh task sets.
- quote: "Concatenation and local-only checking delivered 12 hard violations on 36 roots"

### [2612.05657](https://arxiv.org/abs/2612.05657) HarnessTax: cost and success across production coding-agent harnesses
- finding: Eight models in three harnesses (11,887 runs): at similar success, cost differed by median 1.33x and up to 5.1x. Codex subagents raised cost 3.0x (10-24x at max effort) with no detectable success gain; a 2,000-token tool-output cap lowered cost; earlier compaction raised cost 1.47-1.70x and lowered success 13-24%.
- evidence: strong to medium - controlled one-component changes with tests; public benchmarks, possible contamination.
- mini-ork: adopt (#6). Turn off subagents in lane CLIs by default, do not lower compaction thresholds, and cap tool output where the CLI allows. Verify each with our own cost meter, since this conflicts with Delegent only in who the subagent is (same frontier model vs cheap model).
- quote: "Enabling subagents increases cost by 3.0× at high effort and 10–24× at max effort"

### [2610.26632](https://arxiv.org/abs/2610.26632) When the Harness Decides Success: State That Cannot Be Re-Observed
- finding: Truncating context cost nothing when a fact could be looked up again (100%) but fell to 7.5% (15/200) when it could not, a 92.5 point difference in penalties (90% CI 89.5-95.5). On 4 ARC-AGI-3 games, summaries plus a note-taking sentence recovered 86% of a 63-point gap, without the sentence 43%.
- evidence: medium - preregistered probe with replication; ARC part is one run per cell.
- mini-ork: adapt (#3, #6). In node handoffs and resume, persist facts that cannot be re-derived from the tree (one-shot command output, decisions, flaky observations) and let the rest be re-read. The one-line "restate what you carry forward" instruction is cheap to add to long sessions.
- quote: "truncating the context window costs a low-cost reasoning model nothing in success when a needed fact can be looked up again"

### [2612.08852](https://arxiv.org/abs/2612.08852) Specialize by Subtraction: Deployment-Specific Configuration of Coding Agents
- finding: Cutting Claude Code to Bash/Read/Edit/Write lowered recorded charges 24.2-48.5% on Terminal-Bench with completion unchanged or higher, and Codex 23.2% on SWE-bench Verified; held-out Pro was 15.0% with a CI of -26.3 to 39.3. Removing Write, or trimming guidance, cost more and completed less.
- evidence: medium - paired full-run costs, small samples; held-out result is not significant.
- mini-ork: adopt (#6). Give each node type a fixed minimal tool set in the lane invocation, chosen from recorded tool calls, with TaskStop kept alongside Bash. Re-check completion on a frozen set before fixing it.
- quote: "it lowers recorded charges with similar observed completion rates."

### [2611.01334](https://arxiv.org/abs/2611.01334) The Verifier Is Part of the Simulator: Evidence-View Gaming
- finding: With data and verifier frozen, letting an optimizer pick which evidence summary to admit under a decisiveness score wrongly rejected all 1,500 in-library cases; requiring four prescribed views to agree gave 1,435 correct, 3 wrong, 362 abstain. A single fixed fine view beat agreement on the second benchmark (900/900).
- evidence: medium - large preregistered simulated benchmarks; equation discovery, not code; exact score maximization is an upper bound on an LLM's behaviour.
- mini-ork: supports-existing (#1, #2). The agent must not choose which tests, scope or view produce the verdict: fix the verification command and scope before the implementer runs. Do not reward verifiers or lanes for being decisive over abstaining.
- quote: "exact score maximization then wrongly rejects all 1,500 in-library episodes."

### [2611.03384](https://arxiv.org/abs/2611.03384) Can We Stop the Backtest Yet? Anytime-Valid Promotion Tests for Adaptive Research Agents
- finding: An e-value "wealth" promotion rule stayed valid under continuous peeking and an adaptively growing candidate set: 0 false family promotions in 3,000 null paths (upper bound 0.128%) vs 94.5% for repeated p<.05. Power at its target effect was 70.1% with a median 2,327 observations.
- evidence: strong for the statistics (proof plus simulation); finance application, and the price is large sample size.
- mini-ork: adapt (#2, #11). Use an e-process per candidate (instrument to enforce, or harness edit to promote) with a wealth budget split across candidates, updated per paired outcome. This lets us peek after every run without inflating false promotions. With our n it will often stay undecided, which is the honest answer.
- quote: "Repeated p<.05p<.05 | 94.5 [93.6,95.3]"

### [2611.06606](https://arxiv.org/abs/2611.06606) Verifier-Guided Self-Consistency
- finding: Step-level trained verifiers guide token-level resampling on math and reasoning benchmarks, raising average accuracy to 61.9-63.1% vs 60.8% for the best beam-search variant, with 1.5-4B generators.
- evidence: medium for its setting.
- mini-ork: not-applicable. It needs a trained process reward model and decode-time control, neither of which closed CLI lanes provide.

### [2612.10757](https://arxiv.org/abs/2612.10757) Best-of-N Selection with Discrete Judges
- finding: With discrete scores, best-of-N saturates at the quality of the top score level; in simulation, moving the top threshold alone gained 0.93 SD at equal judge calls, and the diagnostic is Nq (candidates times top-score rate). With a real judge, strictness moved the top-score rate from 0.768 to 0.111. Unweighted judge agreement was a poor guide to rubric choice.
- evidence: medium - theorem plus simulation; real-judge agreement with the model is limited.
- mini-ork: measure (#1, #10). For best-of-N selection, log the share of candidates getting the top verdict; if Nq is well above 1 the selector is picking at random among ties, so add a finer tie-break (more test evidence) rather than more candidates.
- quote: "adjusting the top-score threshold improves selected quality by 0.93 standard deviations without additional judge calls."

### [2612.32253](https://arxiv.org/abs/2612.32253) The Road to Merge: predictors of acceptance for agent-authored PRs
- finding: 65,745 agent PRs: LightGBM predicted merge at AUC 0.84, rejected PRs stayed hard (F1 about 0.63), performance fell on unseen agents. Larger changes and longer titles and descriptions were associated with lower merge odds.
- evidence: medium as an observational study.
- mini-ork: not-applicable. Merge outcome is not correctness, and the factors are correlational.

### [2607.06184](https://arxiv.org/abs/2607.06184) What Resolve Rate Hides: Trajectory Structure Diagnostics (TraceProbe)
- finding: Deterministic trajectory detectors over 2,500 runs: search loops appeared in 56.1% of failed vs 41.1% of resolved runs, re-read churn 44.7% vs 34.0%. "No formal tail validation" was more common in resolved (63.2%) than failed (58.2%). Several signals weakened under task-fixed controls.
- evidence: medium - large corpus with controls; authors limit claims to inspection.
- mini-ork: measure (#3, #6). Log search loops and re-read churn as shadow telemetry for early-stop research. Do not enforce on them, and do not enforce "must end with a validation command".
- quote: "Insight anti-patterns act mainly as corpus-level difficulty clues, with search loops the most stable"

### [2611.04320](https://arxiv.org/abs/2611.04320) Planning-Coding Separation in LLM-Based Code Generation
- finding: Cross-model planner-coder pairs matched or beat same-model pairs in 27 of 44 cases (61.4%); a strong planner let much smaller coders match (GPT-5.6-Sol plan + Qwen3.8-27B coder 71.05 vs 66.86 for Sol alone on LiveCodeBench).
- evidence: medium for self-contained problems; no repository tasks.
- mini-ork: supports-existing (#6). Planner-on-strong-lane, implementer-on-cheap-lane is reasonable; it says nothing about repo-scale work.
- quote: "27 of 44 pairs (61.4%) achieve equal or better performance."

### [2611.38759](https://arxiv.org/abs/2611.38759) SWE-Team-Bench: coding-agent teams over personal workspaces
- finding: In 250 scenarios, 63-81% of each frontier team's workflow-complete runs (reviewed, approved, CI-signed) shipped a patch the official harness did not resolve. Best harness resolve was 35.2%; crediting workflow completion would overstate success 2.2-3.9x.
- evidence: medium - official harness grading, but reduced fixtures, one run per scenario, and test records that do not execute the suite.
- mini-ork: supports-existing (#3, #1). Approvals and process receipts must never raise a verdict; report process compliance and executed correctness as separate axes.
- quote: "63–81% of each frontier team’s workflow-complete runs ship a patch that the harness does not resolve."

### [2605.07248](https://arxiv.org/abs/2605.07248) PaT: Planning-after-Trial
- finding: Try directly first and call a planner only when generated tests fail: an 8B generator with a 32B planner was within 1 point of 32B alone (87.39 vs 88.37) at 0.31 relative cost. A plateau rule stops recursion when pass count stops rising.
- evidence: medium for function-level benchmarks with self-generated tests.
- mini-ork: measure (#6). Two arms worth testing on simple tasks: skip the plan node until a first attempt fails, and stop retries when the passing-check count does not strictly increase. Our kickoff-fidelity needs may argue against the first.
- quote: "while reducing the relative cost to just 0.31."

### [2612.01434](https://arxiv.org/abs/2612.01434) Review by exception (ironies of reviewing agent-written code)
- finding: Position paper: replace per-change human review with automated acceptance for authorized change classes, and keep humans for "protected artifacts" (specs, tests, build pipeline, permissions) and class definitions. No new measurements.
- evidence: weak - argument and historical analogy only.
- mini-ork: supports-existing (#2). Risk tiers and protected paths already follow this. The extra idea is to turn enforcement on per change class, not globally, and to audit a sample of auto-accepted changes.

### [2603.11078](https://arxiv.org/abs/2603.11078) CR-Bench: Real-World Utility of AI Code Review Agents
- finding: 174 verified / 584 defect instances. A Reflexion "find what you missed" loop raised recall (GPT-5.2 27.01% to 32.76%) but cut signal-to-noise from 5.11 to 1.95 (GPT-5-mini 2.89 to 0.91). Precision stayed at or below 5.10%.
- evidence: weak to medium - LLM-judge matching, two agents, two models.
- mini-ork: measure (#10). Any second "find more" pass must be scored on noise as well as recall; recall-only panel metrics will flatter it.
- quote: "With an SNR of 5.11, it can maintain high developer trust by minimizing the frequency of false alarms."

### [2610.25899](https://arxiv.org/abs/2610.25899) SWE-Residual: Evaluating Starting-State Robustness of Coding Agents
- finding: Given only the request and a previous agent's submitted-but-failing state (198 states), five frontier agents lost 20.6-53.5 points vs clean start. They kept 86.4-98.6% of the predecessor's lines and rarely touched left-out files (6.7-15.0% vs 40.5-47.9% from clean).
- evidence: strong to medium - matched tasks, five models, hidden tests; two benchmarks.
- mini-ork: adopt (#6, #8). On retry or resume after a REFUTED verdict, do not hand the next agent the old tree as blind continuation. Run a fresh clean-base attempt as a sibling, or give the exact failing evidence and require a requirement-by-requirement re-check of the kickoff. Our existing blind-retry control arm should record which start state it used.
- quote: "success drops by 20.6–53.5 percentage points on DeepSWE"

### [2611.18443](https://arxiv.org/abs/2611.18443) HerAgent: Block-Level Checkpointing Harness for Environment Setup
- finding: Block-level checkpoints with a final clean replay reached 90.7% on SetupBench. Without writing live repairs back into the replayable script, forward success 66.7% fell to 37.0% on replay (final 25.9%). Whole-script regeneration gave 46.3%.
- evidence: medium - ablation with one benchmark subset of 54 repos.
- mini-ork: adapt (#9). Any environment fix an agent makes during a run (installs, env vars, cwd) must be written back to the node setup script, and the verifier should run from a clean replay of it. Otherwise "works here" is not reproducible and later reads as a code failure.
- quote: "This final replay prevents HerAgent from accepting a setup that only worked because of unstated side effects from live repair"

## Reader's top 6
**1. Labelled log-and-replay audit of the verifier stack (2612.10099; with 2612.10757, 2609.30328).**
- Mechanism: on a gold-labelled task set, log M attempts per task per lane without stopping at accept. Grade each attempt once with the hidden gold grader and once with every verifier rung. Report sensitivity and false-accept rate per rung and per lane, then replay stop, retry and enforcement rules on the logged verdicts.
- Effect: verifiers there accepted 43-72% of wrong attempts; execution-only checks had sensitivity 1.00 but false-accept 0.72; a cross-family judge had 0.83/0.43.
- Cost: attempts times lanes of model spend once; replay is free.
- Risks: needs hidden gold tests (SWE-bench fits); rates do not carry to a new scaffold or lane; retries that see earlier failures break the independence assumption.
- Disagreement: 2609.30328 shows added LLM judging stages can be far worse than one direct judge.

**2. Targeted post-edit dependency re-derivation (2611.29242).**
- Mechanism: after each edit (or at implementer end), prompt: "Based on the code before and after the edit, check which existing dependency relationships or prior judgments have changed as a result of this edit. Review the changes one by one."
- Effect: terminal omissions 10.1% to 2.4% (generic check 9.6%), success +1 point, 2,879 runs per arm.
- Cost: one prompt and extra turns up to a matched token cap.
- Risks: one model and corpus; audit-defined outcome; success gain is tiny.
- Disagreement: none directly; 2610.15093 implies extra turns are the main cost driver.

**3. Vacuous-verification and stale-path guards (2611.09802; 2612.33685; 2611.18443).**
- Mechanism: at run start, check that paths and commands named in instruction files and directives exist. Run verifier shells with pipefail. Parse the test count; zero collected or an OOM/signal kill becomes UNVERIFIED with an environment attribution. Write live environment repairs back into setup and replay clean.
- Effect: 19/40 stale runs "verified" with no tests vs 0/40; HerAgent without patch-back fell to 37.0% replay success from 66.7% forward.
- Cost: deterministic, near zero.
- Risks: agents hide errors with 2>/dev/null, so rely on the verifier's own run, not the agent's. The four safeguards in 2611.09802 were not evaluated.

**4. Do not blind-continue failed work (2610.25899).**
- Mechanism: on retry after REFUTED, either start a sibling from the clean base, or pass the failing evidence and require a kickoff-criterion-by-criterion audit, including files the predecessor never touched.
- Effect: inherited failing work cost 20.6-53.5 points; agents kept 86.4-98.6% of inherited lines.
- Cost: a clean retry repeats work.
- Risks: the paper tested blind continuation only, so the evidence-carrying variant is my proposal and needs A/B. Very close states may be cheaper to repair.
- Disagreement: 2611.18443 favours keeping a validated prefix, which applies to checked environment blocks, not unchecked patches.

**5. Anytime-valid promotion for gates and harness edits (2611.03384; 2612.13801, 2612.04274).**
- Mechanism: each candidate (shadow instrument to enforce, or harness edit) gets a share of a fixed error budget and an e-process, a running product of bets on paired outcomes. Promote only when it crosses 1/share. Pre-declare the metric and a non-inferiority margin, and add manipulation checks (the change actually fired, the handoff was non-empty).
- Effect: 0 false promotions in 3,000 null paths vs 94.5% for repeated p<.05.
- Cost: slow; median 2,327 observations for their weak effect.
- Risks: at our volumes most candidates stay undecided; clipping and bet sizes must be fixed in advance; tasks must be fresh draws (2612.04274 saw sign flips across task sets).

**6. Cut per-run waste in lane configuration (2612.05657, 2612.08852; 2611.33098).**
- Mechanism: per node type, pass a minimal tool list (Bash, Read, Edit, Write, TaskStop), disable same-model subagents, cap tool output (about 2,000 tokens with a retrieval hint), and leave compaction late.
- Effect: 24.2-48.5% lower charges at similar completion; same-model subagents cost 3.0x with no detectable gain; early compaction lost 13-24% success.
- Cost: configuration plus one paired check.
- Risks: held-out saving was not significant (15.0%, CI -26.3 to 39.3); CLI flags differ per lane.
- Disagreement: 2611.33098 saves frontier cost by delegating to cheap models, so the rule is about which model the subagent runs on; 2610.15093 says observation size matters far less than turn count.
