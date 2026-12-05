# How open-source coding agents verify their own output (research notes A)

Date: 2026-12-05. Method: shallow clones (read only, nothing executed) under
`scratchpad/clones/`, plus arXiv HTML for measured numbers (saved under `scratchpad/papersA/`).
Stars / license / push date from `gh api repos/<o>/<r>` on 2026-12-05; "last commit" is the
HEAD commit date of the default branch in the shallow clone. Anything I could not confirm from
source or paper is marked **unconfirmed**.

Quick legend for "who decides":
- **EXEC** = execution results decide
- **LLM-rank** = a prompted model ranks / picks, cannot accept on its own
- **LLM-approve** = a prompted model's yes can accept a patch
- **TRAINED** = a fine-tuned critic / reward model

---

## 1. Agentless (OpenAutoCoder/Agentless)

Repo: https://github.com/OpenAutoCoder/Agentless (MIT, ~2.1k stars, last commit 2024-12-22 `5ce5888`; effectively dormant). Paper: https://arxiv.org/abs/2407.01489

### What is verified, and where
| Check | Mechanism | File |
|---|---|---|
| Reproduction test generation | LLM writes a standalone script from the issue only. It must print exactly one of `Issue reproduced` / `Issue resolved` / `Other issues`. 40 samples per issue (1 greedy + 39 at T=0.8) | `agentless/test/generate_reproduction_tests.py` |
| Reproduction test validation on base | Each sampled test runs on the unpatched repo. It is kept only if the log contains `Issue reproduced` **and contains neither** `Issue resolved` nor `Other issues` | `agentless/test/run_reproduction_tests.py --testing`, `agentless/test/run_tests.py::txt_file_contains_string` (L57), L466-475 |
| Reproduction test selection | Tests are normalized (comments and docstrings removed, names normalized) and the most frequent surviving one wins. Ties go to the first to appear | `generate_reproduction_tests.py::test_selection` |
| Regression test set | (1) Run the whole existing suite on base and keep the PASSED tests (XFAIL is excluded on purpose). (2) A greedy LLM call lists the tests "that should not be run after applying the patch" because the fix may legitimately change them; those are removed. If the prompt is over 128k tokens, the list is halved until it fits | `agentless/test/run_regression_tests.py`, `agentless/test/select_regression_tests.py` |
| Patch candidates | 4 edit-location samples × 10 patches (1 greedy + 9 sampled) = 40 patches per issue | `agentless/repair/repair.py`, README_swebench.md L228-230 |
| Re-ranking | `agentless/repair/rerank.py::majority_voting`, described below | `agentless/repair/rerank.py` |

### When it runs, and what it gates
Agentless is a fixed pipeline with no agent loop. Verification only **ranks and filters** the 40 candidates. It never triggers a retry. Selection cascade in `rerank.py`:
1. Normalize each patch: parse old and new code to an AST, unparse, strip docstrings, re-diff (`agentless/util/postprocess_data.py::normalize_patch`). Empty normalized patches are dropped.
2. Regression filter: keep patches whose failing-regression-test count **equals the minimum across candidates**. This is a relative filter, so zero failures is not required. A missing regression result defaults to `[0]*10000`, i.e. it is treated as 10 000 failures.
3. Reproduction filter: also require the selected reproduction test to print `Issue resolved` (and neither of the other markers).
4. If step 3 empties the pool, fall back to regression-only. If that is empty too, vote over all non-empty patches.
5. Majority vote on normalized patch text. The tie-break is the earliest sample index (`key=(votes, -first_appear_idx)`).

### Inconclusive cases
- **No reproduction test reproduces on base:** the issue has no reproduction test and selection is regression plus vote only. 213/300 Lite issues got a base-reproducing test. Only **94** of those printed `Issue resolved` on the gold patch (paper §5.1.3). So more than half of the base-reproducing tests are wrong or incomplete, which is why reproduction is a filter with fallback and not a gate.
- **Flaky tests:** no explicit handling. A test that varies on base simply fails the base filter in that run.
- **Environment / harness exceptions:** `run_tests.py` catches exceptions and records `results[id] = False` (L620-627). An infra error is therefore indistinguishable from "did not pass", and is **not** an abstention.
- **No passing tests on base:** an empty regression list. `select_regression_tests.py` writes an empty selection and the regression filter becomes a no-op.

### Who decides
EXEC (string markers in stdout plus regression counts), then a vote. LLMs write the tests and prune the regression list but never rank or approve.

### Measured effect (SWE-bench Lite, GPT-4o; paper Table 4)
| Selection | Resolved |
|---|---|
| majority vote only | 77 (25.67%) |
| + regression filter | 81 (27.00%) |
| + reproduction filter | **96 (32.00%)** |

Pass@40 upper bound: 126 (42.0%). One greedy reproduction test gave 90 resolved; 40 samples gave 96 (Fig. 7). The README reports 50.8% on Verified with Claude 3.5 Sonnet (Agentless 1.5); no selection ablation was published for that.

### Ideas worth stealing
1. **Normalize, then vote.** Majority voting over AST-normalized patches, layered after execution filters. It is cheap, and the cascade falls back when a filter empties the pool.
2. **Sample many reproduction tests.** Keep the ones that reproduce on base with a tri-state marker protocol, then vote on normalized test text. This makes the oracle itself a selected artifact.
3. **LLM-pruned regression set plus a relative "fewest failures" filter.** It tolerates fixes that must break some existing tests.

