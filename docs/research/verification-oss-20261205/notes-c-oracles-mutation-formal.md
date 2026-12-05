# Research C: test-generation, mutation and formal-verification oracles

How open-source test-generation, mutation and formal-verification tools produce verified evidence, and how an agent orchestrator could call them. Written to compare against mini-ork.

Method and provenance:
- Repos were shallow-cloned read-only under `scratchpad/clones/<owner>_<repo>/repo`. No code from any clone was executed. Statements about behaviour come from reading source or docs. When I say "by code reading", I mean exactly that.
- Paper numbers come from arXiv HTML converted to markdown under `scratchpad/papers/`.
- Star counts, licenses and last-commit dates come from `gh api` on 2026-12-05. "Last commit" means the newest commit on the default branch.
- Anything I could not confirm is marked **[unconfirmed]**.

---

## 0. Cross-cutting summary: who decides, and where an LLM's word enters

| Tool | Decider (trust base) | Where an LLM's word enters |
|---|---|---|
| Qodo Cover | test exit code + Cobertura/JaCoCo coverage delta | test text; insert-line and indentation analysis; non-pytest single-test command rewrite; failure summaries |
| Meta ACH / TestGen-LLM | build + pass (TestGen-LLM: 5 runs) + kills mutant (+ coverage measured) | mutant generation; **equivalence judge** (LLM-as-judge); relevance to the concern (human review) |
| mutahunter | test exit code on mutant | mutant generation (all mutants come from the LLM); old versions also had an LLM "surviving mutant analysis" |
| Stryker / PIT / cargo-mutants / mutmut / cosmic-ray / gremlins | test runner outcome per mutant; timeouts; compiler or type checker | none (rule-based operators) |
| SWT-bench / TDD-Bench | test outcomes on base vs golden patch, plus coverage of patch lines | none in the harness. The generator is an LLM. |
| Otter / Otter++ | (eval) the harness. (selection) the base-run log class | planner, localisation, test text |
| Issue2Test | (eval) the SWT-bench harness | **"fails for the right reason"** is an LLM classification (`assertion_match`) |
| AutoVerus | Verus verifier + Lynette AST "compare" (spec and exec code unchanged) + `assume(`/`admit()` token ban | proof annotations only (untrusted, all checked) |
| Clover | Dafny for spec soundness and spec equivalence; **execution on samples** for code equivalence | **docstring equivalence is LLM-judged** |
| dafny-annotator | Dafny verifier. LLM output may only add `assert` / `invariant` / `decreases` lines | annotation text (untrusted, all checked) |
| Lean Copilot | Lean elaborator and kernel (each suggestion is executed; failing ones are dropped) | tactic text (untrusted) |
| Hypothesis ghostwriter | Hypothesis execution (no LLM at all) | none. It writes `st.nothing()` plus a TODO when it cannot infer a strategy. |
| Proptest-AI paper | execution-based validity and soundness, plus property-mutant kills | property text; property mutants are also LLM-written |
| Agentic PBT (Claude Code) | Hypothesis execution finds a failing input | **bug-vs-false-alarm triage** is an LLM rubric (56% of reports were valid) |
| diff-cover | coverage XML + `git diff` | none |

---

## 1. Qodo Cover (qodo-ai/qodo-cover)

- Repo: https://github.com/qodo-ai/qodo-cover. AGPL-3.0, about 5.7k stars, last commit 2025-06-24 ("Adding EOL. (#342)").
- **The README says since 2025-06-15: "This repository is no longer maintained. Please fork it."**
- It reimplements Meta's TestGen-LLM filter chain. Its roadmap cites "running 5 times as suggested by TestGen-LLM".

### Mechanism (read from source)
- Entry point: `cover-agent` CLI, implemented in `cover_agent/main.py`. Core loop: `cover_agent/cover_agent.py`. Validator: `cover_agent/unit_test_validator.py`. Runner: `cover_agent/runner.py`. Coverage parsing: `cover_agent/coverage_processor.py` (Cobertura, JaCoCo, LCOV).
- **Baseline.** `UnitTestValidator.run_coverage()` runs the user's test command. It `assert exit_code == 0`, so the existing suite must be green, then parses coverage as the baseline.
- **Per generated test,** `validate_test()`:
  1. Inserts the LLM test (and deduplicated imports) at a line number. **An LLM chose that line number** (`analyze_suite_test_insert_line.toml`, `analyze_suite_test_headers_indentation.toml`).
  2. Runs the full test command `num_attempts` times (`--run-tests-multiple-times`, **default 1** in `settings/configuration.toml`) and breaks on the first non-zero exit.
  3. On failure: rolls the file back to its original content and records `{"status":"FAIL","reason":"Test failed",...}`.
  4. On pass: re-parses coverage. If `new_percentage_covered <= current_coverage`, it rolls back with reason "Coverage did not increase". Any exception during coverage verification also rolls back ("Runtime error").
  5. Otherwise it keeps the test and raises the baseline. The return value is a dict with `status`, `reason`, `exit_code`, `stderr`, `stdout`, `test`, `processed_test_file`.
- **Stale-report guard.** `CoverageProcessor.verify_report_update()` requires the coverage file's mtime to be later than the test-command start time. A stale `coverage.xml` cannot fake a pass.
- **Diff mode.** `--diff-coverage --branch=<b>` shells into the `diff-cover` library with `--json-report` and measures changed-line coverage instead of whole-file coverage. `--use-report-coverage-feature-flag` accepts a coverage increase in any file. The two flags are mutually exclusive.
- **Exit.** `--strict-coverage` gives exit code 2 if the desired coverage is not reached by `max_iterations`.
- **Determinism.** Record/replay of LLM responses (`--record-mode`, `stored_responses/<test>_responses_<hash>.yml`), keyed by a hash of the source and test files.

### What makes it trustworthy, and its gaps
- The verdict comes from the exit code plus a coverage delta, both measured.
- **There is no assertion-strength check.** A test that executes new lines but asserts nothing is admitted. That gap is exactly what ACH's mutant kill closes (section 2).
- The LLM also rewrites the test command for non-pytest projects (`--run-each-test-separately` → `adapt_test_command_for_a_single_test_via_ai`). An LLM-edited test command is in the trust path.

