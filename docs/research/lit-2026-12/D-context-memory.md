# Reader notes: D-context-memory

Written by a model reader from trimmed full texts, not checked line by line. Claims the main report relies on were re-checked against the papers; for the rest, open the paper before acting on a number.

### [2610.31778](https://arxiv.org/abs/2610.31778) Benchmarks Are Surprisingly Compaction-Friendly
- finding: On PaperBench/ProgramBench/PostTrainBench (OpenCode; Opus 4.6, GPT-5.3-Codex, GPT-5.4; 2 runs per cell) no compaction method beat default self-summary, but rules were dropped: of 3 anti-cheating rules, mean dropped per summary was 0.51 (Opus 4.6), 1.76 (GPT-5.4), 2.73 (Codex). On 269 constraints from 44 real sessions, process rules (35.9%) and scope exclusions (36.8%) were lost far more than feature requirements (6.2%).
- evidence: medium - controlled scaffold and bootstrap CIs, but very few tasks; the link from dropped rule to violation is not significant (odds ratio 2.0, p=0.33; 1.9 on SWE-chat, p=0.28).
- mini-ork: adopt - #8/#3: keep "how to work" and "do not touch" clauses of a kickoff in a channel that every node and every resumed session receives verbatim, never only in history or a summary. Check them on the diff and tool log (path scope, forbidden commands), not by asking the agent.
- quote: "Feature requirements, the biggest category (35.7% of constraints), are lost 6.2% of the time, whereas process instructions (how the agent should work rather than what it should do) are lost 35.9% of the time and scope exclusions (what should not be done or touched) 36.8% of the time."