---

## 2. AutoCodeRover and SpecRover (nus-apr → AutoCodeRoverSG/auto-code-rover)

Repo: https://github.com/AutoCodeRoverSG/auto-code-rover. `nus-apr/auto-code-rover` redirects there. License: **SONAR Source-Available License v1.0**, which is not OSI open source. ~3.1k stars. Default-branch HEAD is 2025-04-24 `585d3e63`; the repo was pushed 2026-11-01, presumably on another branch. Papers: ACR https://arxiv.org/abs/2404.05427, SpecRover https://arxiv.org/abs/2408.02232

### What is verified, and where
| Check | Mechanism | File |
|---|---|---|
| Does the issue contain reproduction steps? | An LLM yes/no gate. No steps raises `NoReproductionStep` and the reproducer is skipped | `app/agents/agent_reproducer.py::_issue_has_reproduction_steps` |
| Reproducer test | The LLM writes `reproducer.py`. It must raise `AssertionError` while the bug is present and exit 0 once fixed. `reproduced = returncode != 0 and "AssertionError" in stderr`. 120 s timeout. Up to 3 attempts | `app/data_structures.py::ReproResult` (L174), `app/task.py::execute_reproducer` (L420-450) |
| Reviewer agent (SpecRover) | Sees the issue, the test, base stdout/stderr, the patch, and patched stdout/stderr. Returns JSON `{patch-correct, test-correct, patch-analysis, test-analysis, patch-advice, test-advice}`, retried up to 5× until parseable. **The reviewer can declare the test wrong**, which regenerates the test with feedback | `app/agents/agent_reviewer.py`, `app/api/review_manage.py::_generator` |
| Regression validation | Run the full suite on base and on the patched tree. Pass iff `failures(patched) − failures(base)` is empty, where failures are FAILED/ERROR statuses | `app/task.py::_run_test_suite_for_regression_docker` (L223-250), `app/api/validation.py::evaluate_patch` |
| Lint in the patch retry loop | A Python syntax lint inside the patch-format retry loop (ACR paper §4.5) | ACR paper; exact file **unconfirmed** |
| Selection agent | When nothing is reviewer-approved, an LLM picks one patch from the regression-passing set, or from all patches if none pass | `app/agents/agent_select.py`, `app/inference.py::select_patch` |

### When it runs, and what it gates
- The reviewer runs every round: 5 rounds per generator and 3 patch attempts per run. A reviewer **yes** sends the patch to regression validation. A yes plus no regression ends the workflow and the patch is selected with `reason="reviewer-approved"` (`inference.py` L155-169). A no feeds the reviewer's analysis and advice back to the patch agent.
- 3 overall retries, cycling through the model list (`config.overall_retry_limit = 3`).
- Gotcha: `config.enable_validation` defaults to False. When it is off, `evaluate_patch` returns `True, "skipped all checks of the patch."` (validation.py L262-276).

### Candidates and selection
Candidates are all `extracted_patch_*.diff` files across retries. The first patch that is reviewer-approved and passes regression wins. Otherwise the selection agent picks: GPT-4-0125 hard-coded, root-cause → resolve-plan → choose. If the selection agent throws, `index = -1`, the last patch. Majority voting exists in code but is disabled (`if False:`).

### Inconclusive cases
- **No reproduction steps** in the issue: skip the reproducer and run patch-only (`write_patch_iterative`, regression-gated).
- **Reproducer never reproduces** after 3 attempts: fall back to patch-only.
- **Timeout:** reproducer `returncode = -1` with stderr "Test execution timeout." Note this is not `AssertionError`, so it counts as not reproduced. A regression `TimeoutError` returns `False`, i.e. a fail, not an abstain.
- **Unparseable reviewer output** after 5 tries: `InvalidLLMResponse`, which aborts the review generator.
- Gotcha: a test that **disappears** from the status map in the patched run (collection error) is not in the failure set, so it is not counted as a regression.

### Who decides
A mix. The LLM reviewer **can approve**, gated by regression tests. When nothing passes, an LLM picks.

### Measured effect
- SpecRover: 31.0% on Lite and 19.31% on full SWE-bench (Claude 3.5 Sonnet + GPT-4o), versus ACR at 19.0% on Lite.
- Reviewer accuracy on Lite, over 119 tasks with a reproducer: precision 50.0% (TP 26, FP 26), recall 61.9%, accuracy 64.7%. Without regression tests, precision is 48.3% (Fig. 6).
- ACR with SBFL: 19% → 22% on Lite.
- README claims 46.20% on Verified for v20240620; no ablation.

### Ideas worth stealing
1. **Joint review of test and patch, with base vs patched execution output side by side.** The reviewer may declare the test, not the patch, wrong, and the two co-evolve.
2. **Precision as a first-class metric.** Report how many accepted patches are right, not just pass@1, and only surface "accepted" patches.
3. **An evidence bundle shipped with the patch:** inferred function specs, reviewer analysis, selection reason.

---

## 3a. SWE-agent (SWE-agent/SWE-agent)