### Inconclusive outcomes
- Timeout: `Runner.run_command` returns exit -1 and "Command timed out" (default `max_run_time_sec = 30`). The test is rejected, which is fail-closed.
- Flaky tests: any failure among N runs rejects the test, but N defaults to 1.
- Unparseable coverage type: it logs "You will need to check coverage manually for each passing test" and falls back to the raw report text.

### Cost and runtime
- One LLM generation call per iteration (`max_iterations=3`, `max_tests_per_run=4` by default), plus one full test-command run per candidate test.
- Token counts are tracked. There is a WandB trace option.

### Measured results
- The repo has no paper. TestGen-LLM, which it mirrors (arXiv 2402.09171), reports on Instagram Reels and Stories that 75% of test classes had a test that builds, 57% passed reliably (five runs), and 25% increased coverage. Engineers accepted 73% of recommendations.

### Ideas worth stealing
1. Rollback-by-construction. The candidate test edit is only persisted when every filter passes. The file is restored on any exception.
2. The artifact-freshness check (report mtime newer than command start). It is cheap protection against reading a stale oracle artifact.
3. Record/replay of LLM responses keyed by the hash of the inputs, so a validation run can be replayed deterministically.

---

## 2. Meta ACH, and mutahunter

### 2a. ACH: "Mutation-Guided LLM-based Test Generation at Meta" (arXiv 2501.12862, FSE Companion 2025)
- Paper: https://arxiv.org/abs/2501.12862. **Closed source.**
- Pipeline (Fig. 1 and Table 1 of the paper). There are three Llama-3.1-70B agents: "Make a fault", "Equivalence detector" and "Make a test to catch fault". The last one is a modified TestGen-LLM.
- The concern text (past privacy faults, regulations, and so on) is put into the mutant prompt. Mutants are delimited with `// MUTANT <START>` and `// MUTANT <END>`.
- Assurances are split explicitly:
  - **Boolean guarantees:** the test builds, passes consistently (non-flaky), and catches a fault no existing test catches.
  - **Probabilistic:** the test is relevant to the concern and follows the existing style. These go to human code review.
- **A candidate mutant must build and pass the existing tests,** meaning it survives them. Only then is it worth a test. "Once a mutant is found that builds and passes, the workflow terminates for the current class."
- Scale: 10,795 Kotlin classes → 31,677 mutants → 9,095 (29%) build and pass. **25% of those are syntactically identical to the original.** 4,660 were judged non-equivalent, leading to 571 accepted tests. Engineers accepted 73% of the tests and judged 36% privacy-relevant.

**Equivalent-mutant handling (section 5, the transferable part):**
- The LLM judge prompt answers yes/no plus an explanation, and may also answer "unsure".
- Precision and recall on 381 hand-labelled mutants:
  - unsure counted as equivalent: **P 0.79 / R 0.47**
  - unsure ignored: P 0.97 / R 0.44
  - adding a syntactic-identity check: P 0.90 / R 0.69
  - **adding a comment-stripping pre-pass: P 0.95 / R 0.96**
- 24% of the analysed mutants (93 of 381) were "misleading comment" mutants. The LLM had inserted only a comment claiming to introduce a bug. These account for 61% of all equivalent mutants.
- They chose to favour precision. A false "equivalent" verdict loses a test. A false "non-equivalent" verdict only wastes compute.
- Equivalence is weak-mutation, judged at the unit level.

**Mutation beyond coverage:**
- 277 of the 571 tests (49%) kill a mutant **without adding line coverage**. A coverage-only filter like Qodo's would have discarded them.
- TestGen-LLM covered more classes (32% vs 5.3%) but killed far fewer mutants (2.4% vs 15%).

