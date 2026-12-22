# Reader notes: F-cost-routing

Written by a model reader from trimmed full texts, not checked line by line. Claims the main report relies on were re-checked against the papers; for the rest, open the paper before acting on a number.

### [2610.22732](https://arxiv.org/abs/2610.22732) TokenEconomizer: experience-driven black-box cost control for coding agents
- finding: External controller (repo micro-skills, tool pruning, failure-loop guard) cut cache-aware cost 18.4-30.9% across 5 agent-model settings on 277 SWE-bench tasks, 3 seeds; Pass@1 rose in four and fell 1.0 pt on Opus 4.8. Lower reasoning effort lost 1.8-10.3 pts.
- evidence: medium-strong - 3 seeds, paired, controller overhead charged, three harnesses; single group, chronological benchmark streams rather than real sessions.
- mini-ork: adapt (#6, #4). Add an in-node loop guard: budget B = margin x high percentile of turns of past SUCCESSFUL runs of that node, normalized failure signatures, one redirect, then terminate; record it as a harness stop, never as a verdict. Its skill lifecycle (executable scope/need/confirm/contradict detectors, retire when support < 0) is a concrete test for the 18 unvetted directives.
- quote: "TokenEconomizer alone reduces mean cache-aware cost by 18.4–30.9% across all five settings."

### [2611.24324](https://arxiv.org/abs/2611.24324) Reducing inference cost of coding agents with timeout cascades
- finding: Small-first timeout cascade (GLM-4.7-Flash then GLM-4.7) cut GPU-hours 16.4% on SWE-bench Verified (33.5% on easy) at no lower resolve rate; a perfect difficulty router reached 17.9%. Wall time rose from 41.6 to 65.5-84.5 min.
- evidence: weak-medium - trace-driven simulation, single run, one model pair, GPU-hours not API dollars, timeout chosen on the same sweep.
- mini-ork: supports-existing (#6). Cascade is shipped; a per-lane wall-clock timeout is a cheap escalation trigger to compare against the bandit, and any learned router should have to beat it.
- quote: "The best cascade point reduces GPU-hour cost by 16.4%, while the oracle-style task router reaches 17.9%, an additional gain of only 1.5%."

### [2612.11850](https://arxiv.org/abs/2612.11850) Where the tokens go: decision models and harness optimizations in a production coding agent
- finding: Fixed harness rules cut a 12-turn session 51% on Opus (CI -62 to -36%) and 28% on Sonnet; four cache defects re-billed paid context (changing top-level effort rewrote 50-109k tokens). Prefetching files raised cost up to 32%; effort high to medium saved 17-40%.
- evidence: medium - end-to-end sessions with CIs, but 2-4 sessions per cell, authors' own product, tests did not separate quality.
- mini-ork: adopt (#6). Compute the "shortfall rule" from CLI usage records: first call of a resumed turn reads from cache less than the previous final prompt by more than 5k tokens and 10% = prefix rewrite. Also check that no recipe or harness changes effort, model, tool list or instruction files inside a resumed session.
- quote: "Sent as the top-level value, each change on Sonnet 5.5 rewrote 50–109k tokens of history"

### [2607.12161](https://arxiv.org/abs/2607.12161) Token reduction is not cost reduction
- finding: 2,848 paired billed runs (712 per arm, 103 tasks, Claude Code): RTK -2.7% [-5.6, -0.1], RTK-ML +6.8%, Headroom +48.4% cost; success unchanged. Cache traffic is about 80% of the actual bill.
- evidence: strong for its setting - large, paired, provider-billed, clustered CIs; one harness, short tasks (about 4 turns), authors configured all arms.
- mini-ork: measure (#6). Judge any compression or output-filter layer (RTK included) by billed cost per successful execution, failures kept in the numerator, not by tokens saved.
- quote: "context-layer effects are properties of the layer–harness–model–workload combination, not of the layer alone, and must be measured end to end in each deployment."

### [2612.15434](https://arxiv.org/abs/2612.15434) Six pitfalls in measuring the cost of coding agents
- finding: An A/A rerun (byte-identical requests, 62 pairs) differed -5.75% in cost, CI half-width 9.5%; arm mean cost varied 1.75-3.82x across execution slots; token counts without the cache split can flip the sign; a first-pass pattern did not replicate on a second suite.
- evidence: strong - pre-registered (23 amendments), 6+ models, replication; code-mode results are one harness.
- mini-ork: adopt (#11, #2). Before any cost or success claim from the bandit, GEPA-like promotion or a new lane: run an A/A to get the noise floor, interleave and randomize arm order per matrix, record the cache split, and report cost next to solved set. Unpriced or unsplit usage must read as unknown, never zero.
- quote: "The two collections differ by −5.75% of per-cell cost, 95% CI [−15.6%, +3.4%]: an interval half-width of 9.5% (sd of per-task differences 26.8%)."

### [2604.22750](https://arxiv.org/abs/2604.22750) How do AI agents spend your money? (token consumption in agentic coding)
- finding: Same task varies about 2x in tokens; more tokens do not buy accuracy; harness changes consumption several-fold. Pre-execution prediction for budget alerts avoids about 31% of execution cost; self-prediction is best but costs 13% of a task's tokens.
- evidence: medium-strong - 12 models, 500 tasks x 4 runs; alert savings come from replay on recorded runs.
- mini-ork: measure (#6). Try a cheap history-based per-recipe cost range with an over-budget flag before dispatch; do not run self-prediction on every task.
- quote: "pre-execution prediction enables budget alerts that flag over-budget runs before execution and avoid about 31% of execution cost."

### [2609.30725](https://arxiv.org/abs/2609.30725) Analyzing and mitigating cost-inefficient behaviors in coding agents
- finding: Redundant retrieval, near-duplicate scripts and re-running tests without a change affect 68.67-98.00% of tasks, up to 22.77% of cost. Seven hand-written behavior rules cut cost up to 41.11% in five of eight settings; agent-synthesized skills ranged from -22.32% to +21.78%.
- evidence: medium - 1,200 + over 13k trajectories; rule effects not uniform across settings, ablations single-run.
- mini-ork: adapt (#6, #4). Detect "same test command, unchanged workspace hash" deterministically from node transcripts (ties to the tree-hash ledger); test a short developer-written "one run per code state / reuse what you read" block in implementer prompts against a placebo.
- quote: "developer-designed skills are the most consistent, robustly reducing cost by up to 41.11% in five of eight settings."

### [2611.23375](https://arxiv.org/abs/2611.23375) Where the tokens go: heat, entropy and error in agentic coding
- finding: About 80% of tokens in landed runs are overhead. A flaky whole suite gated by a failure-count threshold caught 3/8 planted defects, the same as the changed file's tests. Injected gate error P raised the false-landing share with slope 1.03 (90% CI 0.70-1.36; 550 judged runs).
- evidence: weak - one private repo, two tiny rename tasks, 8 defects per gate, thermodynamic framing; the injected-error result is partly arithmetic.
- mini-ork: supports-existing + measure (#1, #9). Supports name-level base-vs-patch diff and the flake registry over count thresholds. Cheap experiment: plant defects with known truth and record the stack's false-accept and false-reject rates, split by how often attempts are truly bad.
- quote: "With either threshold, the whole suite stopped no more defects than the tests of the changed file."

### [2611.07238](https://arxiv.org/abs/2611.07238) How do AI agents waste your money?
- finding: About 18% of output tokens are removable waste; Max vs High effort cost 1.62x on tasks both solve. Network-disabled runs burned more output while the waste judge rated the retries reasonable.
- evidence: medium - 6 models, 5 harnesses, intervention validation; waste labels are LLM-judged, small intervention set.
- mini-ork: adapt (#9, #6). Probe environment constraints (network, toolchain, missing module) deterministically before and during a node, tell the agent, and abort as harness/environment UNVERIFIED; a waste judge will not catch this.
- quote: "A harness can detect environmental constraints, communicate them clearly to the model, and terminate execution when further progress is unlikely or impossible."

### [2607.19338](https://arxiv.org/abs/2607.19338) CodeRescue: budget-calibrated recovery routing for coding agents
- finding: After a cheap failure, choosing reflect / replan / escalate reached 0.717 solve vs 0.636 binary cascade and 0.686 always-escalate at 35% of its recovery cost (n=360 test). On some difficulty tiers more escalation lowered solve rate.
- evidence: medium - held-out test, five benchmarks, but competitive-programming style problems, not repo agents; router is a fine-tuned model.
- mini-ork: adapt (#6). Fine-tuned router is out; keep the action set: make "replan from fresh with the cheap lane" a bandit arm separate from "retry with feedback" and "escalate", and log which of the three would have worked.
- quote: "exceeding both the binary cascade at comparable cost (0.636) and always-escalate (0.686) while using only 35% of the always-escalate cost."

### [2611.21614](https://arxiv.org/abs/2611.21614) Does your agent need to know its budget? (placebo-controlled)
- finding: Enforced caps cost 20.0 pts of resolution for about 12x fewer tokens per resolved task; announcing the cap added nothing over a placebo sentence (-2.8 pts [-6.2, +0.7]); an unrelated sentence alone added 7.2 pts [4.0, 10.5] (544 runs per cell).
- evidence: strong design, narrow scope - frozen protocol, randomized, 5,835 runs; two open models, function-level repair, very small caps.
- mini-ork: adopt (#4, #11). Score every prompt mutation, lesson or directive against a length-matched neutral sentence, not against an empty slot, and do not rely on telling the agent its budget.
- quote: "Disclosing the enforced budget never helped: the placebo-controlled risk difference was −2.8 pp"

### [2610.35971](https://arxiv.org/abs/2610.35971) Continue or restart? The limits of early failure prediction in coding agents
- finding: 147,002 traces, 4 settings: early prefixes (5k-20k tokens) give within-task AUC about 0.50; uninterrupted continuation beat cold restart in 216 of 224 budget/threshold configurations.
- evidence: strong - large, permutation controls, matched-random baseline; open-weight models, offline replay.
- mini-ork: adopt as a constraint (#6). Do not kill-and-restart a node on an early "looks doomed" score; evaluate any stop rule against continuation and random stopping, within task. Restrict stops to mechanical loop or environment evidence.
- quote: "at landmarks early enough to leave ample residual budget for a replacement attempt, observed prefix signals do not separate competing runs"

### [2606.07889](https://arxiv.org/abs/2606.07889) Strained coherence: a pre-failure signal in coding agent trajectories
- finding: An LLM judge flagging "acknowledged a conflict, then acted past it" marked 16/44 runs, 15 of which failed (94% vs 46%); first flag at median 84% of the trajectory. A lexical counter had a larger raw gap; not significant on a second model (p=0.31).
- evidence: weak - n=44 and 43, no human labels, examples from the same data, needs exposed reasoning.
- mini-ork: measure (#3). At most a shadow veto signal for review focus on lanes that expose reasoning; never a pass or an early allocator.
- quote: "The detector flags 16 of 44 Qwen trajectories. Of those, 15 fail: a 94% failure rate, 95% CI [81, 100]."

### [2609.35760](https://arxiv.org/abs/2609.35760) TokenCast: forecasting token consumption during agent execution
- finding: Learned quantile forecaster cuts MAE 14.5% vs strongest comparator; in replay it used 21.3% fewer tokens at equal trace completion (288 runs, 144 tasks).
- evidence: medium-weak for decisions - trace completion is not task success.
- mini-ork: not-applicable for now (#6). Revisit only after a history-median cost range exists; the replay does not show resolution is preserved.

### [2610.13064](https://arxiv.org/abs/2610.13064) CB-Orchestrator: contextual bandits for agent workflow selection
- finding: Evolved workflow pool plus neural-linear UCB beat baselines on math/code/GAIA and cut training tokens at least 40.55% on MATH.
- evidence: weak for us - short QA tasks with exact answers.
- mini-ork: supports-existing (#6). UCB over lanes is shipped; Wilson-interval filtering of under-sampled arms is a small possible addition.

### [2606.27457](https://arxiv.org/abs/2606.27457) Cluster, route, escalate: latency-aware routing on self-hosted hardware
- finding: Cluster routing matched accuracy at a median 15% lower training cost; it helps only when "headroom" over a random split between two models is positive.
- evidence: medium - CIs and held-out data; math/QA, self-hosted latency.
- mini-ork: measure (#6). Before crediting the router, compare it with a random split of lanes at equal cost; if headroom is zero, use one lane.
- quote: "We define headroom as the gain of routing over the best option without a router."

### [2612.10269](https://arxiv.org/abs/2612.10269) Relay-Router
- finding: Strong model for the first 3 steps then at most one handoff to weak kept pass rate within -2.1 to +0.6% of strong at lower actual cost; in one pair the actual weak/strong cost ratio (6%) was 24x the list-price ratio (0.25%).
- evidence: medium-weak - only 56 hard terminal tasks, routine tasks LLM-graded, fine-tuned router, thresholds calibrated on the benchmark family.
- mini-ork: adapt (#6). Price lanes by measured cost per successful node (cache tiers and weak-model step inflation included), not list price; avoid mid-session model switches except early and one-way.
- quote: "weak-to-strong actual cost ratio is 6%"

### [2610.19292](https://arxiv.org/abs/2610.19292) Whose turn is it? Context-guided model routing for stateful agents
- finding: Zero-shot router with session history passed 3.3 pts more than one without, near expensive-only quality; self-assessed escalation almost never escalated (0.6-16.6% of turns). Upward switches cost about 10x downward ones per cached token.
- evidence: weak-medium - spreadsheet benchmarks with synthetic turn splits, small differences, no CIs seen.
- mini-ork: supports-existing (#6). Escalation should be decided by the orchestrator from execution evidence, not the agent's self-assessment; switch lanes at node boundaries.
- quote: "at the same offloading rate, a router that reads the session history passes 3.3 points more tasks than one that sees only the current request"

### [2611.34327](https://arxiv.org/abs/2611.34327) MeterRouter: budget-aware dynamic routing for multi-agent systems
- finding: Trained router builds a multi-agent graph under a dollar budget; matches MAS baselines at a fraction of cost, at least 99.98% in budget.
- evidence: weak for us - QA/math/MBPP, open models, SFT+RL.
- mini-ork: not-applicable (training; per-call token metering is not controllable through CLI lanes).

### [2608.06171](https://arxiv.org/abs/2608.06171) Routing is least learnable where it is most valuable (web agents)
- finding: Rerunning one condition flips 12-14% of outcomes; a second run of an arm already held raises the oracle union about as much as a different arm; none of five routers robustly beat fixed policies.
- evidence: medium - replicates and controls, web agents, small cells.
- mini-ork: adopt the control (#10, #11). Compare any multi-lens panel or multi-lane best-of-N with rerunning ONE strong reviewer/lane the same number of times; treat differences inside the rerun flip band as unresolved.
- quote: "Rerunning one condition changes 12–14% of task outcomes"

### [2606.07846](https://arxiv.org/abs/2606.07846) Speculative execution for LLM-agent DAGs (descriptive)
- finding: An expected-value rule (success probability, latency value, token cost, Beta-Binomial prior) for starting downstream nodes early. No empirical results seen in the text.
- evidence: weak - method specification only.
- mini-ork: not-applicable (latency trade that spends more tokens; our weak point is cost).

### [2603.18897](https://arxiv.org/abs/2603.18897) PASTE: parallelizing tool execution and LLM generation
- finding: Speculative tool execution plus GPU scheduling cut agent task latency 19-46% over vLLM.
- evidence: medium for serving.
- mini-ork: not-applicable (requires control of the inference server).

### [2609.22114](https://arxiv.org/abs/2609.22114) Empirical cost attribution of context-compression gateways
- finding: With MCP attached, filtering tool schemas saved 20-33x more tokens than compressing content (392k over one 12-request session); content compression is about 2% per turn but accumulates. MCP async loading swung first-turn size by 40K.
- evidence: weak-medium - vendor's own gateway, few trials, qualitative on quality.
- mini-ork: adopt (#6, #9). Pin each node's tool set with --strict-mcp-config or the lane equivalent and load only needed tools; it also removes a source of between-run noise.
- quote: "Report distributions, not single runs. The same task swings 2× in turn count and cost."

### [2602.17037](https://arxiv.org/abs/2602.17037) Wink: recovering from misbehaviors in coding agents
- finding: Async observer every k steps injecting guidance, live 15-day A/B at Meta: tool-call failures 5.29% to 5.07%, tokens per session -5.3% (p=0.003), engineer interventions -4.2%.
- evidence: medium-strong for the A/B; the 90% recovery figure is LLM-judged; one company.
- mini-ork: adapt (#3, #6). A mid-node observer that only nudges (never approves) is compatible with doctrine; the measured gain is modest, so gate it behind the cheap rule trigger from 2610.22732.
- quote: "Token Usage per Session decreased by 5.3%"

### [2611.12122](https://arxiv.org/abs/2611.12122) Harness-level agent cost optimization (Agency interposition)
- finding: Five harness-side techniques cut cost up to 35% with marginal accuracy loss on 100 code + 100 retrieval tasks; a metadata-assisted search gave -32% and a "batch your tool calls" prompt up to 30% fewer turns, but weak models added needless calls.
- evidence: weak-medium - proof of concept, limited statistics seen.
- mini-ork: measure (#6). Try a one-paragraph tool-batching instruction per lane, measured end to end; transparent interposition is more machinery than we need.
- quote: "reducing cost by up to 35% with marginal accuracy loss"

### [2612.02273](https://arxiv.org/abs/2612.02273) Does training-free delegation improve cost efficiency in multi-agent SE systems?
- finding: Read-only cheap delegates cut median cost 13.0-13.6% (issue fixing) and 44.8-82.6% (review) with no significant quality change (n=100 per configuration), mainly by shortening the orchestrator trajectory and reducing repeats.
- evidence: medium - paired tests, billed cost, single run per instance; cheaper-orchestrator models only (Haiku 4.5, Kimi 2.6).
- mini-ork: measure (#6). For long review nodes, try read-only investigation sub-nodes that return only conclusions; its rule-based detectors (exact repeat without edit, 3+ rewrites of one file, closing-step loop) are cheap to port.
- quote: "delegation reduces median execution costs by 13.0%–13.6% and 44.8%–82.6%, respectively, with no statistically significant change in performance."

### [2610.21914](https://arxiv.org/abs/2610.21914) CodeHealth predicts the token cost of agentic code review
- finding: 465 PRs, 3 models, pre-registered: each CodeHealth point = 3.5-6.1% fewer review+fix tokens; absorbed by file size.
- evidence: strong as an observational association; not causal.
- mini-ork: not-applicable (file size could be a cost-prediction covariate, nothing more).

### [2607.03048](https://arxiv.org/abs/2607.03048) Shortening agent skills leaves LLM agent cost unchanged
- finding: Skills up to 54% shorter did not lower cost (95% of input cached); LLM rewriting lowered small-model success from 42.5% to 29.2-37.5%; moving to the large model added 18-27 pts at 4.6-6.5x cost.
- evidence: medium - 40 tasks x 3 runs, billed cost, small per-condition n.
- mini-ork: contradicts any "compress lessons/skills to save money" step (#4, #6): do not LLM-rewrite curated prompts for cost; length is not the lever.
- quote: "cost per task stayed at or slightly above that of the original skill, because the skill is a small and mostly cached part of the text the agent processes."

### [2603.16755](https://arxiv.org/abs/2603.16755) C3 Thompson sampling for non-stationary coupled-arm bandits
- finding: 12.4% click lift on news recommendation under drift.
- evidence: weak for us - recommendation domain, needs a trained embedding.
- mini-ork: not-applicable (lane drift is real, but a discounted or sliding-window UCB is the simple answer; this paper does not test that).

### [2601.22129](https://arxiv.org/abs/2601.22129) SWE-Replay: efficient test-time scaling for SWE agents
- finding: Branching new samples from intermediate steps of earlier trajectories cut sampling cost up to 17.4% with resolve rate up to +3.8% (10 samples; Gemini and Devstral).
- evidence: medium-weak - ablation on 50 tasks, selection by an LLM-free heuristic, one run.
- mini-ork: measure (#6). Only for manual best-of-N: fork from a checkpoint after exploration (worktree snapshot plus CLI session fork) instead of N cold starts; needs mid-node state restore.
- quote: "SWE-Replay reduces computational costs by up to 17.4% while improving resolve rates by up to 3.8%"

### [2604.16529](https://arxiv.org/abs/2604.16529) Scaling test-time compute for agentic coding
- finding: 16 rollouts, structured summaries, tournament voting plus one refine round: Claude 4.5 Opus 70.9 to 77.6% SWE-bench Verified, 46.9 to 59.1% Terminal-Bench 2.0; refinement halved steps.
- evidence: medium - full benchmarks, several models; very high compute, LLM judge selects.
- mini-ork: adapt (#6, #8), narrowly: on retry, pass a compact structured summary of the failed attempt, not the raw trace. LLM tournament selection may rank but never approve; cost rules it out as a default.
- quote: "Claude-4.5-Opus improves from 70.9% to 77.6% and Gemini-3.1-Pro from 72.3% to 76.6%"

## Reader's top 6
1. **Noise floor + placebo before believing any improvement** (2612.15434, 2611.21614, 2608.06171; also 2609.22114, 2607.12161). Mechanism: for each frozen probe set, run champion vs champion (A/A) interleaved with randomized order per matrix and store the CI half-width per metric; a prompt/lesson/lane change counts only if its paired difference clears that band AND beats a length-matched neutral-sentence variant; replicate on a second probe set before enforcement. Effect: 9.5% cost half-width at n=62 pairs; 12-14% outcome flips; an irrelevant sentence moved success 7.2 pts. Cost: at least one extra arm per evaluation. Risk: small probe sets will say "unresolved" most of the time, which is the honest answer; the 7.2-pt figure is from small open models on function repair and may not transfer. Fixes #11, #4, and gives #2 a promotion rule.

2. **Deterministic in-node loop and dead-environment guard** (2610.22732, 2611.07238, 2609.30725, 2612.02273, 2602.17037). Mechanism: from the CLI event stream keep counters of normalized failure signatures (first error line, numbers/paths stripped), exact repeated command with no intervening edit, edits per file, error count; trigger past margin x high percentile of successful-run turns; first action is one redirect with a summary, then stop. Forced stop at 2.5 x budget only if >=4 edits to one file or >=3 files edited, >=6 error outputs and >=20% repeated signatures. A missing toolchain or network aborts at once as harness UNVERIFIED. Effect: 18.4-30.9% cost for the full controller, guard alone only single digits; repeat signatures appear in 36/50 successful runs. Cost: parsing only, plus an optional small-judge call. Disagreement: 2610.35971 says early failure is not predictable within task and restarts lose; 2606.07889 signals arrive late. So redirect on mechanical evidence, never restart on a score.

3. **Cache-rewrite detector and frozen session prefix** (2612.11850, 2612.10269, 2610.19292, 2607.12161). Mechanism: per node, compare first-call cache read of each resumed turn with the prior turn's final prompt; flag shortfall >5k tokens and >10%; separately flag large uncached fresh input. Freeze model, effort, tool list and instruction files for the session; switch only at node boundaries. Effect: individual fixes took writes from 232k to 44k per session; rules together (with batching) -28 to -51%. Cost: usage-record arithmetic. Risk: CLI lanes may not expose the split, and non-Anthropic caching behaves differently (the rule was not validated there). Measure before wiring anything.

4. **Per-node tool-set pinning** (2609.22114, 2610.22732). Mechanism: strict MCP config and a minimal tool list per node type, fixed for the session; restore and re-audit periodically if a tool was never used. Effect: tool pruning alone -13.2% and -17.7% on Claude Code; 20-33x more tokens saved than content compression with many MCP tools. Cost: config only. Risk: a pruned tool becomes needed; vendor-measured in one case. 2611.07238 found waste not consistently tied to tool count.

5. **Three-way recovery, timeout as escalation signal** (2607.19338, 2611.24324, 2612.10269, 2610.35971). Mechanism: after a failed node choose among repair-with-feedback, fresh replan on the same cheap lane, and escalate, as separate bandit arms keyed on failure class; use a per-lane wall-clock timeout as the baseline any router must beat. Effect: 0.717 vs 0.636 (binary cascade) solve rate; cascade -16.4% GPU-hours vs perfect router -17.9%. Cost: a few arms and labels. Risk: both studies are offline replays or simulations on non-comparable tasks; 2610.35971 warns cold restarts discard exploration.

6. **Measure gate error with planted truth, stratified by base rate** (2611.23375; 2612.15434 for the statistics). Mechanism: run the full verifier stack on patches with known truth (planted defects and known-good fixes), report false-accept and false-reject separately with CIs, and report the share of accepted patches that are bad at the observed rate of bad attempts; never gate on a failure-count threshold over a flaky suite. Effect: count-threshold suite caught 3/8, no better than one file's tests; false-landing share rose about one-for-one with injected error. Cost: a seeded corpus plus reruns. Risk: the source evidence is weak (one repo, tiny tasks). Fixes #1 and supplies the number #2 needs.