Repo: https://github.com/SWE-agent/SWE-agent (MIT, ~20.9k stars, main HEAD 2026-07-16 `3ea751c`, pushed 2026-11-23). Paper: https://arxiv.org/abs/2405.15793

### What is verified, and where
| Check | Mechanism | File |
|---|---|---|
| Lint-on-edit guardrail | The `edit` tool runs flake8 before and after the edit. Default select is `F821,F822,F831,E111,E112,E113,E999,E902`, overridable with `LINT_COMMAND`. Pre-existing errors are **line-shifted by the edit window and subtracted**; errors inside the edited window are not forgiven. If any new error remains, the edit is **undone**, and the model sees the errors, the would-be window and the original window, plus "DO NOT re-run the same failed edit command" | `tools/windowed_edit_linting/bin/edit`, `tools/windowed/lib/flake8_utils.py` (L137-141, `_update_previous_errors`) |
| Two-stage submit review | The first `submit` prints a checklist instead of submitting: re-run the reproduction script, delete it, revert any TEST files (`git checkout -- ...`), followed by the full diff. The second `submit` submits. `-f` forces a submit and is hidden from the model | `tools/review_on_submit_m/bin/submit`, `config/default.yaml` L47-63 (`SUBMIT_REVIEW_MESSAGES`) |
| Retry loop, "score" mode | An LLM reviewer scores each finished attempt `n_sample` times (default 5). Score = mean − `reduce_by_std`·std − `failure_score_penalty` when the exit status is not `submitted`. Stop at `accept_score` / `max_accepts`, `max_attempts`, or cost. If no score parses, the attempt gets −100 | `sweagent/agent/reviewer.py::Reviewer.review`, `ScoreRetryLoop` |
| Retry loop, "chooser" mode | Up to `max_attempts` full attempts. Then an LLM chooser, with an optional preselector, picks one index. If at least 2 attempts exited `submitted`, only those are considered | `sweagent/agent/reviewer.py::Chooser.choose`, `ChooserRetryLoop` |

### When it runs, and what it gates
- Lint runs on every edit and **blocks the edit itself**, before anything lands.
- The submit review blocks the first submit (soft; the model is trusted to comply).
- Retry loops are opt-in benchmark configs. Example: `config/benchmarks/250212_sweagent_heavy_sbl.yaml` uses chooser mode, `max_attempts: 10`, `cost_limit: 6.0`, Claude 3.7 attempts.

### Candidates and selection
- Chooser prompt: "You must choose a single index no matter what. If you cannot decide … choose the first one". On an invalid index or a chooser exception it falls back to `selected_indices[0]`. A preselector failure is ignored.
- Score mode ties are broken by fewest API calls (`get_best`).

### Inconclusive cases
- No tests are run by the framework. Testing is prompt-driven: "create a script to reproduce … rerun".
- Pre-existing lint errors are tolerated by baseline subtraction. Changelog L208 records a bug fix where pre-existing errors had blocked all edits.
- Reviewer query failures are skipped. All failed gives −100.
- Cost-limit exits are penalized via `failure_score_penalty`.

### Who decides
EXEC for lint. LLM-rank for the chooser. For the score loop, an LLM score crossing `accept_score` **stops the search**, so a model can accept the run. Note, though, that `get_best` still returns the best-scored attempt even if none crossed the threshold.

### Measured effect
- Linting guardrail on Lite (GPT-4 Turbo, Table 3): edit with linting **18.0%** vs edit without linting **15.0%** (−3.0) vs no edit tool 10.3%.
- 51.7% of trajectories have at least one failed (lint-rejected) edit. P(eventual success) is 90.5% before any failed edit and drops to 57.2% after one.
- Chooser/retry effect: README claims "SWE-agent 1.0 + Claude 3.7 SoTA on Lite/Verified/full" (Feb 2025, via tweets). The with/without numbers are **unconfirmed**.

### Ideas worth stealing
1. **Reject and revert an edit that introduces new fatal lint errors, using baseline subtraction.** Cheap, and it stops cascading errors early.
2. **A two-stage submit** that forces the agent to re-run its reproduction, clean scratch files and revert test edits, showing the diff.
3. **Reviewer score = mean − k·std over n samples, with a penalty for unclean exits.** It is uncertainty-aware ranking.

## 3b. mini-swe-agent (SWE-agent/mini-swe-agent)

Repo: https://github.com/SWE-agent/mini-swe-agent (MIT, ~10.3k stars, main HEAD 2026-09-03, pushed 2026-11-23).

**No verification mechanism in the framework.** I checked `src/minisweagent/agents/default.py` and `environments/{local,docker}.py`. Submission is a sentinel: the first output line must be `COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` **and** `returncode == 0` (`environments/local.py` L46-54). The SWE-bench prompt (`config/benchmarks/swebench.yaml` L33-109) only *asks* the agent to:
- reproduce, fix, re-run and test edge cases
- write `patch.txt` with `git diff -- <files>`, excluding tests and reproduction scripts
- verify the patch, then submit as a separate command

Nothing checks that it did. README news: "65% on SWE-bench verified in 100 lines". This is the no-verifier baseline.

---

## 5. Trae Agent (bytedance/trae-agent)