**Open-source reimplementations (none official):**
- https://github.com/Luz7818/testforge (MIT, 1 star, Chinese README). It claims an end-to-end ACH reproduction with gates for "deterministic (anti-flaky)" and "falsifiable" (the test must kill at least one mutant the existing suite misses). It has a seeded mutant sampler and wall-clock and token budgets that still report partial scores. Its claims are **unvetted**.
- https://github.com/trbarron/mutation-agent (2 stars, no license). It drives mutmut or mutahunter, then LLM triage of mutants, then tests that kill survivors. **[unconfirmed beyond the search snippet]**
- MutGen (https://github.com/Amocy-Wang/MUTGEN) is Java, built on PIT and EvoSuite. **[not read]**

### 2b. mutahunter (codeintegrity-ai/mutahunter)
- https://github.com/codeintegrity-ai/mutahunter. AGPL-3.0, about 305 stars, last commit 2025-04-17 (v1.3.2). It is effectively dormant.
- **Current main** (`src/mutahunter/core/controller.py`, `runner.py`):
  - `mutahunter run --test-command ... --source-path ... --test-path ... --model gpt-4o-mini`.
  - It runs a dry run first and raises if the suite is red.
  - One LLM call produces all mutants for the file (`LLMMutationEngine.generate`).
  - For each mutant it swaps the mutant file in place (with a `.bak` backup) and runs the test command with a **fixed 30 s timeout**.
  - Exit code 0 means SURVIVED, 1 means KILLED, anything else is UNEXPECTED_TEST_ERROR. A Python `SyntaxError` is classed SYNTAX_ERROR.
  - The score is `killed / (killed + survived)`.
- **Bug found by code reading (not executed):** a timeout is mapped to `CompletedProcess(returncode=2)`, with the comment "# Mutant Killed". The controller then treats code 2 as unexpected and increments `self.unexpected_test_error_mutants`, which is never initialised. The result is an `AttributeError` that escapes `run()`'s `except MutationTestingError`. Also `timeout_mutants` is never incremented. Lesson: inconclusive outcomes need their own tested path.
- There is **no equivalent-mutant detection** in the code. The old README (Oct 2024, commit 8e01f8ca) claimed LLM mutants yield "fewer equivalent mutants", citing arXiv 2406.09843.
- **The Oct 2024 version (since removed)** had:
  - mutation restricted to lines covered by the coverage report (`run_mutation_testing_all` iterates `coverage_processor.file_lines_executed`);
  - `--diff` mode that mutated only git-modified lines (`GitHandler.get_modified_lines`);
  - LLM "surviving mutant analysis";
  - `gen-line` / `gen-mutation` test generators that targeted line and mutation coverage.
  These were removed in "Simplify project structure and remove unused components (#26)", 2025-03-06.
- Cost: the README sample shows "Total Cost: $0.00060" for 7 mutants with gpt-4o-mini. That is the project's own claim.

### Ideas worth stealing
1. **Concern-targeted semantic mutants.** Feed the bug class or past incident text into the mutant prompt. Keep only mutants that build **and survive** the current suite.
2. **A cheap rule-based equivalence pre-filter before any LLM judge.** Drop syntactically identical mutants and comment-only diffs. Run a 3-way judge (`equivalent` / `not` / `unsure`) and treat `unsure` as non-equivalent so precision stays high.
3. **Report "kills without new coverage" as a first-class metric.** It is the evidence that mutation adequacy, not coverage, carried the decision.

---

## 3. Multi-language mutation engines: machine-readable interfaces

### The shared schema
- **mutation-testing-report-schema**, https://github.com/stryker-mutator/mutation-testing-elements, at `packages/report-schema/src/mutation-testing-report-schema.json`. Package version 3.9.0, Apache-2.0, last commit 2026-12-05.
- JSON Schema draft-07 with `required: [schemaVersion, thresholds, files]`.
- Each `files[path].mutants[]` entry has `id`, `mutatorName`, `location{start,end}`, `status`, `replacement`, `description`, `coveredBy[]`, `killedBy[]`, `statusReason`, `testsCompleted`, `duration` and `static`.
- `status` is one of: `Killed | Survived | NoCoverage | CompileError | RuntimeError | Timeout | Ignored | Pending`.
- Metrics, verbatim from the Stryker docs page "mutant-states-and-metrics":
  - detected = killed + timeout
  - undetected = survived + noCoverage
  - valid = detected + undetected
  - invalid = runtime + compile errors
  - **mutation score = detected / valid**
  - covered score = detected / covered

### Per-engine table

| Engine | Repo / license / stars / last commit | Diff or incremental scope | Machine output | Runtime controls | Inconclusive handling |
|---|---|---|---|---|---|
| **StrykerJS** (JS/TS) | stryker-mutator/stryker-js · Apache-2.0 · about 3.5k · 2026-12-04 | `--incremental` (reuses `reports/stryker-incremental.json`; a git-like diff of code and tests; reuse rules below); `--mutate src/app.js:5-7` line ranges; `--force` | `json` reporter → `reports/mutation/mutation.json` (the schema above) | `timeoutMS` (5000) and `timeoutFactor` (1.5): `netTime*factor + timeoutMS + overhead`; `concurrency` (n-1); `coverageAnalysis perTest`; `ignoreStatic`; `dryRunTimeoutMinutes`; `thresholds.break` gives exit 1 | Timeout counts as detected. CompileError and RuntimeError are invalid, outside the denominator. NoCoverage is undetected. `checkers: ["typescript"]` pre-rejects type-invalid mutants. Interrupted runs save partial incremental results. |
| **Stryker.NET** | stryker-mutator/stryker-net · Apache-2.0 · about 2.2k · 2026-12-05 | `--since:<committish>` (only mutants in changed code; a changed test file marks covered mutants changed); `--with-baseline` (stores the report on disk, Azure or S3; reuses unchanged mutants; full report) | `-r json` (same schema) | `additional-timeout` (3000 ms) and `timeout-ratio` (1.5): `(init + coveringTests)*ratio + additional`; `break-at`; `concurrency` | Same states. `since` and baseline are labelled "experimental … false positives and false negatives". |
| **PIT** (Java) | hcoles/pitest · Apache-2.0 · about 1.9k · 2026-11-16 | `historyInputLocation` / `historyOutputLocation` (`withHistory`). Experimental: reuses KILLED if the class and killing test are unchanged, SURVIVED if no new or changed covering test. Docs: "introduce a degree of potential error". **The `scmMutationCoverage` goal was deprecated in 2024-10 and removed on 2025-02-03 ("remove scm mojo").** | `outputFormats` HTML / XML / CSV. The schema JSON needs a third-party plugin (Wmaarts/pitest-mutation-testing-elements-plugin, 12 stars). | `timeoutFactor` 1.25, `timeoutConst` 4000 ms, `threads`, `mutationThreshold`, `coverageThreshold`, `targetClasses` / `targetTests` | `DetectionStatus.java`: **TIMED_OUT, MEMORY_ERROR, RUN_ERROR, NON_VIABLE and EQUIVALENT are all `detected=true`.** The source comment on EQUIVALENT reads "Treated as detected although by definition it cannot be". |
| **cargo-mutants** (Rust) | sourcefrog/cargo-mutants · MIT · about 1.4k · 2026-10-19 | `--in-diff <diff file>` (mutants overlapping changed regions; the diff applies to code under test only, not test code); `--iterate` (skips previously caught or unviable mutants); `--shard k/n` | `mutants.out/`: `mutants.json` (all mutants, written before testing), `outcomes.json`, per-mutant `diff/` and `logs/`, `caught.txt` / `missed.txt` / `timeout.txt` / `unviable.txt`. `--list --json`. | Test timeout is 5× baseline with a 20 s minimum (`--timeout`, `--timeout-multiplier`, `--minimum-test-timeout`). Build timeouts are off by default because they can make builds flaky. | Exit codes: 0 all caught; **2 missed**; **3 timeouts**; **4 baseline already failing (nothing tested)**; **5 diff does not match the tree**; 6 invalid diff. Unviable (does not compile) is "inconclusive". |
| **mutmut** (Python, pytest only in v3) | boxed/mutmut · BSD-3 · about 1.6k · 2026-12-02 (3.10.0) | Built-in incremental: re-tests only functions whose source changed; tracks test files by content; git-detected non-Python changes trigger `warn`, `rerun` or `ignore` | `mutants/` dir with metadata; `mutmut export-cicd-stats` → `mutmut-cicd-stats.json` (counts); `mutmut results` / `show` / `apply`. No schema export (its `schemaVersion: 1` is a Shields badge). | Timeout = `(baseline + timeout_constant 1.0) * timeout_multiplier 15.0`; fork per mutant; `mutate_only_covered_lines` | `stats.py` maps exit codes: 1 or 3 = killed (pytest internal error counts as a kill), 0 survived, 5 or 33 no tests, 34 skipped, 36 and SIGXCPU timeout, -11/-9 segfault, 37 **"caught by type check"** (mypy or pyrefly JSON pre-filter), **any unknown code = "suspicious"** |
| **cosmic-ray** (Python) | sixty-north/cosmic-ray · MIT · about 670 · 2026-11-26 | `cr-filter-git` (lines changed vs a branch), `cr-filter-lines`, `cr-filter-pragma`, `cr-filter-operators`. Filters mark work items skipped in a SQLite session. | `cosmic-ray dump session.sqlite` → JSON lines `[WorkItem, WorkResult]`; `cr-report`, `cr-html`, `cr-xml`, `cr-rate` | Absolute `timeout` seconds in config; `cosmic-ray baseline`; `cr-http-workers` distributor | TestOutcome is `survived` / `killed` / **`incompetent`** (timeout counts as incompetent, not killed). WorkerOutcome is `normal` / `exception` / `abnormal` / `no-test` / `skipped`. |
| **gremlins** (Go) | go-gremlins/gremlins · Apache-2.0 · about 500 · 2026-12-04 | `--diff origin/main` (mutants inside the changed code); `--mutant <id>` single replay; `--coverage-profile` reuse **with a fingerprint** (`<path>.gremlins.json`); an unfingerprinted profile gives `"baseline_verified": false` | `--output out.json`: `test_efficacy`, `mutations_coverage`, counts, `baseline_verified`, `files[].mutations[]{id,line,column,type,status}`. **Stable IDs** like `file.go:Func:TYPE#n`. | Timeout = `max(coverage time, 1s) × 5` (`--timeout-coefficient`), `--timeout-min`, workers, `--test-cpu`, a memory limit | Statuses KILLED, LIVED, NOT COVERED, TIMED OUT, NOT VIABLE, **ERRORED** ("neither caught nor missed": counts toward neither metric), SKIPPED. Efficacy = K/(K+L). **Exit 19: every mutant TIMED OUT or ERRORED, "the tests judged none of them".** Exit 20: the diff touched no walked file. Exit codes are documented as stable "for scripts and agents". |
| **go-mutesting** | zimmski/go-mutesting (MIT, about 680, last commit 2021-06) and the maintained fork avito-tech/go-mutesting (MIT, about 290, 2026-10-02) | none built in | Avito fork: an HTML report maker plus `internal/models/report.go` (JSON per its test configs) **[shape unconfirmed]** | `--exec` script protocol with env vars `MUTATE_CHANGED`, `MUTATE_ORIGINAL`, `MUTATE_TIMEOUT`, …; exit 0 killed / 1 alive / 2 skipped / >2 unknown | `--blacklist` of MD5 checksums of known-equivalent mutants. The README says it is "badly implemented" because any source change changes every checksum. |

**StrykerJS incremental reuse rules (docs, verbatim):**
- A Killed mutant is reused if the culprit test still exists and is unchanged.
- A non-Killed mutant is reused if no new test covers it and no tests changed.
- Not detected: dependency or environment changes, snapshot files, static mutants.
- Detecting test changes depends on the runner. Jest and Vitest have full location info. The `command` runner reports nothing.

### Ideas worth stealing
1. **Normalise every engine into the mutation-testing-report-schema** and compute the verdict from that one shape. Detected and undetected decide the score. CompileError and RuntimeError are invalid and excluded. An orchestrator only needs a per-language "how to invoke + where the JSON lands" adapter.
2. **Make "nothing was judged" a distinct outcome.** gremlins exit 19 and cargo-mutants exit 4 are examples. Two related warnings: diff-cover's 100%-on-empty (section 7) and PIT's TIMED_OUT/RUN_ERROR=detected show how easily a gate becomes vacuous or inflated.
3. **Stable mutant IDs and single-mutant replay** (gremlins `--mutant`, Stryker `id`, cargo-mutants per-mutant diff files). This lets a "kill" be re-proven later, and lets LLM-written killer tests be tied to a specific ID.

---

## 4. Reproduction-test validity: SWT-bench, TDD-Bench/Otter, Issue2Test

### 4a. SWT-bench (logic-star-ai/swt-bench; NeurIPS 2024; arXiv 2406.12952)
- Repo: https://github.com/logic-star-ai/swt-bench. MIT, 93 stars, last commit 2026-11-04.
- Entry point: `python -m src.main --dataset_name princeton-nlp/SWE-bench_Lite --predictions_path <jsonl> --filter_swt --max_workers N --run_id X`.
- Reporting: `python -m src.report <run dir> --dataset lite`.
- Predictions are JSONL with fields `instance_id`, `model_name_or_path`, `model_patch`.
- Modes:
  - Unit-test mode (default): the prediction is a test diff added to the suite.
  - `--exec_mode reproduction_script`: exit code 0 means pass, 1 means fail. The suite is not run.
- **Validity rule** (`src/grading.py::get_resolution_success`):
  - The test patch is run on base and on base plus the golden patch, and the per-test transitions are compared against a baseline run without the test patch.
  - Resolved requires `pred_F2P ⊇ base_F2P`, **at least one new F→P**, and **no new P→F and no new F→F** compared with the baseline.
  - The generated tests must not break, or keep broken, any existing test.
  - Note: `get_eval_report` folds `x2p` (absent or errored before, passing after) into FAIL_TO_PASS. A test that merely errors on base, for example on an ImportError, counts as "failing".
- **Coverage delta** (`get_coverage_delta`, `extract_executable_lines`):
  - Measures coverage of the golden patch's executable changed lines: removed lines measured on pre, added lines on post. The tool is Python `trace.py --count`.
  - Gold coverage Δ is 71.8% on Lite, 69.1% on Verified and 65.1% on Full.
- **Measured (paper):**
  - SWE-Agent success rate S = 15.9% on Lite, 18.5% for SWE-Agent+ ("instructed to execute its tests"), whose F→P rate is 19.2%.
  - Filtering SWE-Agent's patches to those where all generated tests are F→P or P→P "more than doubles the precision … to 47.8%" at 20% recall.
- Cost and runtime: Docker; the README recommends x86_64, about 120 GB free disk, 16 GB RAM and 8 cores.

### 4b. TDD-Bench-Verified and Otter (IBM; ICML 2025; arXiv 2502.05368)
- Harness: https://github.com/IBM/TDD-Bench-Verified. Apache-2.0, 36 stars, pushed 2026-07-21. Command: `python -m tddbench.harness.run_evaluation`.
- It ships Otter's **generated tests** as JSON. **I found no Otter generator code release [unconfirmed].**
- **Metric:**
  - `tddScore(x,y) = failToPass(x,y) × adequacy(x,y)`.
  - `adequacy = (|cov(y,c_old) ∩ deleted lines| + |cov(y,c_new) ∩ added lines|) / (|deleted| + |added|)`. It is coverage of the patch's changed lines on the side where each line exists.
- The dataset was filtered: 44 of 493 instances were dropped. 25 had golden tests without F→P behaviour and **19 had zero coverage of the golden patch**.
- **Otter++ selection without the fix:** it generates five tests and runs them on c_old.
  - It discards any that pass.
  - It ranks the rest by failure class: **assertion failure > other failure > error**. Assertion failures are more likely to fail "for the right reason".
- **Measured (GPT-4o):** Otter 31.4% F→P, Otter++ 37.0%, zero-shot baseline 18.7%. Cost is about $0.06 per instance for Otter and $0.09 for Otter++. Otter makes 7–11 LLM calls.
- **As a patch filter:** dropping patches where all five tests fail gave 65–92% precision at 30–41% recall across 22 SWE-bench-Verified systems.

### 4c. Issue2Test (arXiv 2503.16320)
- Loop: generate a test, run it, then classify the outcome: compile error, runtime error or assertion failure. **An LLM then decides whether the assertion failure "is caused by the issue"** (`assertion_match`). If not, it refines.
- Error categorisation is invoked about 13.5 times per issue.
- Final validity is the external SWT-bench F→P.
- **Measured on SWT-bench-lite (276):**
  - 32.9% F→P (91 instances) with Claude 3.5 Sonnet at $0.66 per issue;
  - 30.4% with GPT-4o-mini at a median of $0.0521 per issue (mean 8.23¢, range 0.66–97¢).
  - It reproduced 20 issues no prior technique did.
- Code release: **[unconfirmed]**.

### Ideas worth stealing
1. **Patch-line adequacy as a second factor.** Multiply F→P by the coverage of the candidate patch's added and removed lines. A reproduction test that fails on base but never executes the changed lines is weak evidence.
2. **Failure-class ranking on base.** Prefer assertion failures over errors, so ImportError or fixture crashes do not count as reproduction. SWT-bench's own harness counts x→P as F→P, which is a hole worth not copying.
3. **The "no collateral damage" clause.** The new test patch must not add P→F or F→F to the existing suite. Apply the same patch filter to candidate fixes: keep a fix only if every generated test is F→P or P→P.

---

## 5. Formal verification with LLMs: checker as oracle

### 5a. AutoVerus / VeruSAGE (microsoft/verus-proof-synthesis)
- Repo: https://github.com/microsoft/verus-proof-synthesis. MIT, 144 stars, last commit 2026-08-24.
- Papers: AutoVerus (OOPSLA 2025, arXiv 2409.13082) and VeruSAGE (arXiv 2512.18436, NeurIPS 2026 E&D).
- Entry point: `cd autoverus && python main.py --input in.rs --output out.rs --config config.json`. Batch runs use `verify.py --name … --config-file …`. Phases: 5 initial candidates, then refinement, then up to 10 repair rounds.

**Keeping the LLM out of the trust base:**
- `veval.py::EvalScore.is_correct()` requires `verified > 0 and errors == 0 and not compilation_error and verus_errors == 0`. Verus runs with `--output-json --error-format=json`, and rustc JSON errors are parsed too.
- `utils.py::code_change_is_safe()` runs `cargo run --manifest-path utils/lynette/... -- compare -t orig.rs changed.rs`. This is an AST comparison in target mode: the LLM may add proof or ghost code but must not alter the spec or executable code.
  - It returns True, False, or **None** for unknown comparator errors, a third value.
  - `DEBUG_SAFE_CODE_CHANGE` can bypass it, which is a footgun.
- `verify.py::is_correct()` also rejects any output containing `assume(` or `admit()`, or marked `safe: false`. Interprocedural mode tracks added `#[verifier::external_body]`.
- **This is a token heuristic, not a semantic one.** `assume` inside a string or comment would also trip it, and other escape hatches are not listed.
- The `veval.eval` subprocess has **no timeout** (by code reading).

**Measured:**
- AutoVerus proves more than 90% of 150 Verus-Bench tasks, more than half within 30 s or 3 LLM calls.
- VeruSAGE-Bench: 849 system-level tasks. The hardest tasks average 15.3 min and $13.65 per task. In the no-lemma variant the best model proves only 41% of the hardest project at $96 per task.

### 5b. Clover: closed-loop verifiable code generation (ChuyueSun/Clover; arXiv 2310.17807)
- Repo: https://github.com/ChuyueSun/Clover. MIT, 52 stars, last commit 2025-05-12.
- Entry point: `cd clover && python exps.py --num-trial N --dafny-path $(which dafny) --model gpt-4o`.
- **Six consistency checks** (`clover.py::clover`): doc→body, body→doc, doc→spec, spec→doc, spec soundness, spec→body. Every one must pass.
  - **Spec soundness:** Dafny verifies body against spec. Formal.
  - **doc→spec:** the LLM regenerates the spec from the docstring, and `equiv_test_spec` builds Dafny lemmas asserting pre⇔pre' and post⇔post'. Dafny decides. Formal.
  - **doc→body and spec→body:** the LLM regenerates the body, and `equiv_test_code` **executes both bodies on sample inputs** and compares outputs. That is differential testing, not proof.
  - **body→doc and spec→doc:** **an LLM judges docstring equivalence** (`"YES" in s["doc_equiv"]`). This is where an LLM's word enters.
- `run_dafny` uses `/compile:0` with a 15 s timeout. An exception returns an empty string, which reads as not verified (fail-closed). Success is a string match on `"verified, 0 errors"` and not "File contains no code".
- **Measured:** up to 87% acceptance of correct CloverBench instances and **0 false positives on adversarial incorrect ones**. It found 6 incorrect programs in MBPP-DFY-50.

### 5c. dafny-annotator (metareflection/dafny-annotator; arXiv 2411.15143)
- Repo: https://github.com/metareflection/dafny-annotator. MIT, 22 stars, last commit 2025-11-01.
- Entry point: `python search.py --model … --benchmark-path DafnyBench/programs`. Greedy search inserts LLM-proposed lines at every program point and calls `dafny verify`.
- **Trust:** `program.py` only treats lines whose first word is in `ANNOTATION_KEYWORDS = ['assert','invariant','decreases']` as annotations. All three are proof obligations Dafny must discharge, so an annotation cannot weaken the spec, unlike `assume`.
  - Outcomes are `SUCCESS` ("0 errors"), `GOAL_UNPROVEN` ("postcondition" in output) and `FAIL`.
  - A timeout gives `FAIL` (default 10 s in `parallel_verify_batch`).
  - **By code reading, the code references `VerificationOutcome.ERROR`, which is not defined in the enum.**
- **Measured:** Llama-3.1-8B rises from 15.7% to 50.6% on DafnyBench after fine-tuning on DafnyBench plus the synthetic DafnySynth.

### 5d. Lean Copilot (lean-dojo/LeanCopilot; arXiv 2404.12534, NeuS 2025)
- Repo: https://github.com/lean-dojo/LeanCopilot. MIT, about 1.35k stars, last commit 2026-11-16.
- Tactics: `suggest_tactics`, `search_proof` (LLM tactics inside aesop best-first search) and `select_premises`.
- Models: native CTranslate2 through FFI, or `ExternalGenerator` and `ExternalEncoder` over HTTP (`external_model_api.yaml`: `POST /generate {name,input,prefix}` → `[{output,score}]`; `POST /encode`).
- **Trust:**
  - `hint` in `Frontend.lean`, when `checkTactics` is on, **elaborates each suggestion and drops those that error** (`Except.error _ => return none`). It shows remaining goals.
  - Suggestions that mention the current theorem's name are filtered out, which prevents circular self-reference, as are bare `aesop` suggestions.
  - The final proof is checked by the Lean kernel.
  - Whether `sorry` is filtered: **[unconfirmed]**.
- **Measured:** it automates 74.2% of proof steps vs aesop's 40.1%, and needs 2.08 manual steps vs 3.86.

### What a "formal lane" in an orchestrator needs (synthesised from the above)
- **Pinned checker binary and version.** Verus versions are pinned in the AutoVerus README. Dafny 4.3.0 is in the Clover setup.
- **JSON diagnostics** (Verus `--output-json`) fed back into repair prompts.
- **A per-call wall-clock timeout,** with timeout mapped to UNVERIFIED and never to a pass.
- **A spec-freeze guard.**
  - (a) An AST or semantic diff proving that only proof or ghost artefacts changed (Lynette `compare`).
  - (b) A deny-list of trust escapes: `assume`, `admit`, `external_body`, `sorry`, `{:axiom}`, `axiom`, `--no-verify`-style flags.
  - (c) Ideally an allow-list grammar for what the LLM may insert (dafny-annotator's keyword list).
- **Proof that the spec is not vacuous.** Clover's spec→doc and doc→spec loop is one approach. Another is to check that `ensures` is not trivially `true` and `requires` is not `false` (not seen in these repos; my suggestion).
- **Budget accounting.** VeruSAGE shows a long tail: 15 min to over an hour per hard task.

---

## 6. Property-based testing with LLMs

### 6a. Hypothesis ghostwriter (HypothesisWorks/hypothesis)
- Repo: https://github.com/HypothesisWorks/hypothesis. MPL-2.0 (the API reports "Other"), about 9.4k stars, last commit 2026-12-04 (6.170.28). Source: `hypothesis/src/hypothesis/extra/ghostwriter.py`.
- **Not an LLM.** It is deterministic introspection and templating over signatures, type hints and docstrings.
- CLI: `hypothesis write [--roundtrip | --equivalent | --errors-equivalent | --idempotent | --binary-op] [--style pytest|unittest] [-e EXC] FUNC...`. Python functions: `magic`, `fuzz`, `idempotent`, `roundtrip`, `equivalent`, `binary_operation`, `ufunc`.
- **An explicit abstention marker:** when it cannot infer a strategy it emits `st.nothing()` and prepends `# TODO: replace st.nothing() with an appropriate strategy`.
- Generated output is CC0.
- **Property validity is not checked by ghostwriter.** Running the test under Hypothesis is the check.

### 6b. Proptest-AI ("Can LLMs write good property-based tests?", Vikram, Lemieux, Sunshine, Padhye; arXiv 2307.04346)
- No tool repo. Data is on Zenodo (https://zenodo.org/doi/10.5281/zenodo.10967487).
- **Operational definitions (the transferable part):**
  - **Valid:** 100% of test-function invocations raise no runtime error, excluding property assertion errors.
  - **Sound:** 100% of invocations raise no property-assertion failure on the real implementation. This is execution-based. The assumption "an unsound property is likelier than a bug" is acknowledged as weak.
  - **Property coverage (strength):** an LLM writes **property mutants**, wrappers that call the real function and then corrupt its *output* to violate one property, for example reversing a cumsum. A property is covered if a valid and sound PBT kills at least one of its mutants. Because the mutation is applied to outputs, equivalent mutants are rarer.
- **Measured:**
  - A valid and sound PBT takes 2.4 samples on average (best model and prompt).
  - The soundness metric matches human labels at **precision 100%, recall 97%**.
  - Valid and sound tests kill 40–80% of property mutants.
  - GPT-4 covers 21% of documented properties across 40 APIs.

### 6c. Agentic PBT (Maaz, DeVoe, Hatfield-Dodds, Carlini; arXiv 2510.09907)
- Repo: https://github.com/mmaaz-git/agentic-pbt. 110 stars, **no license**, last commit 2025-11-03. It is a Claude Code prompt (`hypo.md`) plus a plugin, `scoring.py` and `run.py`.
- Loop: analyse the module, propose properties "strongly supported by evidence", write Hypothesis tests, run pytest, triage failures with a rubric (reproducibility check: "can you create a minimal standalone reproduction script?"), then write a bug report. The report includes the Hypothesis-shrunk failing input, a drop-in repro script and an optional patch.
- **Measured:**
  - 100 packages and 933 modules produced 984 reports.
  - On manual review **56% were valid** (95% CI 42–70%) and 32% were worth reporting. κ = 0.31 before consensus.
  - The top 21 reports by rubric score were 86% valid.
  - Cost was $5.56 per report, about $9.93 per valid bug, 8.8 min per module.
  - Five bugs were reported, three with patches merged (numpy, aws-lambda-powertools, tokenizers).
- **Where the LLM's word enters:** "is this failure a real bug or an unsound property?" The paper's 30–58% false-discovery CI shows this is the weak link. The ranking rubric helps but is also LLM-graded.

### Ideas worth stealing
1. **Admit an LLM property only if** it is valid and sound over N Hypothesis examples on the candidate. That is the Proptest-AI definition, and it maps directly onto an execution-decides gate.
2. **Measure property strength with output-mutating wrappers.** They are cheap, language-agnostic and rarely equivalent. They complement source-level mutants.
3. **Treat a failing property as a finding only when** Hypothesis has shrunk it to a minimal input **and** a standalone repro script reproduces it. Otherwise it is an unsound-property candidate (UNVERIFIED), not a bug.

---

## 7. Changed-line coverage: diff-cover

- Repo: https://github.com/Bachmann1234/diff_cover. Apache-2.0, about 850 stars, last commit 2026-12-04 (v12.0.0).
- Inputs: Cobertura, Clover or JaCoCo XML, or LCOV, plus `git diff` against `--compare-branch` (default `origin/main`, `...` range; `--diff-range-notation=..`). `--ignore-staged`, `--ignore-unstaged` and `--include-untracked` control the working tree.
- CLI: `diff-cover coverage.xml --compare-branch=origin/main --format json:report.json,markdown:report.md --fail-under=80 [--branch-coverage] [--expand-coverage-report] [--minimum-change N] [--show-uncovered]`.
- JSON (`report_generator.py::report_dict`): `report_name`, `diff_name`, `src_stats{path: covered_lines, violation_lines, percent_covered…}`, `total_num_lines`, `total_num_violations`, `total_percent_covered`, `num_changed_lines`.
- **Enforcement:** exit 1 when `total_percent_covered < fail_under`. A parse or IO error also exits 1 (fail-closed).

**Vacuity, as an orchestrator must know it:**
- `total_percent_covered()` **returns 100 when `total_num_lines == 0`**, meaning no changed line has coverage information.
- That happens with path mismatches (the README's top troubleshooting item: "No lines with coverage information in this diff"), non-source diffs, or lines coverage tools do not list. The last case covers multi-line statements unless `--expand-coverage-report` is used.
- `--minimum-change N` makes small diffs pass unconditionally.
- **A caller must read `total_num_lines` and map 0 to "not measured", not to 100%.**
- `--branch-coverage` treats partially covered branches as uncovered (needs Cobertura branch data).
- Sibling tool: `diff-quality --violations=<linter>` gives the same diff scoping for lint output.
- Hosted equivalent: Codecov's `codecov/patch` status measures "only lines adjusted in the pull request" (docs.codecov.com/docs/commit-status). Its behaviour with no coverable lines is not documented there **[unconfirmed]**.
- Cost: negligible. It post-processes the coverage XML and one `git diff`.

---

## 8. Inconclusive-outcome taxonomy (what counts as "kill" or "pass")

| Situation | Stryker | PIT | cargo-mutants | mutmut | cosmic-ray | gremlins | mutahunter | diff-cover | SWT-bench |
|---|---|---|---|---|---|---|---|---|---|
| Timeout | detected | detected | separate (exit 3) | separate `timeout` | **incompetent** | TIMED OUT (excluded from efficacy) | crashes (bug) | n/a | n/a |
| Compile error | invalid, excluded | NON_VIABLE = detected | unviable, excluded | n/a | incompetent/exception | NOT VIABLE, excluded | SYNTAX_ERROR | n/a | n/a |
| Runtime / harness error | invalid, excluded | RUN_ERROR = detected | n/a | unknown exit code is `suspicious`; pytest internal error (exit 3) is killed | abnormal | **ERRORED: neither** | unexpected | parse error gives exit 1 | errors on base count as F (x→P counted as F→P) |
| Nothing measured | NoCoverage = undetected | NO_COVERAGE | exit 4 if baseline fails | `no tests` | no-test | **exit 19 if none judged** | n/a | **returns 100%** | unresolved |
| Equivalent | manual Ignored | EQUIVALENT = detected | n/a | `disable_mutation_types` | pragma filter | n/a | none | n/a | n/a |

---

## 9. How an orchestrator would call these (lane recipes)

| Lane | Command (non-interactive) | Evidence artefact to parse | Map to PROVEN / REFUTED / UNVERIFIED |
|---|---|---|---|
| JS/TS mutation | `npx stryker run --reporters json --mutate 'src/a.ts:10-40' --incremental` (set `"thresholds": {"break": N}` in config; CLI form of `break` **[unconfirmed]**) | `reports/mutation/mutation.json` (schema) | score from detected/valid. Timeout ≈ detected. If valid = 0, UNVERIFIED. |
| .NET mutation | `dotnet stryker --since:origin/main -r json` | `StrykerOutput/**/reports/mutation-report.json` **[path unconfirmed]** | same |
| Java mutation | `mvn org.pitest:pitest-maven:mutationCoverage -DoutputFormats=XML -DtargetClasses=… -DhistoryInputFile=…` | `target/pit-reports/mutations.xml` | re-score: do not count RUN_ERROR, MEMORY_ERROR or TIMED_OUT as kills |
| Rust mutation | `cargo mutants --in-diff pr.diff` (`--list --json` only for listing) | `mutants.out/outcomes.json`, exit code | exit 4 means UNVERIFIED (baseline red); 5 or 6 UNVERIFIED (bad diff) |
| Go mutation | `gremlins unleash --diff origin/main --output out.json --fail-on …` | `out.json` (`baseline_verified`, stable IDs) | exit 19 or `baseline_verified:false` means UNVERIFIED |
| Python mutation | `mutmut run` then `mutmut export-cicd-stats` (or `cosmic-ray init/exec` + `cr-filter-git` + `cosmic-ray dump`) | `mutants/mutmut-cicd-stats.json` / JSONL | `suspicious` / `segfault` / `timeout` are UNVERIFIED buckets |
| Changed-line coverage | `diff-cover coverage.xml --compare-branch=<base> --format json:dc.json` | `dc.json` | `total_num_lines == 0` means UNVERIFIED, never 100 |
| Repro-test grading | SWT-bench / TDD-Bench harness (Docker) | per-instance report (F2P, P2F, coverage Δ) | F→P with Δ > 0 and no new P→F / F→F |
| Verus proof | `verus --output-json --error-format=json --multiple-errors 5 file.rs` plus Lynette `compare -t` | JSON | verified > 0, 0 errors, spec unchanged and no escape tokens give PROVEN; timeout gives UNVERIFIED |
| Dafny | `dafny verify file.dfy` (timeout wrapper) | stdout "N verified, 0 errors" | as above, with an annotation allow-list |
| Lean | `lake env lean file.lean` (kernel) | messages | no errors and no `sorry` warning **[sorry check is my suggestion]** |
| PBT | `pytest -p hypothesis --hypothesis-seed=… test_props.py` | junit / log | valid and sound gives an admitted property. A failure goes to repro and triage. |

---

## 10. Ideas mini-ork may lack

I judged coverage **only from the mini-ork summary in the brief**:
- three-valued verdicts;
- F2P replay with per-test overlap proof (pytest, jest and vitest; opaque exit-code delta otherwise);
- Python-only 6-operator AST mutation on changed files, at most 12 mutants, a 0.6 kill-rate floor that downgrades to UNVERIFIED, and NOT_APPLICABLE for non-Python;
- a shadow LLM suite-strengthening step that admits a test only if it passes on the candidate and kills at least one survivor;
- shadow metamorphic and differential testing;
- an independent cross-family reproduction test that must fail on base and pass on candidate;
- no formal lane, no changed-line coverage, no LLM mutants, no PBT generation.

| # | Idea (source) | Evidence | mini-ork covers? |
|---|---|---|---|
| 1 | Polyglot mutation by delegating to native engines and normalising to mutation-testing-report-schema (Stryker, PIT+plugin, cargo-mutants, gremlins, mutmut) | §3 table | **no**: Python only; others are NOT_APPLICABLE |
| 2 | Mutate only changed **lines** (Stryker `file:5-7`, cargo `--in-diff`, gremlins `--diff`, Stryker.NET `--since`, cosmic-ray `cr-filter-git`) | §3 | **partly**: changed *files*, Python only |
| 3 | Incremental reuse of mutant verdicts with explicit invalidation rules (Stryker incremental, PIT history, mutmut per-function hashes, cargo `--iterate`) | §3 | **unclear** |
| 4 | Distinct "nothing judged" outcome for a mutation run (gremlins exit 19, cargo exit 4, gremlins `baseline_verified:false`) | §3, §8 | **partly**: abstention exists as a principle; how timeouts and errors enter the 0.6 kill-rate denominator is not stated |
| 5 | Do not count timeouts or run errors as kills, or report them separately (contrast PIT's TIMED_OUT/RUN_ERROR=detected with gremlins' ERRORED counting toward neither) | §8 | **unclear** |
| 6 | Type-checker or compiler pre-filter for invalid mutants (Stryker `checkers`, mutmut `caught by type check`) | §3 | **unclear** |
| 7 | Changed-line coverage measurement for the candidate patch (diff-cover JSON; SWT-bench Δ; TDD-Bench adequacy) | §4, §7 | **no** (stated) |
| 8 | Vacuity guard: zero measured changed lines means UNVERIFIED, not 100% (diff-cover returns 100) | §7 | **partly**: matches the "abstention never passes" principle, but the instrument does not exist yet |
| 9 | Reproduction-test score = F→P × coverage of patch lines (tddScore) | §4b | **partly**: F→P plus per-test overlap proof; no patch-line coverage factor |
| 10 | Rank or require base failures by class: assertion failure > other > error (Otter++); don't count errors on base as reproduction (SWT-bench x→P hole) | §4 | **unclear**: "must fail on base" says nothing about *why* it fails |
| 11 | No collateral damage: generated tests must add no new P→F or F→F to the existing suite (SWT-bench resolution rule) | §4a | **unclear** |
| 12 | Use generated repro tests as a patch filter across candidates (keep a fix only if all tests are F→P or P→P; Otter: 65–92% precision) | §4 | **partly**: the cross-family repro test gates one candidate; no multi-test filter or ranking described |
| 13 | Repeat-run flake filter for admitted generated tests (TestGen-LLM: 5 runs; Qodo `--run-tests-multiple-times`) | §1, §2 | **unclear**: not mentioned for strengthening or repro tests |
| 14 | LLM-generated, concern-targeted semantic mutants that must survive the current suite (ACH) | §2a | **no** (stated) |
| 15 | Rule-based equivalence pre-filter (identical or comment-only) before an LLM equivalence judge with an `unsure` option (ACH: P/R 0.79/0.47 → 0.95/0.96) | §2a | **no** |
| 16 | Track tests that kill mutants without adding coverage (ACH: 49%) as evidence that mutation, not coverage, decided | §2a | **no** (no coverage measured) |
| 17 | Formal lane: verifier decides; the LLM may only add proof artefacts; spec-freeze AST diff (Lynette), escape-token ban (`assume(`, `admit()`), annotation allow-list (assert/invariant/decreases), timeout → UNVERIFIED | §5 | **no** (stated) |
| 18 | Clover-style consistency triangle (doc ↔ spec ↔ code), with spec equivalence proven by the verifier and code equivalence by execution | §5b | **no** for the formal parts; **partly** for the differential part (differential testing exists in shadow) |
| 19 | LLM property-based tests admitted only if valid and sound over N examples (Proptest-AI definitions) | §6b | **partly**: metamorphic relations are LLM-proposed and execution-decided, but there is no Hypothesis-style generator or shrinking |
| 20 | Property strength via output-mutating "property mutants" | §6b | **no** |
| 21 | A finding requires a shrunk counterexample plus a standalone repro script; otherwise it is an unsound-property candidate (Agentic PBT triage, 56% valid without it) | §6c | **unclear** |
| 22 | Artifact-freshness check: the coverage or report file must be newer than the command start (Qodo); fingerprinted reused baselines (gremlins) | §1, §3 | **unclear** |
| 23 | Stable mutant IDs plus single-mutant replay, so a "kill" by an admitted test can be re-proven later (gremlins `--mutant`, Stryker `id`) | §3 | **unclear** |
| 24 | Per-mutant timeout derived from baseline duration × factor + constant (Stryker, PIT, cargo, mutmut, gremlins) | §3 | **unclear** |
| 25 | Record/replay of LLM generations keyed by an input hash, for deterministic re-validation (Qodo) | §1 | **unclear** |

### Things to *avoid* copying (observed defects)
- diff-cover's 100%-on-empty and `--minimum-change` auto-pass.
- PIT counting RUN_ERROR, MEMORY_ERROR and EQUIVALENT as detected.
- SWT-bench folding x→P into F→P.
- mutahunter's timeout path, which crashes by code reading.
- AutoVerus's debug bypass of the spec-safety check and its untimed verifier subprocess.
- Clover's LLM-judged docstring equivalence counting as an equal vote alongside Dafny proofs.
- Qodo's acceptance of assertion-free tests that merely raise coverage.