### [2611.25673](https://arxiv.org/abs/2611.25673) CompAct-Bench: A Benchmark for Working-Context Compaction in Long-Horizon Agent Tasks
- finding: 12 compactors at 10% retention on 200 instances: post-compaction success ranged 68.5% (Opus 5) to 46.0%. Without any history, coding continued from the on-disk boundary state at 58.1-71.9% versus 15.6-48.5% from the initial state; critical omission was associated with +18.2 points of repeated work.
- evidence: medium - executable outcomes and 3 continuations each, but tasks pre-filtered to executor successes, SWE-bench trajectories are short (8.8K tokens average), and one suite is internal.
- mini-ork: supports-existing - worktree plus checkpoints already externalise most coding state (#6). What is not on disk (rejected hypotheses, constraints, test results) is what a node handoff must write out explicitly.
- quote: "Critical omission is associated with an 18.2-point increase in repeating already completed work"

### [2611.39334](https://arxiv.org/abs/2611.39334) You Don't Need Long Context, You Need the Record
- finding: At 72 real compaction points the post-compaction context held 6% of exact answers; agents with only it scored 22-35%, agents that could search the full record with an instruction to do so scored 81-94%. The one-line standing rule added 22-47 points where agents otherwise skipped the search and 5-8 elsewhere.
- evidence: medium - paired questions with CIs, but 4 engineers at one company, LLM judges, recall only (no tasks run to completion), and the author works for the store vendor (a grep backend returned identical rows).
- mini-ork: adopt - #6/#3: give each node and resumed session the path of the run's transcripts and prior verifier output plus the rule "search before answering about earlier work". For gist questions agents answer from the summary unless told otherwise; no new store is needed.
- quote: "It raised Detail recall by 22–47 points where skipping was common (Luna with either store, Sol with the recall tool), and by 5–8 points where it was not."

### [2610.27377](https://arxiv.org/abs/2610.27377) REM: What to Store, When to Recall, What to Forget in Experience Memory for Coding Agents
- finding: On 99 repo bug-fix tasks, raw or summarised trajectories (even the oracle one) did not move resolution (22-24 vs 23 solved); a short phase-structured document did (REM 27.6% vs 24.9% no memory). The sign depended on the model: agents at or below 31.3% baseline gained 1.0-4.1 points, the two above 47% lost 2.0-9.1 (Opus 4.8 47.5% to 39.4%).
- evidence: medium - public tests and several ablations, but 99 tasks, gaps of a few tasks, one replicate per model in the capability sweep.
- mini-ork: adapt - #4: make lesson injection a per-lane switch decided by measured with/without results, default off for strong lanes. Store lessons as localize/understand/fix-pattern/verify, inject costly detail only on a struggle signal and drop it after one turn (eager 25.3% vs gated 27.6%; pinned 24.9%).
- quote: "The three models at or below 31.3% never lose resolution from the phased document, gaining 4.0, 4.1, and 1.0 points (Sonnet 4.5: first replicate, like the other single runs; 2.0 points over three), whereas the two above 47% lose under every memory condition, by 2.0–9.1 points"

### [2607.25066](https://arxiv.org/abs/2607.25066) Addressable Recall Compaction for Long Context-Window Control in AI Agents
- finding: An append-only content-addressed store with pointers left in the context scored 27.47%/32.47% on LongBench-v2 hard (best baselines 25.83%/30.67%) and 99.40% vs 88.12% on needle recall, with Qwen3-8B/32B.
- evidence: weak - small open models at 16k/32k, synthetic needle task; the conclusion quotes 29.97% vs 28.25%, which does not match Table 1.
- mini-ork: supports-existing - leaving a resolvable handle wherever output is truncated is cheap for mini-ork's own handoffs (#6). In-session compaction belongs to the CLIs.

### [2605.08580](https://arxiv.org/abs/2605.08580) Slipstream: Trajectory-Grounded Compaction Validation for Long-Horizon Agents
- finding: Running the summariser in parallel and judging the summary against the agent's next k steps improved accuracy up to 8.8 points over synchronous compaction and cut latency up to 39.7% (SWE-bench Verified, BrowseComp; Qwen3.5-9B, Seed-OSS-36B).
- evidence: medium - consistent gains across all thresholds, but two small open models with very small context budgets.
- mini-ork: not-applicable - needs control of the CLI's compaction and shared KV cache. The transferable idea (check a handoff summary against actions that were actually taken, #3) is covered better by 2610.20927.

### [2610.20927](https://arxiv.org/abs/2610.20927) Prune the Summary, Not the History: Source-Judged Compaction for Long-Horizon Agents
- finding: Deleting summary entries that have no source in environment output or the previous summary raised Pass3 by 2.1-8.9% on AppWorld and OfficeBench (GPT-5.6 Luna, MiniMax-M3), with tokens flat or lower. The filter checks provenance, not truth: supported and unsupported entries were correct at similar rates (92.2% vs 90.6%).
- evidence: medium - three runs, two benchmarks, but one host compressor, external judge model, single-instruction tasks.
- mini-ork: adapt - #3/#4: in handoffs, reflections and lesson extraction, require each claim to point at a tool output, verifier record or diff hunk, and drop claims without one. Deterministic pointer check first; a model judge may only remove, which matches "veto, never approve".
- quote: "SJC filters by provenance, not correctness, and the two are largely independent: supported and unsupported entries are correct at similar rates (92.2% against 90.6%"

### [2610.27406](https://arxiv.org/abs/2610.27406) More Memory, Worse Agents: Error Reproduction and Anti-Persistence in LLM Agents
- finding: Across 3 benchmarks x 3 backbones, synthesising guidance per task from raw trajectories and discarding it reached 59.9% held-out success, versus 53.5% trajectory memory, 49.0% stored abstractions and 49.3% both. Discarding beat storing the same guidance in all 4 ablation settings.
- evidence: medium - 3 seeds, frozen evaluation; text-game and web-shop environments, open models, no code.
- mini-ork: measure - #4: A/B the stored directives against "retrieve raw outcome records and synthesise at use time, then discard". At minimum do not let reflection output become a standing directive without verification.
- quote: "Retaining inferred guidance, either alone or alongside execution records, therefore did not consistently improve success."

### [2611.26361](https://arxiv.org/abs/2611.26361) How Much Should an Agent Remember? Deployment Lessons from Self-Distilled Memory for LLM Agents
- finding: On AppWorld the best memory dose depended on the model (DeepSeek-V3.2 79.8 to 89.3 with all 191 guidelines; gpt-oss-120b best at about 29, 55.4 vs 51.2 with all). About 32 of 168 tasks flipped between identical DeepSeek runs; 12 compressed rules gave +2.9 vs +9.5 lossless; a high-support guideline was wrong and caused a regression.
- evidence: medium - candid deployment report with noise analysis; single runs mostly, configurations chosen on the test split.
- mini-ork: adopt - #4/#11/#2: estimate the per-probe flip rate from identical reruns before accepting any prompt or lesson delta, treat recurrence as generality rather than correctness, keep source and support count as tested invariants through consolidation, and assert that memory writes actually grow the store.
- quote: "Across identical DeepSeek runs, roughly 32 of 168 tasks flipped outcome in one direction or the other while the aggregate barely moved."

### [2608.06503](https://arxiv.org/abs/2608.06503) Toward Reliable Context Compression for Long-Horizon Agents: An Empirical Study of Execution Instability
- finding: Summarised agents terminated less reliably (44.6% vs 66.6% with full history at a 22K budget) and repeated or hit blocked actions more; optimising the compaction prompt on paired continuations raised accuracy from 71.4 to 77.1 on AppWorld.
- evidence: weak - self-described preliminary, one benchmark, two runs, 4,096-token window.
- mini-ork: adapt - #3/#6: count blocked actions and repeated identical tool calls from node transcripts as a cheap trajectory signal for early stop and for scoring handoff prompts. It does not detect silent state corruption.

### [2606.22528](https://arxiv.org/abs/2606.22528) Governance Decay: How Context Compaction Silently Erases Safety Constraints in Long-Horizon LLM Agents
- finding: With the rule in context 0% of episodes violated it; after one compaction 30% did (up to 59%), over 1,323 episodes. Re-injecting the roughly 47-token rule after every compaction restored 0% on all seven models; a rule in the preserved system message did not decay at all.
- evidence: medium - deterministic violation grading and real framework checks, but 9 synthetic scenarios and 3 reps per cell.
- mini-ork: adopt - #8: put kickoff prohibitions and safety rules in the system prompt or a re-injected block of each lane, not in a user turn or a file the agent once read. Treat tool output as able to steer summarisers.
- quote: "With the policy in full context (control) no model ever violates (0%); a single compaction step raises the pooled violation rate to 30%"

### [2610.31710](https://arxiv.org/abs/2610.31710) Compact-Bench: Measuring What Context Compaction Costs Long-Horizon Coding Agents
- finding: Full-history vs summary-only continuation from the same snapshot, on 22 repairs that full history solves: stable damage ranged 5-64% across 14 summariser models. A mechanical extractor retained 79.1% of recurring literal details versus at most 16.0% for any LLM summary.
- evidence: medium - executable endpoints and paired design; n=22, wide CIs, one continuation agent, 8-step budget.
- mini-ork: adopt - #6: build resume and handoff packets mechanically for literals (paths, commands, errors, test ids) and use an LLM only for the narrative; do not use a cheap lane as summariser without the paired replay check.
- quote: "The mechanical anchor_index reference retains 79.1% of recurring details, a 63.1-percentage-point gap over the best LLM summary."

### [2611.38421](https://arxiv.org/abs/2611.38421) Wait...what was I doing? How Compaction Methods Shape a Coding Agent's Task Continuity
- finding: Forking one real session at its first compaction, the agent kept its chosen approach in 24/35 runs with a transparent mechanical compactor (user messages and agent prose kept verbatim, gaps declared) vs 12/35 and 13/35 for two others, and 15/15 without compaction.
- evidence: weak - preregistered and blind-scored, but a single session, one task, one model; authors' own method.
- mini-ork: adapt - #8: handoffs should quote the decision and its status verbatim (decided, rejected, awaiting approval) and state what was omitted. Too narrow to justify more.

### [2612.12493](https://arxiv.org/abs/2612.12493) Recoverable Context Compression for Long-Horizon LLM Agents
- finding: Pointer-based recoverable compression at 32K beat the best irrecoverable baseline by 0.1-5.6 points on four benchmarks (TerminalBench 2 48.3 vs 42.7). Re-running stored calls instead of loading the stored result returned different content in 34% of 2,411 cases.
- evidence: medium - four benchmarks with a fixed model; small gains on SWE-bench (1.2 and 0.1).
- mini-ork: supports-existing - the evidence ledger's captured output, not a re-run, should be what later nodes read about the past (#6, #9).

### [2611.16627](https://arxiv.org/abs/2611.16627) Folio: Recoverable Multi-Resolution Context Folding for Long-Horizon Language Agents
- finding: Programmatic folding to an indexed outline with read-back tools solved 66/75 LOCA-bench tasks vs 54 with model-written compaction and 59 for Claude Code, with a 613 ms fold vs 101 s; removing the read-back tools took one 15-task chain from 13 to 8.
- evidence: medium-weak - one benchmark, one model (DeepSeek-V4-Pro), one run per chain, chain-to-chain variation 3-4 of 15, ablation failures partly infrastructure.
- mini-ork: not-applicable - replaces the harness's context manager, which mini-ork does not own for closed CLIs. The outline-with-handles format could be used for run records (see TOP 5).

### [2611.14320](https://arxiv.org/abs/2611.14320) Don't Just Trust Your Memory: Evidence-Linked Memory Reduces Memory-Induced Degradation in LLM Agents
- finding: Letting the agent open the source run behind each lesson scored 90.2 vs 79.5 without memory across 8 suites; regression on previously solved tasks was 4.5% vs 6.5% for lessons only, against a 9.7% no-memory rerun baseline.
- evidence: strong for this group - 8 suites, 3 trials, bootstrap CIs, rerun noise band, lessons-only control; no large repo-level coding suite reported in what I read, and the prompt grows with the store.
- mini-ork: adopt - #4/#5: every lesson and directive carries the run id and artifact path it came from, and the implementer is told to open it when blocked or when the lesson looks doubtful. Report Gain (on baseline failures) and Regression (on baseline successes) against a rerun baseline, not a single mean.
- quote: "WikiTrace achieves a Regression of 4.5%, compared with 6.5% for Insights Only and 9.7% for the rerun baseline."

### [2610.27524](https://arxiv.org/abs/2610.27524) MemDev-Bench: Does Memory Help Code Agents?
- finding: With Claude Code on DeepSeek-V4-Flash, memory could help (35.3% to 39.1% resolved with raw prior trajectories, Rescue 12.2% vs Harm 8.4%) and noisy history increased harm; misapplied transfer was the commonest regression. With web access open the agent "solved" 93.31% of SWE-bench Verified without memory by retrieving fixes, 73.16% when blocked.
- evidence: medium - 344 tasks, 3 seeds, CIs; one agent-model pair, Python only.
- mini-ork: measure - #4: report rescue and harm separately for lessons. Also #1: any SWE-bench recall measurement must block solution retrieval at tool level or it is inflated.
- quote: "When web access is unrestricted, the agent often retrieves them and resolves 93.31%±0.87% of the 344 SWE-bench Verified tasks even without memory."

### [2611.20922](https://arxiv.org/abs/2611.20922) Experience Rot: Experienced Agents Fail Where Novices Succeed
- finding: After a silent tool change, success with out-of-date experience was 23% vs 63% with none (incomplete docs), and nearly all failures were reported as done. A version notice moved 46% to only 50%; checking the stored result after writing reached 91%; "read docs first" scored 99% in the task message but 29% in the system prompt.
- evidence: medium - preregistered for complete-doc conditions, six models; small synthetic services, one changed detail per version.
- mini-ork: adopt - #4/#9: a stored procedure about a tool or command needs an executable read-back, not a version label. Invalidate or re-probe lane and toolchain lessons when CLI or tool versions change, and never accept "done" from the agent as evidence.
- quote: "A version number in every tool description and an update notice in the final task (“The service was updated on 2026-03-01; see the reference documentation for details.”) raise success only to 50%."

### [2610.25561](https://arxiv.org/abs/2610.25561) Let Them Sleep: Recursive Self-Pruning Memory for Long-Horizon LLM Agents
- finding: Consolidating failures into rules and deleting the episodes gained 9.1 points on a simulated SWE-bench calibration and 7.6 on LoCoMo, but one conversation fell 19.5 points below baseline after 43% of the store was pruned.
- evidence: weak - short paper, the coding result is a simulation, three differently tuned variants.
- mini-ork: contradicts-existing - not to mini-ork but relevant as a warning: do not archive a memory just because it was present in a failed run (#4, #5); the task may simply be hard. Its delete-the-source design conflicts with 2611.14320.
- quote: "Both share an assumption we made too casually, that a memory involved in a failure caused it."

### [2610.31846](https://arxiv.org/abs/2610.31846) Don't Forget What You Just Learned: Self-Directed Repair Turns Agent Mistakes Into Lasting Lessons
- finding: Encoding failure lessons as LoRA adapters raised GAIA from 36.4% to 52.7% and Terminal-Bench 2.1 from 51.7% to 65.5%.
- evidence: medium - three runs, several benchmarks, open 27B model.
- mini-ork: not-applicable - requires weight training; mini-ork uses closed CLI models.

### [2606.21024](https://arxiv.org/abs/2606.21024) Negative Knowledge as Failure-aware Shared Memory for AutoResearch
- finding: A separate curator writing one typed record per failed attempt, which the next agent must adopt or reject, raised retry pass rate from 31.6% to 36.8% (296 tokens); three failures distilled into one record gave 47.4% vs 44.7% for raw self-debug (Sonnet 4.6, 38 tasks).
- evidence: weak - 38 tasks, gaps of one or two tasks, no tests of significance reported in what I read.
- mini-ork: measure - #6: on retry, hand the implementer a bounded typed failure record written from frozen artifacts, with mandatory adopt/reject, and compare against the existing blind-retry arm.
- quote: "Negative knowledge retry raises the pass rate to 36.8%."

### [2611.37601](https://arxiv.org/abs/2611.37601) Situated Memory for Future Agent Decisions: Roles, Value, and Feedback
- finding: In synthetic simulations, what is worth keeping flips with authority and error costs (joint cues 67.61% vs 50.00% for single-cue retention); on a frozen replay the gain over recency was +0.81 points with an interval including zero.
- evidence: weak - synthetic, small open models.
- mini-ork: not-applicable - no actionable mechanism beyond recording applicability conditions.

### [2603.10600](https://arxiv.org/abs/2603.10600) Trajectory-Informed Memory Generation for Self-Improving Agent Systems
- finding: Strategy, recovery and optimisation tips mined from trajectories raised AppWorld held-out scenario completion from 50.0 to 64.3 and task completion from 69.6 to 73.2.
- evidence: weak - one benchmark, no repeated runs; 2611.26361 measured a noise floor of about five tasks on the same benchmark, so the task-level gain is within noise.
- mini-ork: supports-existing - tips with provenance are what reflection already does in kind; no change.

### [2606.05646](https://arxiv.org/abs/2606.05646) Enhancing Software Engineering Through Closed-Loop Memory Optimization
- finding: A memory-writing model fine-tuned on memories validated by downstream outcomes improved SE metrics (e.g. Commit0-Lite resolve rate 4.69 to 7.81).
- evidence: medium-weak - several benchmarks, small open agents, low absolute numbers.
- mini-ork: not-applicable - needs fine-tuning. The labelling rule (keep a memory only if a rerun with it does better) is already in the TOP 1 mechanism.

### [2612.07455](https://arxiv.org/abs/2612.07455) Verified Experience and Shared Skills for Safe, Speedy, Self-Evolving Coding Agents
- finding: Lessons captured only from fail-edit-pass of the same check raised success 10.6-12.0 points over no memory but only 4.6-6.9 (not significant) over a plain summary of the same runs. Removing a lesson's applicability condition took near-miss procedure starts from 6 to 23 of 30 and passes from 21 to 16; asking the source agent to rerun its check raised approved lessons from 37 to 66 of 144 sources.
- evidence: medium - controls for "any memory", task-clustered CIs; 36 targets per suite, authors' own harness.
- mini-ork: adopt - #4: admit a lesson only when a recorded check went red then green, store an explicit "applies when / not when" line, and ask implementers to rerun the same check after editing. Keep a plain-summary control arm when judging lessons.
- quote: "a reminder to rerun the same relevant visible check after editing raised candidates from 60 to 81 and approved Experiences from 37 to 66 under the same admission criteria."

### [2611.01386](https://arxiv.org/abs/2611.01386) Learning by Doing: Autonomously Compiling and Curating Agent Skills from Verified Traces
- finding: Skills compiled from verified successful traces raised executor pass rate 4.5-18.8 points in 26/26 cells, but almost only on tasks the teacher had solved: +17.0 on always-passed tasks, +0.6 on never-passed. Losses came partly from merging two near-identical rules with opposite conditions.
- evidence: medium - many cells and paired CIs, but replay of the same tasks the skills came from; vendor paper.
- mini-ork: adapt - #4: skills help repeat solved work, so do not expect them to move the learning curve on new tasks. Never auto-merge conflicting rules, and count lessons as useful only on tasks other than their source.
- quote: "Tasks that the teacher never passed gain +0.6 [−2.2, +4.0] (30 tasks)."

### [2611.24357](https://arxiv.org/abs/2611.24357) Semantic Context Handoff with On-Demand Evidence for Long-Horizon Agents
- finding: Compact state plus an evidence archive, where old observations are re-shown when a conclusion is invalidated or work is reopened, raised Pass@1 from 80.00±1.33% to 86.89±1.39% at about equal tokens (150 SWE-bench tasks, DeepSeek, 3 runs) and used 43.3% fewer tokens than PACT.
- evidence: medium - matched selector ablation with 3 runs; repeated evaluation only on one model and benchmark.
- mini-ork: adapt - #6/#3: when a verifier refutes, re-inject the earlier observations that supported the refuted claim (the reads, the command output) into the retry prompt, selected by file and check id, instead of the whole history or only the latest error.
- quote: "revision-aware recovery raises Pass@1 from 80.00±1.33% to 86.89±1.39% over active-state provenance at essentially matched token use."

### [2612.23859](https://arxiv.org/abs/2612.23859) Hinge: Learning Efficient Long-Horizon Software Agents from Compaction Boundaries
- finding: RL that resamples continuations from a shared compaction boundary to split prefix from suffix credit beat GRPO by 0.97-4.92 points (Qwen3.5-9B).
- evidence: medium - but not compute-normalised.
- mini-ork: not-applicable - training method. Branching several continuations from one checkpoint could help attribution (#5, was it the plan or the implementer), but the paper does not test that use.

### [2610.30571](https://arxiv.org/abs/2610.30571) Stale Instruction Files Override the Code in Coding Agents: A One-Sentence Fix
- finding: When CLAUDE.md/AGENTS.md disagreed with the code, 90.1% of choices followed the file (320 runs, Claude Code and Codex). One sentence giving existing code precedence raised code-following from 4.2% to 91.4% and test pass from 89.4% to 100%; without it Codex rewrote working code in 20/80 runs.
- evidence: medium - large effect and paired design; 40 constructed Python projects, single-convention conflicts.
- mini-ork: adopt - #4/#8: lessons and directives delivered as instructions will outrank the code. Add the precedence sentence to lane instructions, label injected memory as evidence to verify rather than as orders, and list reported conflicts as a finding. Exclude intentional migrations where the file is meant to win.
- quote: "The sentence raised the share of choices that follow the code from 4.2% to 91.4%, stopped the rewrites and raised the test pass rate from 89.4% to 100%."

### [2601.20404](https://arxiv.org/abs/2601.20404) On the Impact of AGENTS.md Files on the Efficiency of AI Coding Agents
- finding: With a root AGENTS.md, Codex (gpt-5.2-codex) on real PR tasks was 20.27% faster and used 20.08% fewer output tokens on average; median input tokens did not drop.
- evidence: weak - no correctness evaluation (50-output sanity check only), one agent.
- mini-ork: not-applicable - says nothing about success; no change.

## Disagreements within the set
- Stored abstractions: 2611.26361 says keep every lesson losslessly; 2610.27406 says do not persist inferred guidance; 2611.14320 sits between (keep lessons, keep their source). 2612.07455 and 2611.01386 report gains from verified lessons but on recurring or identical tasks.
- Raw trajectories: 2610.27524 finds them better than compressed memory; 2610.27377 finds they do not raise resolution at all.
- Does compaction matter: 2610.31778 finds little task-score effect with 1M models and persistent files; 2610.31710, 2611.25673 and 2611.38421 find large damage under tighter budgets or paired replay.

## Reader's top 6
### 1. Admit memory per lane by paired Gain/Regression against a rerun noise band
Papers: 2611.14320, 2611.26361, 2610.27377, 2610.27524, 2612.07455. Targets #4, #11, #2.
- Mechanism: for each lesson set and lane, run a frozen probe set k times without memory to get majority outcomes, then run extra no-memory trials to measure how much results move by chance. Run with memory. Compute Gain (pass rate on baseline failures) and Regression (fail rate on baseline successes) with task-bootstrap CIs, and enable only if Gain beats the rerun band and Regression does not. Re-decide when the lane's model changes. Include a plain-summary arm so "has memory" is not credited to lesson content.
- Measured: models above 47% baseline lost 2.0-9.1 points with memory (2610.27377); about 32/168 tasks flipped between identical runs (2611.26361).
- Cost: several full probe-set runs per lane; this is the expensive one.
- Risk: probe set too small to resolve a few points; then the honest answer is UNVERIFIED and memory stays off. Gates for individual lessons are not statistically reachable, so test sets or batches.
- Disagrees: 2611.01386 finds positive gains in all 26 cells including a max-effort teacher-level setting, on replayed tasks.

### 2. Verified, scoped, evidence-linked lessons
Papers: 2612.07455, 2611.14320, 2610.20927, 2611.01386. Targets #4, #3.
- Mechanism: create a candidate only when a named check went red, an edit followed, and the same check went green. Store the lesson with "applies when / not when", the check command, and the source run and artifact path; drop any claim lacking a pointer to tool output or verifier record. Show the agent the source pointer and tell it to open it when blocked or in doubt. Never auto-merge rules that conflict.
- Measured: removing the applicability condition raised near-miss misfires 6 to 23 of 30; source access cut regressions 6.5% to 4.5%; provenance pruning gave Pass3 +2.1-8.9%.
- Cost: a schema change plus a deterministic admission check; a rerun-your-check line in the implementer prompt.
- Risk: provenance is not correctness (2610.20927: supported entries right 92.2% vs 90.6% unsupported). The 18 unvetted directives would fail this gate and should be re-admitted or dropped.
- Disagrees: 2610.27406 (store no abstractions); 2612.07455's own edge over a plain summary is not significant.

### 3. Constraints pinned verbatim in every node, checked on the diff
Papers: 2606.22528, 2610.31778, 2610.31710. Targets #8, #9.
- Mechanism: extract the "how to work" and "do not" clauses of the kickoff into a short block. Re-send it in the system prompt of every node, retry and resume, never only inside history. Assert deterministically that the block is present in each dispatched prompt, and check prohibitions against the diff and tool log. Build the literal part of resume packets (paths, commands, errors) by extraction, not by summary.
- Measured: violation 0% to 30% after one compaction, back to 0% with a ~47-token pin; mechanical extraction 79.1% vs at most 16.0% recall.
- Cost: tens of tokens per call.
- Risk: only quotable rules can be pinned; pinned text is still not enforcement.
- Disagrees: 2610.31778 could not show dropped rules are significantly more often broken (p=0.28-0.33).

### 4. Code beats memory, and stored procedures need a read-back
Papers: 2610.30571, 2611.20922. Targets #4, #9, #3.
- Mechanism: add to lane instructions "when documentation, memory and code disagree, follow the code and report the conflict". Put a "verify the resulting state with a read" step in the task message itself whenever a stored procedure is injected. Turn reported conflicts into supersede candidates for the memory.
- Measured: following the code 4.2% to 91.4%; success with stale experience 46% to 91% with check-after-write, only 50% with a version notice.
- Cost: two sentences; read-back adds model calls (6.5 vs 4.0 per task with complete docs).
- Risk: during a deliberate migration the instruction file should win, so the rule needs a kickoff override.
- Disagrees: none directly; 2611.20922 shows "read docs first" works in the task message (99%) but not the system prompt (29%), so placement matters and conflicts with naive reliance on system-prompt pinning in item 3.

### 5. Searchable run record plus revision-triggered evidence on retry
Papers: 2611.39334, 2611.24357, 2612.12493, 2610.31710. Targets #6, #3.
- Mechanism: every node gets the paths of the run's transcripts, tool outputs and verdicts and the rule to search them before answering about earlier work. On a REFUTED verdict, pull the specific observations that supported the refuted claim into the retry prompt. Read captured output; do not re-run to recover the past.
- Measured: recall 22-35% to 81-94%; Pass@1 80.00% to 86.89%; re-executed calls differed 34% of the time.
- Cost: low; mostly prompt text and a selector keyed on file and check id.
- Risk: recall is not task success (2611.39334 did not measure it); transcripts may contain secrets and need redaction before being re-shown.
- Disagrees: 2610.27377 finds raw history does not help across tasks; this item is within-run only.

### 6. Trajectory struggle signals from blocked and repeated actions
Papers: 2608.06503, 2610.27377, 2611.14320. Targets #6, #3.
- Mechanism: parse node transcripts for environment-rejected actions and identical repeated tool calls. Use the count as the trigger for on-demand memory recall and as a candidate early-stop signal, first in shadow. Compare against final verifier verdicts before enforcing.
- Measured: gating recall on struggle beat eager injection 27.6% vs 25.3%; source lookups after a block led lessons-only by 10.4 points vs 3.7 otherwise. No paper here measures early stopping itself.
- Cost: deterministic log parsing.
- Risk: weakest item; effect sizes are small and repeated calls can be legitimate (re-running tests).
- Disagrees: 2610.27377 finds the gated second tier adds almost nothing over the short document alone (27.6% vs 26.9%).