Repo: https://github.com/bytedance/trae-agent (MIT, ~12.2k stars, HEAD 2026-02-05 `e839e55`). Paper: https://arxiv.org/abs/2507.23370

### What is verified, and where
| Check | Mechanism | File |
|---|---|---|
| Completion gate | With `must_patch == "true"`, `task_done` is refused if the diff with test files stripped is empty ("ERROR! Your Patch is empty…") | `trae_agent/agent/trae_agent.py::_is_task_completed` (L236-249) |
| Tool-failure reflection | A failed tool result injects "The tool execution failed with error … Consider trying a different approach" | `trae_agent/agent/base_agent.py::reflect_on_result` |
| Regression pruning | Uses Agentless-style regression testing. The OSS README says "For regression testing, please refer to Agentless". A candidate passes iff its `regressions` list is empty. **If all candidates fail, all are kept** | `evaluation/patch_selection/trae_selector/selector_evaluation.py` L156-174, `evaluation/patch_selection/README.md` |
| Dedup | `clean_patch` normalization. The paper says unidiff-parsed, with whitespace and comments removed, and patches that fail to parse are discarded. Identical normalized patches are collapsed | `trae_selector/utils.py::clean_patch`, `selector_evaluation.py` L176-185 |
| Selector agent | An agent in the SWE-bench Docker image with bash and an editor. Prompt: "If needed, write and run unit tests to evaluate the correctness … Never avoid making a selection … Do not propose new patches … There must be at least one correct patch." | `trae_selector/selector_agent.py::build_system_prompt` |
| Majority voting over selector runs | Up to N selector runs. **Early stop once one id has more than N/2 votes.** The tie-break is the first id in Counter order | `selector_evaluation.py` L194-224 |
| Group tournament | The candidates are split into groups of `group_size`, and one winner is picked per group | `selector_evaluation.py::run_instance` |

### When it runs, and what it gates
Generation produces N trajectories, then pruning (dedup, then regression), then the selector. Pruning and selection are **offline ranking** in `evaluation/`. They are not inside the dev loop. Only the empty-patch gate runs live.

### Inconclusive cases
- All candidates fail regression: keep them all.
- Selector or sandbox exception: retry the whole group up to `max_retry` (20 in the README example).
- Forced choice: the selector cannot abstain.
- Evaluation-only detail: groups whose gold `success_id` is all 0 or all 1 are skipped and scored directly (`selector_evaluation.py` L99-145). This does not leak into selection, but the selector is only exercised on mixed groups.

### Who decides
EXEC prunes (regression), then an LLM agent picks (LLM-rank, with tools to execute tests), with a vote across runs.

### Measured effect (SWE-bench Verified, ensemble of 10; paper Tables 1-2, 4)
- Mixture of three LLMs: Average (random) 56.33%, Oracle 73.40%, **Trae Agent 65.67%**.
- Claude 3.7: average 61.33% → 66.40%.
- Ablations on Mixture: without pruning 61.80, without dedup 63.20, without regression 63.40, without majority vote 62.60, prompt-only selector 61.80.
- Pruning shrinks the ensemble space by 27.8% on average. Dedup removes 28.9% of redundancy.
- The regression filter is a coarse judge: precision 61.2%, recall 93.4%, accuracy 63.3%, over 20 000 patches.
- Leaderboard claim: 75.20% Pass@1 on Verified, a different, larger configuration.

### Ideas worth stealing
1. **Prune before selecting.** Normalize and dedup, then regression filter with "keep all if all fail". Ensemble size correlates with selector error: Pearson |r| 0.73–0.91.
2. **A selector agent with a sandbox that may write and run tests while choosing.** Use a majority vote with early stop at more than N/2.
3. **Group tournaments**, to keep selector context bounded with many candidates.

---

## 6. CodeMonkeys (ScalingIntelligence/codemonkeys)

Repo: https://github.com/ScalingIntelligence/codemonkeys (MIT, ~59 stars, HEAD 2025-01-28 `7c35e1a`; a research artifact). Paper: https://arxiv.org/abs/2501.14723

### What is verified, and where
| Check | Mechanism | File |
|---|---|---|
| Exit-code test protocol | Every model test is a standalone script. Exit **2** = issue not solved (expected on base), **0** = solved, **1** = crash or unexpected | `codemonkeys/prompts/shared_state_machine_prompts.py::EXIT_CODE_GUIDELINES` |
| Testing state machine | The model drafts a test, sees its output on base, and revises until it approves its own test. 10 samples at T=0.5, at most 8 iterations | `codemonkeys/stages/testing_state_machine.py`, `utils/abstract_state_machine.py` (`max_attempts = 8`) |
| Editing state machine | The model writes an edit, and **the edit and its test are revised jointly** from execution of the test on base and on the edited tree. 10 parallel machines × 8 iterations | `codemonkeys/stages/editing_state_machine.py` |
| Cross-voting | All 10 generated tests run on all 10 edits. Votes = number of tests with `exit_code == 0` on that edit | `codemonkeys/utils/majority_voting.py::get_patch_vote_pairs` |
| Top-3 filter | Sort by (−votes, len(patch)), dedup exact patch text, keep the top 3. **Ties go to the shorter diff** | `majority_voting.py::get_patches_for_selection` |
| Selection state machine | The model sees the issue, context, the 3 candidate diffs and an example test. It must **write new discriminating test scripts**, each run on base plus every candidate in parallel, then either write another test or emit `<chosen_candidate_fix_id>`. The prompt says: "test scripts can be buggy and should not be treated as oracles", "Bias against making a selection decision based only on your examination of the candidate diffs", and on identical results "bias towards simpler solutions" | `codemonkeys/stages/selection_state_machine.py`, `codemonkeys/prompts/selection_state_machine_prompts.py` |

### Inconclusive cases
- Base-run outputs of the voting tests are recorded (`generated_test_utils.py`, `test_outputs_on_empty_diff`). In `get_patch_vote_pairs` I found **no filter that drops tests which already pass on base**: any `exit_code==0` counts as a vote (**unconfirmed** whether a filter exists elsewhere).
- Misparsed output gets a formatting retry. An invalid chosen id is "treated as not making a selection" (L187-194). What is submitted downstream in that case is **unconfirmed**.
- `exec_timeout = 100 s`. Context overflow and max attempts have dedicated terminal states.

### Who decides
EXEC (test-pass votes) narrows to 3, then an LLM decides while generating new execution evidence. Model selection without the vote filter underperforms pure voting (paper §2.3).

### Measured effect (SWE-bench Verified, Claude 3.5 Sonnet)
- Random selection 45.8% → **CodeMonkeys 57.4%** → oracle coverage 69.8%. The selector recovers about half of the random-to-oracle gap. Cost about $2,300 for the whole benchmark.
- "Barrel of Monkeys", selecting over the top-4 leaderboard submissions plus its own: 80.8% coverage → **66.2%**, versus the best member's 62.8%.
- Per-method bars for the four selection methods are in Fig. 6, but the exact numbers are **unconfirmed**: shown only in the figure.

### Ideas worth stealing
1. **Every candidate ships with its own test, and all tests are cross-run against all candidates (N×N).** Votes come from tests the model wrote for other candidates.
2. **Selection-time discriminating tests:** a model whose job is to write tests that *separate* the finalists, run on base plus each finalist side by side.
3. **Heterogeneous ensembling.** Selection works over patches from different systems, not just IID samples.

---

## 7. Moatless Tools / SWE-Search (aorwall/moatless-tools, aorwall/moatless-tree-search)

Repos:
- https://github.com/aorwall/moatless-tools (MIT, ~646 stars, HEAD 2026-11-28). Its README says the author is "not actively working on Moatless Tools".
- The SWE-Search implementation is https://github.com/aorwall/moatless-tree-search (Apache-2.0, ~145 stars, HEAD 2025-01-13 `bc66ea6`).

Paper: https://arxiv.org/abs/2410.20285

### What is verified, and where (moatless-tree-search)
| Check | Mechanism | File |
|---|---|---|
| Value agent (per node) | After each action, an LLM gets the trajectory, the last action and its output, file context, the git diff so far and optionally an ASCII search tree. It returns an integer reward in an action-specific range, plus an explanation, plus **"Feedback to Alternative Branch"** for sibling expansions. `Reject`/`Error` actions get −100 | `moatless/value_function/base.py::get_reward`, `_build_system_prompt` |
| Coding value function (heuristic) | Test-count deltas: all tests pass → 100. **No tests run → 50.** Failures or errors increased → previous −25. Decreased → min(75, previous +25). No improvement → previous −25. Action failure → −100 | `moatless/value_function/coding.py` L120-190 |
| MCTS | UCT-style selection over nodes, with expansion, backtracking and termination by `max_iterations` / `max_finished_nodes` / `reward_threshold` | `moatless/search_tree.py` |
| Discriminator | Defaults to `MeanAwardDiscriminator` (finished node with the highest mean reward along its path). Alternatives are `BestRewardDiscriminator` and `AgentDiscriminator` (LLM, optionally a `MultiAgentDebate` with n agents × n rounds, over up to 5 finished non-empty-patch nodes, shown rewards and explanations) | `moatless/discriminator.py` |
| `VerifiedFinish` action | The finish action requires the agent to describe which tests it added or modified and how they verify the change. The text is checked by the value prompt, not executed | `moatless/actions/verified_finish.py` |

The current moatless-tools also has `value_function/swebench.py`. It scores against **gold SWE-bench data** (`resolved_by` spans), so it is a training/evaluation oracle, not a test-time verifier.

### Inconclusive cases
- No tests run gives a neutral 50, neither pass nor fail.
- When a structured-output parse fails in `get_reward`, the exception is re-raised.
- If the LLM discriminator returns no node id, it returns `None` (with a "return best_node" warning but no fallback in code). The SearchTree then defaults to the first finished node only if *no* discriminator is configured.

### Who decides
An LLM value function steers the search (ranking only), and an LLM or mean-reward discriminator picks the final node. Tests feed in only as observations and the heuristic coding value.

### Measured effect (SWE-bench Lite, paper Table 1)
| Model | Moatless-Adapted | SWE-Search |
|---|---|---|
| GPT-4o | 25.7 | 31.0 |
| GPT-4o-mini | 13.0 | 17.0 |
| Qwen2.5-72B | 18.0 | 24.7 |
| DeepSeek-V2.5 | 16.3 | 21.0 |
| Llama-3.1-70B | 13.6 | 17.7 |

Mean **+23% relative**. The value function alone picks the resolving solution 73% of the time; the debate discriminator raises that to **84%** (§3.5).

### Ideas worth stealing
1. **Value feedback that is written for sibling branches** ("don't try X again") and drives diverse re-expansion and backtracking.
2. **A cheap execution-delta progress reward** (failures up or down) as a per-step signal, with "no tests ran" treated as neutral, not success.
3. **A debate discriminator over finished trajectories**, as a ranking tie-breaker.

---

## 8. Aider (Aider-AI/aider)

Repo: https://github.com/Aider-AI/aider (Apache-2.0, ~50.4k stars, HEAD 2026-05-22 `5dc9490`). Benchmark write-up: https://aider.chat/2024/05/22/swe-bench-lite.html

### What is verified, and where
| Check | Mechanism | File |
|---|---|---|
| Auto-lint (default **on**) | Lints each edited file after edits are applied. Python uses tree-sitter syntax errors, `compile()`, and flake8 restricted to **fatal codes** `E9,F821,F823,F831,F406,F407,F701,F702,F704,F706`. Other languages use tree-sitter or a user `--lint-cmd`. Errors are shown with **tree-sitter context of the enclosing function or class** | `aider/linter.py` (`py_lint`, `flake8_lint` L136-170, `tree_context`), `aider/coders/base_coder.py::lint_edited` (L1681) |
| Auto-test (default off; `--test-cmd`, `--auto-test`) | Runs the test command. **Non-zero exit adds the output to chat** | `aider/commands.py::cmd_test` / `cmd_run(add_on_nonzero_exit=True)` (L993-1050) |
| Reflection loop | Lint or test errors become `reflected_message`, sent back as the next user turn, capped at **`max_reflections = 3`** | `base_coder.py` L100-101, L932-944, L1599-1623 |

### When it runs, and what it gates
After every edit-applying LLM reply. Lint is auto-committed ("Ran the linter"), and the user is asked "Attempt to fix lint errors?" (auto-yes with `--yes`). Nothing blocks the commit; the loop just retries the fix up to 3 times.

### Benchmark harness (SWE-bench Lite)
- "Plausible" means no outstanding edit, lint or test errors, against the **pre-existing** repo tests only.
- If not plausible, restart **from scratch**, alternating GPT-4o and Opus, up to 6 tries.
- If none is plausible, pick the attempt with the fewest edit/lint/test problems.

### Inconclusive cases
- **Linter binary missing** (`OSError`): prints "Unable to execute lint command" and returns None, which is treated as **clean** (`linter.py::run_cmd` L58-60). Fail-open.
- A **flake8 crash** becomes error text ("Error running flake8: …") that is returned as lint *errors*, so it is fed back to the model as something to fix. A toolchain failure is misattributed to the code.
- No baseline subtraction: pre-existing errors in a touched file are reported too, but only fatal codes are selected, which limits the noise.
- No flaky-test handling; there is a 3-reflection cap.

### Who decides
EXEC (lint and test exit codes). Retries are model-driven fixes.

### Measured effect (Lite, blog)
- Attempt 1 alone (GPT-4o): **20.3%**. With plausibility-gated retries up to 6 attempts: **26.3%**.
- Of plausible solutions, 27.6% (GPT-4o) and 21.3% (Opus) were actually correct, so "plausible" is a weak correctness proxy.
- Of first-attempt plausible solutions, 61/208 were correct.

### Ideas worth stealing
1. **A fatal-only lint select list plus `compile()` plus tree-sitter enclosing-scope context in the error message.** High signal, low noise.
2. **Plausibility-gated restart from scratch, alternating model families**, with a "fewest problems" fallback when nothing is plausible.
3. A counter-example to avoid: treating a missing linter as clean, and treating a linter crash as a code error.

---

## 9. R2E-Gym (R2E-Gym/R2E-Gym)

Repo: https://github.com/R2E-Gym/R2E-Gym (Apache-2.0, ~355 stars, HEAD 2025-07-13 `0d94c4e`). Paper: https://arxiv.org/abs/2504.07164. The repo also hosts the DeepSWE TTS reproduction (`reproduction/DEEPSWE_TTS_REPRODUCTION.MD`).

### What is verified, and where
| Check | Mechanism | File |
|---|---|---|
| Execution-free (EF) verifier | Qwen2.5-Coder-14B fine-tuned (SFT) on correct and incorrect trajectories. It reads the issue, the **full trajectory** and the patch, and answers `<judgement>YES/NO</judgement>`. Score = P(YES)/(P(YES)+P(NO)) from top-20 logprobs at a fixed token index, temperature 0 | `src/r2egym/agenthub/verifiers/run_ef_verifier.py`, `prepare_ef_verifier_input.py` |
| Testing agent (EB, reproduction) | A trained testing agent (Qwen-Coder-32B) writes `test_issue.py` with about 10 diverse tests (paper: M=10; 7 test rollouts in the main experiments). Each test patch is run against each candidate. `pred_reward = out.count("resolved")`, summed across test rollouts | `src/r2egym/agenthub/verifiers/run_reproduction_tests.py` (L35-90) |
| Regression (EB) | Runs the `run_tests_regression` command from the `r2e-edits/swebench-verified-v2` dataset. Score = number of PASSED | `run_regression_tests.py`, `trajectory.py::regression_pass_count` |
| Selection modes | **ef**: argmax EF probability. **eb**: keep the maximum regression pass count, then argmax reproduction score. **hybrid**: keep the top K/2 by EF probability → maximum regression count → maximum reproduction score → argmax EF probability | `src/r2egym/agenthub/verifiers/create_bestofn_aggregate.py` |

Provenance of `run_tests_regression` (whether derived from SWE-bench PASS_TO_PASS) is **unconfirmed**.

### Inconclusive cases
- No test patch for an instance: reward 0.
- A test-patch or candidate-patch **apply failure is only logged, and the tests still run** (L56-71). A failed apply can therefore score the base tree.
- Exceptions or a timeout of 600 s × 3 retries with backoff: reward 0.0, which is scored as a fail, not an abstention.
- Gotcha (my inference from code, impact **unconfirmed**): `out.count("resolved")` also counts "unresolved" / "not resolved".

### Who decides
The hybrid ranking uses TRAINED (EF) to pre-filter, EXEC to filter and rank, and TRAINED again as the tie-break. Ranking only, no approve.

### Measured effect (SWE-bench Verified, R2E-Gym-32B, 26 rollouts, Pass@26 = 64.4%)
- Pass@1 34.4%.
- Best@26: EF alone 42.8%, EB alone 43.7%, **hybrid 51.0%** (Best@16 hybrid 49.4%).
- Regression-only as the EB part: 47.4%. Agentless zero-shot tests in place of agent tests: 48.8%. Without the Top-n EF pre-filter: 49.8%.
- Diagnostics:
  - For most problems, **fewer than 20% of generated tests distinguish** correct from incorrect top-ranked patches.
  - "Toxic" tests (pass wrong, fail right) reach up to 10% of tests on some problems.
  - The EF verifier leans on **agent thoughts**: patch-only input drops Best@26 from 42.8 to 37.6.
  - Cost-efficiency: 5 extra **test** rollouts beat 5 extra **edit** rollouts (49.3% vs 48.4%).

### Ideas worth stealing
1. **Hybrid lexicographic ranking.** Execution evidence decides, and a learned score only pre-filters and breaks ties among execution-equivalent candidates.
2. **Measure generated tests for distinguishability and toxicity** across candidates, not just "fails on base".
3. **Scale test generation before scaling patch generation**, because it is cheaper and gains more per unit of compute.

---

## Cross-project observations
- **Every SOTA pipeline is multi-candidate.** The verifier's main job is *selection*: Agentless 40, CodeMonkeys 10×10, Trae 10, R2E 26, SWE-agent ≤10. Single-candidate systems (Aider, mini-swe-agent, plain SWE-agent) use verification only as retry feedback.
- **Generated reproduction tests are noisy oracles everywhere.**
  - Agentless: 94/213 base-reproducing tests are valid on gold.
  - R2E: fewer than 20% of tests discriminate; toxic tests occur.
  - CodeMonkeys tells the model "tests are not oracles".

  So most systems use them as *filters with fallback* or *votes*, never as sole gates.
- **Forced choice is the norm.** Trae's "never avoid making a selection", SWE-agent's "choose a single index no matter what", ACR's fallback to the last patch. None of these selectors can abstain. Only the gates (Agentless filters, Aider plausibility) have "no candidate passed" states, and even then they fall back to *something*.
- **Infra failure handling is mostly fail-to-false or fail-open, never abstain.**
  - Agentless exception → False.
  - ACR timeout → fail.
  - Aider missing linter → clean.
  - R2E exception → reward 0.

---

## Ideas mini-ork may lack

Judged **only** against the mini-ork verification summary in the brief. "No (not mentioned)" means the summary is silent; it may exist elsewhere.

| # | Idea (source) | Evidence of value | mini-ork covers it? | Note |
|---|---|---|---|---|
| 1 | Sample N candidates per task, AST-normalize, dedup, majority-vote (Agentless, Trae) | Agentless vote-only 77/300 on Lite; Trae dedup removes 28.9% of redundancy | **No** | One candidate per run; the candidate-pool API is unfed |
| 2 | Execution-filter cascade with fallbacks when a filter empties the pool: repro → regression-only → vote (Agentless); keep all if all fail regression (Trae) | 77 → 81 → 96 on Lite | **No** | Needs ≥2 candidates |
| 3 | Relative regression filter: fewest failures among candidates, not zero (Agentless) | Part of 77 → 81 | **No** | mini-ork's preserve level is absolute per candidate |
| 4 | LLM prunes passing tests that the fix is expected to change, before regression gating (Agentless, Trae) | Trae regression filter precision 61.2%, recall 93.4% | **Unclear** | Summary does not say how preserve treats intentionally changed behavior |
| 5 | Sample many reproduction tests, keep base-reproducers, vote on normalized test (Agentless) | 1 greedy test → 100 selected / 90 resolved; 40 samples → 96 resolved | **Partly** | mini-ork has one sealed, cross-family test that must fail on base; no sampling or voting |
| 6 | Tri-state test protocol separating "reproduced" from "test crashed / other issues" (Agentless markers; CodeMonkeys exit 2/0/1) | Agentless rejects tests printing "Other issues" on base | **Partly** | Three-valued verdicts and launcher abstention exist; unclear whether the repro test's own crash is distinguished from an assertion failure |
| 7 | Reviewer judges test and patch jointly from base vs patched output, and may declare the test wrong and regenerate it (SpecRover) | Reviewer precision 50% vs ~27% pass@1 baselines | **No** | Conflicts with mini-ork sealing; would need a separate unsealed track |
| 8 | Precision of the accept/reviewer signal measured against ground truth (SpecRover) | TP 26 / FP 26 / FN 16 | **Yes** | Judge-validity audit with Wilson bound |
| 9 | Evidence bundle with natural-language rationale (specs, reviewer analysis, selection reason) shipped with the patch (SpecRover) | Qualitative | **Partly** | Evidence ledger binds verdicts to a tree hash; NL rationale not mentioned |
| 10 | Edit-time lint gate with baseline subtraction: reject and revert edits that add new fatal errors (SWE-agent) | 15.0 → 18.0% on Lite | **No (not mentioned)** | Summary covers post-run verification only |
| 11 | Fatal-only flake8 list + `compile()` + tree-sitter enclosing-scope context in feedback, max 3 reflections (Aider) | Part of the 20.3 → 26.3 plausibility loop | **No (not mentioned)** | |
| 12 | Two-stage submit checklist: re-run repro, delete scratch scripts, revert test edits, show diff (SWE-agent) | Not ablated | **Partly** | Scope guards may cover test-file edits; the checklist step is not mentioned |
| 13 | Uncertainty-aware reviewer score: mean − k·std over n samples, penalty for unclean exit (SWE-agent ScoreRetryLoop) | Not published | **No** | mini-ork reviewers veto only |
| 16 | Rule gate: empty non-test diff or improper finish fails (Trae `must_patch`) | Trivial | **Likely yes** | An empty diff cannot satisfy the target level's per-test overlap; not stated explicitly |
| 17 | Selector agent with a sandbox that may write and run tests while choosing, plus majority vote with early stop at more than N/2, plus group tournaments (Trae) | Without vote −4.14 pts avg; prompt-only selector −4.08 | **No** | |
| 18 | Each candidate ships its own test; N×N cross-execution voting; top-k by votes, ties to shortest diff (CodeMonkeys) | Random 45.8 → 57.4 (with item 19) | **No** | |
| 19 | Selection-time discriminating-test writer: new tests run on base plus every finalist side by side, "tests are not oracles" (CodeMonkeys) | Recovers about half of the random-to-oracle gap | **Partly** | Differential testing exists (LLM proposes, execution decides) but not across competing candidates |
| 20 | Ensembling candidates from heterogeneous systems or model families (CodeMonkeys Barrel of Monkeys) | 66.2% vs best member 62.8% | **Partly** | Candidate-pool API exists, nothing feeds it |
| 21 | Per-step value function with natural-language feedback to sibling branches, MCTS backtracking (SWE-Search) | +23% relative on Lite | **No** | |
| 22 | Cheap execution-delta progress reward; "no tests ran" is neutral, not success (SWE-Search coding value) | Not separately ablated | **No** | mini-ork's abstention already treats "nothing ran" as not-pass at the end; there is no per-step signal |
| 23 | Debate discriminator over finished trajectories (SWE-Search) | Selection accuracy 73% → 84% | **No** | Would be ranking-only under mini-ork's no-approve rule |
| 24 | Plausibility-gated restart from scratch, alternating model families, "fewest problems" fallback (Aider harness) | 20.3 → 26.3% on Lite | **Unclear** | Lanes and revive/recover exist elsewhere in mini-ork; the summary does not say whether verification failure triggers a fresh cross-family attempt |
| 25 | Hybrid lexicographic ranking: learned pre-filter top-n → regression → repro → learned tie-break (R2E-Gym) | EF 42.8 / EB 43.7 → hybrid 51.0 | **No** | Fits the no-approve rule if the model only ranks within execution-equivalent candidates |
| 26 | Distinguishability and toxicity metrics for generated tests across candidates (R2E-Gym) | Fewer than 20% of tests discriminate; up to 10% toxic | **Partly** | Probe validity, mutation kill rate and oracle integrity measure tests against base and injected defects, not against competing patches |
| 27 | Scale test rollouts before patch rollouts (R2E-Gym) | +5 test rollouts 49.3 vs +5 edit rollouts 48.4 | **No** | |
| 28 | Keep agent self-assessment ("thoughts") away from judges; EF verifiers key on sentiment (R2E-Gym) | Patch-only input 42.8 → 37.6 shows reliance on thoughts | **Unclear** | Summary does not say what reviewers see. The no-approve rule limits the damage |
| 29 | Toolchain failure is an abstention, not pass or fail (anti-pattern in Aider, Agentless, R2E) | Several systems get this wrong | **Yes** | mini-ork already abstains on launcher and toolchain failure |
| 30 | Reviewer allowed to approve (SpecRover reviewer-approved + regression; SWE-agent `accept_score` stop) | SpecRover precision 50% | **No, by design** | A contrast, not a gap: mini-ork deliberately forbids model approval |
