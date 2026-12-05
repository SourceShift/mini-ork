# Research D: evaluation harnesses, provenance/attestation, flaky-test tooling, hermetic tests, judge reliability

Compiled 2026-12-05. Sources were read from shallow clones (read-only, nothing executed) under
`clones/`,
from `gh api repos/.../contents/...`, and from the web pages linked inline. Star counts and last-commit dates come from
`gh api` on 2026-12-05 (`stargazers_count`, newest commit on the default branch). Anything I could not confirm
from a primary source is marked **[unconfirmed]**.

## Repo metadata

| Project | License | Stars (approx) | Last commit (default branch) |
|---|---|---|---|
| [SWE-bench/SWE-bench](https://github.com/SWE-bench/SWE-bench) | MIT | 6.3k | 2026-09-02 |
| [SWE-bench/swe-bench-tasks](https://github.com/SWE-bench/swe-bench-tasks) (task tree the v5 CLI builds from) | n/a | 5 | pushed 2026-08-16 |
| [UKGovernmentBEIS/inspect_ai](https://github.com/UKGovernmentBEIS/inspect_ai) | MIT | 3.4k | 2026-12-05 |
| [in-toto/attestation](https://github.com/in-toto/attestation) | Apache-2.0 (from the LICENSE file; GitHub shows NOASSERTION) | 405 | 2026-10-21 |
| [in-toto/in-toto](https://github.com/in-toto/in-toto) | Apache-2.0 (from the LICENSE file) | 1.06k | 2026-08-27 |
| [slsa-framework/slsa](https://github.com/slsa-framework/slsa) | Community Specification License 1.0 | 2.0k | 2026-12-02 |
| [sigstore/cosign](https://github.com/sigstore/cosign) | Apache-2.0 | 6.5k | 2026-12-04 |
| [sigstore/rekor](https://github.com/sigstore/rekor) | Apache-2.0 | 1.24k | 2026-12-04 |
| [sigstore/sigstore-python](https://github.com/sigstore/sigstore-python) | Apache-2.0 (from the LICENSE file) | 342 | pushed 2026-12-04 |
| [in-toto/witness](https://github.com/in-toto/witness) (formerly testifysec/witness) | Apache-2.0 | 622 | 2026-09-21 |
| [actions/attest](https://github.com/actions/attest) | MIT | 197 | pushed 2026-12-01 |
| [pytest-dev/pytest-rerunfailures](https://github.com/pytest-dev/pytest-rerunfailures) | MPL-2.0 | 487 | 2026-10-07 |
| [dropbox/pytest-flakefinder](https://github.com/dropbox/pytest-flakefinder) | Apache-2.0 | 159 | 2022-10-26 |
| [UT-SE-Research/iDFlakies](https://github.com/UT-SE-Research/iDFlakies) (redirected from idflakies/iDFlakies) | NCSA (per pom.xml) | 35 | 2026-10-04 |
| [gmu-swe/deflaker](https://github.com/gmu-swe/deflaker) | MIT (per pom.xml) | 39 | 2019-12-31 |
| [AlshammariA/FlakeFlagger](https://github.com/AlshammariA/FlakeFlagger) | BSD-3-Clause | 11 | 2022-04-08 |
| [trunk-io/analytics-cli](https://github.com/trunk-io/analytics-cli) | MIT | 9 | 2026-12-02 |
| [bazelbuild/bazel](https://github.com/bazelbuild/bazel) | Apache-2.0 | 26.2k | 2026-12-04 |
| [NixOS/nix](https://github.com/NixOS/nix) | LGPL-2.1 | 18.1k | 2026-12-04 |
| [haizelabs/verdict](https://github.com/haizelabs/verdict) | MIT | 353 | 2025-11-05 |
| [ai-evals-course/judgy](https://github.com/ai-evals-course/judgy) | MIT | 108 | 2025-05-25 |
| [prometheus-eval/prometheus-eval](https://github.com/prometheus-eval/prometheus-eval) (metadata only, code not read) | Apache-2.0 | 1.1k | 2025-04-25 |

`testifysec/witness` is now a 0-star stub. Its description reads "Witness has moved to in-toto (github.com/in-toto/witness). TestifySec maintains its attestation tooling in rookery: github.com/aflock-ai/rookery". I did not inspect rookery.

---

## 1. SWE-bench harness

### Mechanism and entry points

- CLI (v5): `swebench eval verified -p preds.jsonl --run-id X`, `swebench eval verified --gold` (runs the reference patches), and `swebench report <run_id>`, which re-grades saved logs without containers (README). The old `python -m swebench.harness.run_evaluation` form still works.
- Every instance is a directory in the task repo. For example, [`tasks/sympy__sympy-20590/`](https://github.com/SWE-bench/swe-bench-tasks/tree/HEAD/tasks/sympy__sympy-20590) holds `Dockerfile`, `environment.yml`, `eval.sh`, `gold.patch`, `test.patch`, `tests.json`, `task.yaml` and `problem_statement.md`. `task.yaml` names `base_commit`, `image`, `log_parser` (e.g. `parse_log_sympy`) and `eval_type` (`pass_and_fail`). `swebench/task/checks.py` checks that the tree is well formed: required files and keys, and that the eval script brackets its output with `>>>>> Start Test Output` / `>>>>> End Test Output`.
- One image per instance: `ImageSpec.name` gives `sweb.eval.x86_64.<instance_id>:latest`, and `__` becomes `_1776_` on Docker Hub (`swebench/image_builder/image_spec.py`). The sample Dockerfile starts `FROM --platform=linux/amd64 ubuntu:jammy` and runs `apt update` without pinning. `environment.yml` pins exact conda builds. Images are referenced by the **`:latest` tag, not a digest**, so a rebuild can drift. This is a reproducibility gap.
- `swebench/harness/run_evaluation.py::run_instance`:
  1. Writes `patch.diff` and tries `git apply --verbose`, then `--3way`, then `--reject`, then `patch --batch --fuzz=5`. Before each retry it resets to a clean tree. If every command fails, it accepts the patch only when `git apply --check --reverse` proves it is already applied.
  2. Logs `git diff` before and after the eval script and flags any difference.
  3. Runs `/eval.sh` under `exec_run_with_timeout`. On timeout it appends `Timeout error: N seconds exceeded.` and raises `EvaluationError`, so no report is written.
  4. Writes `report.json`, `test_output.txt`, `run_instance.log`, `eval.sh` and `patch.diff` under `logs/run_evaluation/<run_id>/<model>/<instance_id>/`. `write_run_metadata` records which dataset, split and task repo the run was graded against, so a later re-grade cannot silently use the wrong one.
  5. Caches the report by `run_id` and `instance_id` only. The README warns that a different patch under the same run_id reuses the first result. The cache key is not content-addressed.
- `eval.sh` (example from the task repo):
  ```
  git checkout <base_commit> sympy/core/tests/test_basic.py   # resets any test-file edits made by the model
  git apply -v - <<EOF ... test.patch ... EOF                 # adds the F2P tests
  : '>>>>> Start Test Output'
  bin/test -C --verbose sympy/core/tests/test_basic.py        # only the test files touched by the PR
  : '>>>>> End Test Output'
  git checkout <base_commit> sympy/core/tests/test_basic.py
  ```
  `record_test_exit_code` (`swebench/harness/utils.py`) inserts `SWEBENCH_TEST_EXIT_CODE=$?` and echoes `>>>>> Test Exit Code: N` after the end marker. This is needed because the script runs `set -uxo pipefail` without `-e` and ends with a checkout, so the script's own exit status says nothing about the tests.
- Log parsers: `swebench/harness/log_parsers/{python,javascript,java,go,rust,ruby,php,c}.py` define per-repo or per-runner parsers (`parse_log_django`, `parse_log_sympy`, `parse_log_pytest_v2`, `parse_log_jest_json`, `parse_log_karma`, …). `PARSER_REGISTRY[test_spec.log_parser]` selects one.

### Grading: `swebench/harness/grading.py`

- `get_eval_tests_report` builds FAIL_TO_PASS and PASS_TO_PASS (plus the optional F2F/P2F) success and failure lists. `RESOLVED_FULL` requires F2P = 1 **and** P2P = 1. `PARTIAL` means 0 < F2P < 1 with P2P = 1.
- **Hardening present in the current code**, each with a comment explaining the exploit it closes:
  - A **skipped F2P test counts as failed**. Without this, "a patch that makes every F2P test skip lands in neither list and scores RESOLVED_FULL". For P2P, a skip still counts as maintained (`test_maintained`).
  - **`SUITE_RAN` regex**: an empty status map with no positive evidence that the suite ran (`Executed [1-9]… of`, `[1-9]\d* passing`, and similar) is **invalid, not a pass**. The regexes require non-zero counts because "karma logs 'Executed 0 of 0'", and under `EvalType.FAIL_ONLY` an empty map would otherwise score every F2P test as passing.
  - **Exit-code cross-check**: "A patch can print its own 'PASSED' lines (e.g. from a conftest.py hook)". A non-zero test exit code alongside a status map containing no FAILED or ERROR entry marks the log invalid.
  - Bad markers (`APPLY_PATCH_FAIL`, `RESET_FAILED`, `TESTS_ERROR`, `TESTS_TIMEOUT`) mean no status map.
  - A data-defect workaround: 676 truncated parametrized test ids in Verified are matched by prefix, and only when every candidate agrees on pass versus fail. A TODO says this belongs in a dataset revision.
- **Infrastructure failures**: `swebench/harness/infra_failure.py` (issue #586) classifies logs post hoc into `environment` (browser launch failed, no display, OOM, Docker daemon unreachable, DNS) or `ambiguous` (missing module, no tests collected, timeout). It is "advisory": `resolved` stays False, the scoring denominator does not change, and it never re-runs or drops an instance. The report gains `infra_failure` and `infra_failure_reason`.
- **Flakiness**: I found no rerun or flaky handling in the harness (no flaky/rerun/retry hits in `swebench/`). A timeout is a non-resolution.

### How SWE-bench Verified was validated ([OpenAI, 2024](https://openai.com/index/introducing-swe-bench-verified/))

- 93 Python developers, each screened with onboarding tests built from 50 hand-labelled samples. 1,699 random test-set samples, each labelled by 3 annotators, keeping the **highest** severity.
- Two filtering axes, each on a 0–3 scale where 2 or 3 means discard: (a) the problem statement is underspecified, and (b) the FAIL_TO_PASS tests reject valid solutions. Difficulty was labelled but not used to filter.
- 38.3% of samples were flagged as underspecified and 61.1% for unfair tests. In total 68.3% were filtered, leaving the final 500. The authors call the filter "likely overzealous".
- The same release added the containerized Docker harness. No reliability numbers were published.
- Follow-up: [OpenAI, Feb 2026, "Why we no longer evaluate SWE-bench Verified"](https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/) audited 138 problems that o3 did not consistently solve over **64 independent runs**. Each was reviewed by at least 6 engineers, and every flag was re-verified by another team. **59.4%** had material test or description flaws: 35.5% had narrow tests that enforce implementation details, 18.8% had wide tests that check unrequested behaviour, and 5.1% had other problems. All frontier models tested showed contamination. A later post, [*Separating signal from noise in coding evaluations*](https://openai.com/index/separating-signal-from-noise-coding-evaluations/), used an automated screen, then Codex investigator agents with several independent repeats per flagged task, then 5 human engineers. On a "731-task public split" (which benchmark this is: **[unconfirmed]**, probably SWE-Bench Pro) it estimates about 30% of tasks are broken, and agent and human categories agree 74% of the time.

### Papers showing that "passed" patches can be wrong, and how they strengthened the verdict

| Paper | What it found | How it strengthened the verdict |
|---|---|---|
| **SWE-Bench+** ([arXiv 2410.06992](https://arxiv.org/abs/2410.06992), v2 2024-10-10) | Studying SWE-Agent with GPT-4: 32.67% of "successful" patches were solution leaks (the fix appears in the issue text) and 31.08% were suspicious because of weak tests. The resolution rate fell from 12.47% to 3.97% after filtering. | Three authors independently reviewed patches against the gold patch (files and lines changed, intent) and resolved disagreements jointly. Categories: solution leak, incorrect fix, different files or functions changed, incomplete fix. They built **SWE-Bench+**: 548 issues created 2023-11-01 to 2024-08-22, after model cutoffs, with leaked-solution issues removed by hand. Reported rates on it: SWE-Agent+GPT-4 0.55%, AutoCodeRover+GPT-4o 3.83% ([HTML v2](https://arxiv.org/html/2410.06992v2)). |
| **"Are 'Solved Issues' in SWE-bench Really Solved Correctly?"** ([arXiv 2503.15223](https://arxiv.org/abs/2503.15223), Wang, Pradel, Liu, v2 2025-09-09) | **7.8%** of patches counted as correct still fail the developer-written test suite, because SWE-bench "overlooks non-modified test files": it only runs test files the PR touched, as the `eval.sh` above shows. **29.6%** of plausible patches behave differently from the gold patch, and manual inspection found **28.6%** of those divergent patches certainly incorrect. Combined effect: resolution rates are inflated by **6.2 absolute percentage points**. | (1) Run the **full developer test suite**, not just the touched files. (2) **PatchDiff**, a differential patch tester: an LLM generates tests that expose behavioural differences between the candidate and the reference patch, and humans then classify each divergence. |
| **UTBoost** ([arXiv 2506.09289](https://arxiv.org/abs/2506.09289), ACL 2025, [code](https://github.com/CUHK-Shenzhen-SE/UTBoost)) | Found 36 instances with insufficient tests and 345 erroneously passed patches. These change **40.9% of Lite and 24.4% of Verified leaderboard entries**, with 18 and 11 rank changes respectively. | **UTGenerator**, an LLM test augmentation step at about $1.6 per instance. Augmented tests run on both the gold and the candidate patch ("intramorphic testing"), and any discrepancy is flagged as suspicious. **Two authors adjudicate each discrepancy by consensus.** They also **fixed the log parser**: it split on the last suffix occurrence and missed multi-line test names; one django instance had 55 P2P tests unparsed. The paper says the parser fix changed annotations for 164/300 Lite and 271/500 Verified instances. Augmented tests and the new parser were upstreamed. The paper describes no flakiness check for generated tests ([HTML](https://arxiv.org/html/2506.09289)). |

### What makes the evidence third-party checkable
- Instance images are public (`swebench/…` on Docker Hub). Logs, `eval.sh` and `patch.diff` are kept per instance, and `swebench report` re-grades from logs alone. Run metadata pins which dataset the run was graded against.
- Weaknesses: `:latest` tags, unpinned `apt`, nothing signed, and a result cache keyed by run_id instead of the patch hash.

### Ideas worth stealing
1. **"Suite ran" evidence plus an exit-code cross-check**. An empty or zero-count result is invalid, and PASS lines that contradict a non-zero exit code invalidate the log. Together these block a patch that forges output.
2. **Reset the oracle test files to the base commit inside the eval script**, so the agent cannot edit the tests that judge it, and **run beyond the touched test files**. PatchDiff's 7.8% gap comes from not doing this.
3. **A tiered, advisory infrastructure-failure classifier** (`environment` vs `ambiguous`) that never changes the verdict or the denominator but makes triage queryable.

---

## 2. Inspect AI (UK AISI)

### Mechanism and entry points
- `inspect eval task.py --model … --epochs N`. Python entry points are `eval()` and `eval_set()`. Source is under `src/inspect_ai/{scorer,approval,log,_eval,…}`, and docs are `docs/*.qmd` (notably `scoring-policy.qmd`, `metrics.qmd`, `model-graded.qmd`, `handling-errors.qmd`, `approval.qmd`, `sandboxing.qmd`, `eval-logs.qmd`).
- **Scorers** (`scorer/`): code-graded ones are `match`, `includes`, `pattern`, `answer`, `choice`, `math` and others. Model-graded ones are `model_graded_qa` and `model_graded_fact` (`scorer/_model.py`).
  - **A grader panel**: pass a list of models (`model=[...]`) or bind a list to the `grader` role. Each model grades independently and the grades are combined with `reducer="majority"`. Under majority, a grade must come from **more than half** of the graders, otherwise the sample is unscored, "so a grader that returns no parseable grade withholds a vote rather than shrinking the panel". `"mode"` restores the old plurality rule.
  - `multi_scorer(scorers, reducer)` runs scorers concurrently and reduces their results. If every sub-scorer declines, it returns `Score.unscored(reason="scoring_failed")`.
  - **`cascade(threshold, **scorers)`** (`scorer/_cascade.py`) runs scorers cheapest first and stops at the first stage that settles the sample. It records `decided_by` in metadata and returns `scoring_failed` if no stage produced a real score. The docstring states the assumption plainly: earlier stages must not produce false positives.
- **Epochs and reducers** (`scorer/_reducer/reducer.py`): `mean` (the default), `median`, `mode`, `majority`, `max`, `at_least_{k}`, `pass_at_{k}`, `pass_k_{k}` and `collect`. Rules: unscored epochs are left out. `pass_at_k` and `pass_k` are unscored when fewer than k epochs have a usable value. `majority` counts NaN toward the panel size but never as a vote.
- **Three outcomes per scorer** (`docs/scoring-policy.qmd`):
  - A `Score` counts in the denominator.
  - Raising an exception records `sample.error`, and the sample is excluded from metrics.
  - `Score.unscored()` gives NaN, excluded from metrics, while keeping the reason and explanation.
  `EvalScore` records `scored_samples` and `unscored_samples` after reduction (coverage).
- **Actor-attributed reasons** (`ScoreReason` in `scorer/_metric.py`):
  - Model under test: `invalid_response_format`, `refusal`, `no_response`.
  - Measurement instrument: `grader_failed`, `scoring_failed`.
  - Operator: `excluded`, `zeroed`.
  Unparseable output from the model under test is **INCORRECT**; unparseable output from the **grader** is **unscored**.
- **Operator edits are logged with provenance**: `ScoreEdit` plus `ProvenanceData(timestamp, author, reason)` are appended to `Score.history`. Editing a score recomputes the log's metrics, and `recompute_metrics(log)` re-applies the policy to stored scores.
- **Errors and retries**: `fail_on_error` (a bool, a fraction, or a count), `retry_on_error=N`, which records the original errors in `error_retries`, `score_on_error`, and `continue_on_fail`. `handling-errors.qmd` warns: **"Retries and Distribution Shift"**. Retried samples get re-rolled, so a bug triggered by certain inputs gives those inputs more chances to succeed. "You should do some post-hoc analysis to ensure that retried samples don't have significantly different results than samples which are not retried."
- **Sandboxes**: Docker (compose) is built in, Kubernetes and others come through the extension API, and setup is per sample (files, script). The spec is recorded in the log (`EvalSpec.sandbox`), and `sandbox_prebuilt` and `sandbox_cleanup` are config fields.
- **Approval policies** (`approval/`): `ApprovalPolicy(approver, tools=glob, arguments={arg: glob})`. Decisions are `approve | modify | reject | terminate | escalate`. Approvers chain (e.g. `human` for `bash` and `python`, `auto` for the rest), and any tool call no approver handles is rejected.
- **Reproducible grading** (`model-graded.qmd`): by default the grader uses provider defaults, often temperature 1.0 with no seed, so "grades for borderline answers can change from run to run". The fix is to pass a `get_model(..., config=GenerateConfig(temperature=0, ...))` grader. Some APIs reject `seed`.

### Eval log as evidence
- The format is `.eval`, a compressed binary log with incremental sample access, and the default since v0.3.46. JSON is also available.
- `EvalSpec` records `eval_id`, `run_id`, task name, version, file and args, solver and args, the dataset (name, location, sample_ids), the sandbox spec, the model and its generate config, `model_roles`, `config` (epochs, limits, retry and fail policy), **`revision: EvalRevision(type="git", origin, commit, dirty)`**, **`packages`** (versions), scorers, and metrics definitions. Each sample carries messages, events, scores, `error` and `error_retries`, plus limit hits.
- Credentials are redacted by **name** (`*key`, `*token`, `*secret`, `*password`, `auth*`, `cookie`, and `user:pass@` in URLs). The docs call this "best effort".
- **No signing of logs** that I could find. The only hashing (`blake2b` in `log/_recorders/eval.py`) checks prefixes during incremental writes. The log is trusted because it is complete and re-scorable, not because it is cryptographically bound.

### Inconclusive outcomes
Errors, unscored results, `NOANSWER` and limits are distinct states. Unscored results never enter the denominator, and coverage counts are reported alongside the metric.

### Measured results
No harness-reliability numbers are published; this is a framework.

### Ideas worth stealing
1. **An actor-attributed abstention vocabulary**: model under test, grader instrument, scorer, or operator. Abstentions are excluded from the metric but reported as **coverage**, and operator overrides are kept as provenance-stamped edit history.
2. **A grader panel with strict majority**, where an unparseable grade withholds its vote but still counts toward the panel size, so a broken grader cannot shrink the quorum. Pair it with a **cheap-first cascade** that records `decided_by`.
3. **Retry-bias auditing**: store `error_retries` and compare retried and non-retried samples before trusting the aggregate.

---

## 3. in-toto, SLSA, Sigstore and Witness: attesting verification outcomes

### in-toto Attestation Framework ([spec](https://github.com/in-toto/attestation/tree/main/spec))
The structure has three layers:
- **Envelope**: DSSE v1 is recommended. ITE-5 requires multiple signatures, an authenticated `payloadType` of `application/vnd.in-toto+json`, and no reliance on canonicalization. Per `spec/v1/envelope.md`, the Sigstore bundle supports DSSE but is not ITE-5 compliant because it allows a single signature.
- **Statement**: `{_type: https://in-toto.io/Statement/v1, subject:[{name, digest}], predicateType, predicate}`.
- **Predicate**: the content.

`DigestSet` supports **`gitCommit`, `gitTree`, `gitBlob` and `gitTag`** (`spec/v1/digest_set.md`), so a git tree hash can be the subject directly.

Relevant predicates (`spec/predicates/`):
- **`test-result` v0.1** (`https://in-toto.io/attestation/test-result/v0.1`): `{result: PASSED|WARNED|FAILED, configuration: [ResourceDescriptor], url, passedTests[], warnedTests[], failedTests[]}`. One attestation per test-suite invocation, and the subject is the source tested (e.g. `gitCommit`). The stated use cases are a policy asserting "that all tests were in fact run" and "that all required tests passed", possibly for a subset (device A versus C). **There is no inconclusive or abstain value.**
- **`svr` v0.2, Simple Verification Result** (`https://in-toto.io/attestation/svr/v0.2`): `{verifier:{id (version it when the logic changes), policies:[ResourceDescriptor] (required; [] if none)}, timeCreated, properties:[...]}`. It lists **only the properties that passed**, so a missing property means not verified. That matches three-valued semantics: PROVEN goes into `properties`, while REFUTED and UNVERIFIED are both absent. The SVR does not include what is needed to reproduce the result; the verifier "MAY generate additional provenance".
- **`vuln` v0.1/v0.2**: `scanner{uri, version, db{uri, version, lastUpdate}, result[]}`. An empty result means nothing was found. The useful pattern is that the instrument and its database version are recorded alongside the verdict.
- **`vsa`** forwards to SLSA VSA (below). `runtime-trace` records system events during a step.

### SLSA ([spec](https://github.com/slsa-framework/slsa/tree/main/spec))
- **Verification Summary Attestation** (`spec/verification_summary.md`, `predicateType: https://slsa.dev/verification_summary/v1`). Fields:
  - `verifier{id, version{component: version}}`, `timeVerified`, `resourceUri`.
  - **`policy{uri, digest}`**.
  - **`inputAttestations[{uri, digest}]`** ("MUST contain … all the attestations used").
  - **`verificationResult: PASSED|FAILED`**.
  - **`verifiedLevels[]`** (the highest level per track, plus verified properties).
  - `dependencyLevels{level: count}`, `slsaVersion`.

  The required consumer steps are:
  1. Verify the envelope signature against preconfigured roots.
  2. Check that the subject digest matches the artifact.
  3. Check the predicateType.
  4. Check that the verifier matches the signing key.
  5. Check `resourceUri`.
  6. Check that `verificationResult == PASSED`.
  7. Check that `verifiedLevels` contains what is expected.

  The spec warns: "A VSA does not protect against compromise of the verifier". Consumers MUST accept only specific (signer, verifier) pairs.
- **Build L3 "Provenance is Unforgeable"** (`spec/build-requirements.md`): signing secrets "MUST NOT be accessible to the environment running the user-defined build steps", and "Every field in the provenance MUST be generated or verified by the build platform in a trusted control plane." In mini-ork terms, the agent's own process must not be able to produce or alter the verdict.
- **`SLSA_BUILD_REPRODUCED`** (`spec/verified-properties.md`, draft v1.3): the artifact was "reproduced by two or more independently operated build platforms". Each platform must produce its own attestation, and the output digests must be identical. The FAQ separates "reproducible" (bit-for-bit) from "verified reproducible" (independent platforms corroborate), and adds that reproducers "must truly be independent".

### Sigstore
- **cosign** (`doc/cosign_attest-blob.md`, `cosign_verify-blob-attestation.md`, `cosign_verify-attestation.md`):
  - `cosign attest-blob --predicate p.json --type <slsaprovenance|link|spdx|cyclonedx|vuln|openvex|custom|URI> --bundle out.sigstore.json <blob>` works keyless (Fulcio OIDC certificate) or with `--key` (file, KMS for AWS/GCP/Azure, or Vault).
  - Verification: `cosign verify-blob-attestation --bundle … --certificate-identity … --certificate-oidc-issuer …`, or with `--key`, `--check-claims`, which defaults to true and confirms the blob digest appears in the in-toto subject. Verification also takes `--rekor-threshold` (default 1; 0 skips the transparency log, and then "artifacts cannot be publicly verified") and `--timestamp-threshold` for RFC 3161 timestamps.
  - For OCI images, `cosign verify-attestation --type T --policy <rego|cue>` evaluates policy over the attested predicate.
- **Rekor** ([README](https://github.com/sigstore/rekor)): an append-only transparency log offering inclusion proofs and log-integrity verification. The public instance runs at a 99.5% SLO with a **100 KB attestation size limit**. Rekor v1 is in maintenance mode; v2 is tile-based (Trillian-Tessera, `rekor-tiles`). Public log entries are public, so private verdicts need a private instance or should skip the log.
- **sigstore-python**: the CLI is `sigstore attest --predicate FILE --predicate-type TYPE`, but the CLI **restricts `--predicate-type` to the SLSA provenance URIs** (`choices=list(PredicateType)` in `sigstore/_cli.py`). The Python API `sigstore.dsse.StatementBuilder().subjects(...).predicate_type(<any str>).predicate({...}).build()` accepts any type. Building and signing that statement as a custom predicate is plausible from the API shape, but I did not trace the signing call **[unconfirmed]**.
- **GitHub `actions/attest`**: accepts a custom `predicate-type` plus `predicate` or `predicate-path` for `subject-path` or `subject-digest`. Public repos use the public-good Sigstore instance; private repos use GitHub's private instance (README).

### Witness (in-toto/witness, go-witness v0.12.0)
- `witness run -s <step> -k <key> -- <cmd>` wraps a command. It records **material** (file hashes before), **command-run** (`cmd`, `stdout`, `stderr`, `exitcode`, and optional ptrace of `processes` with opened files, Linux only and experimental) and **product** (file hashes after), plus environment, git, CI and other attestors (`docs/attestors/`: `sarif`, `sbom`, `secretscan`, `vex`, `network-trace`, `lockfiles`, `slsa`, `policyverify`, …). It signs an **attestation collection** in a DSSE envelope and can store it in Archivista.
- **Policy** (`docs/concepts/policy.md`): a *signed* DSSE document (`https://witness.testifysec.com/policy/v0.1`) with `expires`, which always fails once passed; `roots` and `publickeys`; `timestampauthorities`; and `steps{name, functionaries (key ids or X.509 cert constraints, including SPIFFE URIs), attestations[{type, regopolicies[]}], artifactsFrom[]}`. `witness verify` runs these steps:
  1. Verify signatures.
  2. Map each signer to a trusted functionary for that step.
  3. Optionally check a trusted timestamp.
  4. Check **material and product consistency across steps** (`artifactsFrom`).
  5. Evaluate Rego, where any `deny[msg]` fails (e.g. `input.exitcode != 0`).

  It exits 0 only if everything passes.
- The **`policyverify` attestor** emits a SLSA VSA for each `witness verify` invocation: verifier, timeVerified, policy, inputAttestations, and so on.

### How an agent run's verdict could be published as a signed, verifiable attestation (synthesis, not an existing tool)
```jsonc
// DSSE envelope, payloadType application/vnd.in-toto+json
{ "_type": "https://in-toto.io/Statement/v1",
  "subject": [ {"name": "fix-tree", "digest": {"gitTree": "<post-fix tree>"}},
               {"name": "patch.diff", "digest": {"sha256": "<patch>"}} ],
  "predicateType": "https://slsa.dev/verification_summary/v1",   // or SVR v0.2, or a custom URI
  "predicate": {
    "verifier": {"id": "https://<org>/mini-ork/verifier/code-fix", "version": {"engine": "<engine commit>"}},
    "timeVerified": "...", "resourceUri": "git+https://<repo>@<base commit>",
    "policy": {"uri": "<kickoff/recipe contract>", "digest": {"sha256": "<sealed checks>"}},
    "inputAttestations": [ {"uri": "verifier_test.json", "digest": {"sha256": "..."}},
                           {"uri": "verdict.json",       "digest": {"sha256": "..."}} ],
    "verificationResult": "PASSED",            // VSA has only PASSED/FAILED: publish only PROVEN, or use SVR
    "verifiedLevels": ["MINIORK_LEVEL_..."] } }
```
- Signing keys must live outside the agent's sandbox (the SLSA L3 rule). The signer then becomes the engine, not the run.
- VSA and test-result have **no "inconclusive" value**. Two ways to keep UNVERIFIED distinct:
  - (a) Emit an SVR whose `properties` lists only PROVEN properties; absent means not proven.
  - (b) Use a custom predicate with an explicit `PROVEN | REFUTED | UNVERIFIED` plus the abstention reason.
- Third-party check: `cosign verify-blob-attestation --bundle … --key engine.pub --type <URI> <patch.diff>`, then a Rego or CUE policy over the predicate. Logging to Rekor is optional because public entries are public and capped at 100 KB.

### Measured results
None published for these specs as verdict carriers.

### Ideas worth stealing
1. **A VSA- or SVR-shaped verdict** that pins the verifier id and version, the **policy digest**, and the **digests of every input attestation**. Consumers need only the summary, not the run directory.
2. **Signing in the control plane** (SLSA "unforgeable"): the agent cannot reach the key, and every field is generated or verified by the engine.
3. **Witness-style policy**: expected steps × trusted functionaries × Rego `deny` rules × cross-step material/product chaining × an expiry date. This yields an executable definition of "a verified fix".

---

## 4. Flaky-test detection

| Tool | How it separates flaky from real failures | Rerun budget and defaults | Evidence or results |
|---|---|---|---|
| **pytest-rerunfailures** (`docs/cli.rst`, `docs/mark.rst`) | Reruns failing tests and reports them as passed if any rerun passes. Scope it with `--only-rerun REGEX` and `--rerun-except REGEX` on the error type, or `@pytest.mark.flaky(reruns=N, condition=…)`, where a callable or string condition receives the exception (e.g. `error.status in {429, 503}`). **`--fail-on-flaky` makes the run exit with code 7 if a flaky test passed on rerun**, so the flake stays visible. | Nothing by default: `--reruns N` and `--reruns-delay S` must be set, and `--force-reruns` overrides markers. | No published numbers. |
| **pytest-flakefinder** (README) | Runs every test N times in one session (works with xdist). Any test that both passes and fails is flaky. | `--flake-runs` defaults to **50**. `--flake-max-minutes` caps time; tests started after the timeout are skipped. | No numbers published; no commits since 2022-10-26. |
| **iDFlakies** ([ICST 2019](https://mir.cs.illinois.edu/winglam/publications/2019/LamETAL19iDFlakies.pdf)) | Reruns the suite in **random class and method orders**. A test that fails after passing earlier is flaky. It is then classified as **OD** (order-dependent: fails in the failing order and passes in the passing order, *confirmed by re-running both orders*) or **NOD** (non-order-dependent). Confirmation results are stored per round (`detection-results/<type>-verify/…`); NOD needs no confirmation folder because "non-order-dependent tests can be confirmed by only seeing the result change once" (`scripts/README.md`). | `dt.randomize.rounds` defaults to **20**. `original_order.all_must_pass` defaults to true: it exits if the original order is not green within 3 runs. Includes iFixFlakies, which patches OD tests. | 422 flaky tests in 111 modules, **50.5% OD and 49.5% NOD** ([NSF PAR](https://par.nsf.gov/biblio/10101224-idflakies-framework-detecting-partially-classifying-flaky-tests)). |
| **DeFlaker** ([ICSE 2018](https://dl.acm.org/doi/abs/10.1145/3180155.3180164)) | **No reruns**: it tracks coverage of the latest code change, and "marks as flaky any newly failing test that did not execute any of the changes". Implemented as a Java agent with a Surefire rerunner and a Maven extension (repo dirs `agent/`, `surefire-rerunner/`, `maven-extension/`). | Zero reruns, or reruns only for confirmation. | Over project histories, 1,874 flaky tests from 4,846 failures at a **1.5% false-alarm rate**. **95.5% recall versus 23%** for Maven's rerun. 87 previously unknown flaky tests found live in 10 of 96 projects. |
| **FlakeFlagger** ([ICSE 2021 preprint](https://www.jonbell.net/preprint/icse21-flakeflagger.pdf)) | A supervised classifier over behavioural features (execution time, coverage, **coverage of changed lines**, third-party library use; also vocabulary). It predicts which tests are likely flaky so that costly rerun detectors can be steered toward them. | Ground truth came from 24 projects × **10,000 suite reruns**, which found 811 flaky tests, about 3.6% of all tests. | **Only about 1/4 of the flaky tests found in 10,000 runs would have been found with 10 reruns, about 1/2 with 100, and about 2/3 with 1,000** (MQ1). 380 false positives versus 4,674 for the vocabulary approach, and a better F1 on 16 of 23 projects with 4 ties. |
| **Trunk analytics-cli** (open part only) | The CLI uploads JUnit, Bazel BEP and xcresult data. Quarantine (`cli/src/context_quarantine.rs`): if **every** failure is on the server's quarantine list, the exit code becomes success; otherwise the command's own exit code is kept. Flake detection itself happens on the server and is not open. **Trunk's own errors fail open**: per `error_report.rs`, "a run that fails outright exits with `ExitCode::Success`" except for auth, git and interrupt errors. | Decided on the server; not inspectable. | None published in the repo. |

**Inconclusive handling across these tools.** The safe pattern is an explicit **FLAKY** state, as in Bazel (§5) and `--fail-on-flaky`. The unsafe pattern is rerun-until-green with the evidence thrown away. FlakeFlagger's numbers show that a small rerun budget mostly *misses* flakiness, so "passed 3 reruns" is weak evidence of determinism.

### Ideas worth stealing
1. **Never let a rerun silently turn a failure into PASS.** Record a FLAKY state (or abstain) and fail on flaky in gating contexts (exit 7, as in rerunfailures).
2. **DeFlaker's change-coverage test**: a failing test that executed none of the changed lines is probably flaky or pre-existing. This gives cheap triage before any rerun.
3. **Size the rerun budget from data**: 10 reruns catch only about a quarter of real flakes. Spend reruns on tests a classifier or history flags, and run **reordering** (iDFlakies OD) for state-pollution bugs.

---

## 5. Hermetic and reproducible test execution (the third-party-reproduction angle only)

### Bazel ([test encyclopedia](https://github.com/bazelbuild/bazel/blob/master/docs/reference/test-encyclopedia.mdx), [user manual](https://github.com/bazelbuild/bazel/blob/master/docs/docs/user-manual.mdx), [hermeticity](https://github.com/bazelbuild/bazel/blob/master/docs/basics/hermeticity.mdx), [remote cache debugging](https://github.com/bazelbuild/bazel/blob/master/docs/remote/cache-remote.mdx))
- Normative rule: a test outcome "must depend only on" declared source files, declared build products, and "resources whose behavior is guaranteed by the test runner to remain constant". Non-hermetic tests "do not give historically reproducible results".
- **The test result is cached by its action inputs.** With `--cache_test_results=auto` (the default), a test re-runs only if its inputs changed, it is tagged `external`, `--runs_per_test` is set, or it failed. **`--check_tests_up_to_date` reports "NO STATUS" and a non-zero exit when a cached result is stale for the current inputs.** A verdict is only valid for the input digest it was computed on.
- **An explicit FLAKY status**: `flaky = True` targets get 3 attempts, and `--flaky_test_attempts` allows up to **10** "to prevent abuse". A pass after a failure is reported as `FLAKY`, though it counts as passed for the exit code. `--runs_per_test=N` with `--runs_per_test_detects_flakes` marks mixed results as flaky. `TEST_RANDOM_SEED` is set to the run number.
- **Separate infrastructure and premature-exit channels**: `TEST_INFRASTRUCTURE_FAILURE_FILE` lets the runner declare an infrastructure fault ("not … a general mechanism for reporting flaky failures"), and `TEST_PREMATURE_EXIT_FILE` catches `exit()` calls. `--test_verbose_timeout_warnings` flags timeouts so generous they could hide problems.
- **Non-determinism debugging**: write `--execution_log_compact_file` (or the binary or JSON form) on two runs or machines and diff the action keys to find leaked environment.

### Nix ([diff-hook / determinism doc](https://github.com/NixOS/nix/blob/master/doc/manual/source/advanced-topics/diff-hook.md), settings in `src/libstore/include/nix/store/{local-settings,globals}.hh`)
- **`sandbox = true`**: builds see only declared store inputs and run in private PID, mount, **network**, IPC and UTS namespaces. Fixed-output derivations, which are content-hash pinned, are the network exception.
- **`nix-build … --check`** rebuilds an existing output and fails with "may not be deterministic: output … differs". `--keep-failed` keeps the `.check` copy, and `diff-hook` runs only when the outputs differ.
- **`require-sigs`** (default true) and **`trusted-public-keys`**: substituted store paths must be signed by a trusted key. A third party can either rebuild the derivation and compare, or accept a signed cached result.

### What this gives "the same verdict must be reproducible by a third party"
Three properties are needed: a content-addressed definition of the test action (inputs, environment and tools by digest), network isolation, and a cache or attestation keyed by that digest. The verdict is then a function of the digest, and anyone can re-run it and diff the result. SWE-bench (§1) falls short on exactly this: `:latest` images and unpinned `apt`.

### Ideas worth stealing
1. **Key every verdict to an input digest** covering tree, test files, image digest and tool versions. Treat a verdict whose digest no longer matches as **NO STATUS**, not PASS (`--check_tests_up_to_date`).
2. **A `--check` mode**: re-run the verifier on the same digest, ideally on an independent node, and fail on divergence. This is the agent-run analogue of `SLSA_BUILD_REPRODUCED`.
3. **Give the test runner a channel to declare infrastructure failure** (`TEST_INFRASTRUCTURE_FAILURE_FILE`), so a faulty instrument cannot pose as a test result.

---

## 6. LLM-judge reliability tooling

### Haize Labs `verdict` ([repo](https://github.com/haizelabs/verdict), [arXiv 2502.18018](https://arxiv.org/abs/2502.18018), Kalra and Tang, v2 2025-11-05)
- A declarative pipeline built from `Unit`, `Layer` and `Pipeline` (`verdict/core/`). Built-ins include `JudgeUnit`, `CategoricalJudgeUnit`, `PairwiseJudgeUnit`, `BestOfKJudgeUnit`, `RankerUnit`, `CoTUnit`, a conversational debate unit, `ModelEnsembleJudge`, `EnsembleVerifyJudge` and `GEvalJudge` (`verdict/common/`).
- **Judge-time compute scaling**, from the README example:
  1. A judge with an explanation (temperature 0.7) is followed by a **verifier judge** that checks the explanation and decision against the source (temperature 0).
  2. The pair is wrapped in `Layer(..., repeat=3)`.
  3. `MaxPoolUnit()` takes the vote.
  Also supported: debate followed by aggregation, and hierarchical verification.
- **Score extraction** (`verdict/extractor.py`): structured output, regex, a post-hoc LLM extractor, and **logprob-based** `ArgmaxScoreExtractor`, `SampleScoreExtractor` and `WeightedSummedScoreExtractor`. The weighted extractor gives an expected score over token probabilities, a calibration-friendly continuous signal. It raises `ConfigurationError` if the provider returns no logprobs.
- **Agreement measurement** (`verdict/util/experiment.py`, "Rater agreement metrics"): accuracy, **Cohen's κ**, **Kendall τ**, **Spearman ρ**, and **Krippendorff's α** between ground-truth and prediction columns, **pivoted by slice** (`ExperimentConfig.pivot_cols`). A metric that errors returns a NaN sentinel shown as "—", not 0. Client-side rate limiting keeps a run from dying halfway.
- Measured: per the abstract, judges are "competitive with orders-of-magnitude larger fine-tuned judges" on content moderation, fact-checking and hallucination detection. The README claims they beat o1 and o3-mini on cost and latency, but specific numbers were not on the abstract page **[unconfirmed]**.

### `judgy` ([repo](https://github.com/ai-evals-course/judgy))
- `estimate_success_rate(test_labels, test_preds, unlabeled_preds, bootstrap_iterations=20000, confidence_level)` (`src/judgy/core.py`):
  1. Compute the judge's TPR and TNR on a labelled set.
  2. Apply the **Rogan–Gladen** correction to the observed pass rate: θ = (p_obs + TNR − 1)/(TPR + TNR − 1), clipped to [0, 1].
  3. **Bootstrap** the labelled set to produce a CI.
- **It refuses to correct when TPR + TNR ≤ 1** ("Judge accuracy too low for correction") and requires both classes in the labels.
- Caveat from [arXiv 2606.10315](https://arxiv.org/pdf/2606.10315), cited in search results and not read in full **[unconfirmed]**: a judge that never flags anything leaves the true rate unbounded without independent labels.

### Ideas worth stealing
1. **Correct aggregate pass rates for judge error** (Rogan–Gladen with a bootstrap CI) instead of only gating the judge. Refuse to report when TPR + TNR ≤ 1.
2. **Report agreement as κ or α per slice** (recipe, language, repo), not just one global rate, so a lane good on average but bad on a slice is visible.
3. **Spend judge compute on structure**: a judge plus an independent verifier of its explanation, repeated N times and max-pooled, with logprob-weighted scores. Run it only where cheap checks did not settle the case (Inspect's `cascade`).

---

## Ideas mini-ork may lack

Coverage is judged **only** from the mini-ork verification summary in the brief, not from mini-ork's code.

| # | Idea (source) | Covered by mini-ork? | Note (from the summary only) |
|---|---|---|---|
| 1 | "Suite actually ran" evidence: an empty or zero-count result is invalid, not a pass (SWE-bench `SUITE_RAN`) | partly | "toolchain failures abstain" covers crashes; zero-count or never-ran detection is not mentioned |
| 2 | Cross-check parsed PASS lines against the runner's exit code to catch forged output (SWE-bench `TEST_EXIT_CODE`) | unclear | not mentioned |
| 3 | Reset oracle test files to the base commit inside the eval script so the agent cannot edit its judge (SWE-bench `eval.sh`) | partly | the seal covers *some* kickoff-authored checks; resetting the repo's own tests is not mentioned |
| 4 | Run the full developer suite, not only the touched tests (PatchDiff: 7.8% pass F2P/P2P but fail the full suite) | unclear | not mentioned |
| 5 | Differential testing of the candidate against a reference or alternative patch, with adjudication of divergences (PatchDiff, UTBoost) | partly | differential checks with per-side re-runs exist; generating distinguishing tests is not mentioned |
| 6 | LLM test augmentation to strengthen weak F2P oracles (UTBoost) | no | — |
| 7 | Gold-patch and no-patch validation of each task's oracle (SWE-bench `--gold`, `skip_patch`) | partly | oracle integrity injects defects and known-good controls, but for the *judge*; test-oracle validation is not mentioned |
| 8 | Audit tasks the agent consistently fails for tests that reject correct fixes (false REFUTED); OpenAI found 59.4% flawed | no | the judge audit targets false approvals, not tests that reject valid fixes |
| 9 | Tiered, advisory infrastructure-failure classifier (environment vs ambiguous) that leaves the denominator unchanged (SWE-bench #586) | partly | toolchain failures abstain; no tiered classifier is mentioned |
| 10 | Actor-attributed abstention reasons (model under test / grader / scorer / operator) and coverage counts next to every metric (Inspect) | partly | three-valued verdicts exist; actor attribution and coverage reporting are not mentioned |
| 11 | Grader panel with strict majority where an unparseable grade withholds its vote (Inspect) | no | only per-lane agreement and quarantine are mentioned |
| 12 | Provenance-stamped edit history for operator overrides (Inspect `ScoreEdit`/`ProvenanceData`) | unclear | not mentioned |
| 13 | Retry distribution-shift audit: record `error_retries` and compare retried with non-retried outcomes (Inspect) | no | not mentioned |
| 14 | Verdict bound to input digests (tree plus image, tool versions and test files); a stale digest means NO STATUS (Bazel) | partly | the ledger binds verdicts to a git tree hash; environment digests are not mentioned |
| 15 | Digest-pinned, network-isolated verifier environment (Nix sandbox, Bazel hermeticity) | no | the summary says sandboxes exist but claims no hermetic verdicts |
| 16 | `--check` mode: re-run on the same digest and fail on divergence (Nix `--check`, Bazel execution-log diff) | partly | differential checks re-run each side; a general re-run-and-compare of verdicts is not mentioned |
| 17 | Independent reproduction as a verified property: two independent nodes, identical result (SLSA `SLSA_BUILD_REPRODUCED`) | no | — |
| 18 | Explicit FLAKY state; a rerun never silently turns a failure into PASS; fail on flaky in gates (Bazel, `--fail-on-flaky`) | no | "no flaky-test detection that I know of" |
| 19 | Data-driven rerun budget (10 reruns find only about 1/4 of flakes) and reorder runs for order-dependent failures (FlakeFlagger, iDFlakies) | no | — |
| 20 | Change-coverage flake triage: a failing test that touched no changed line is probably flaky or pre-existing (DeFlaker) | no | — |
| 21 | Test runner's channel to declare infrastructure failure (Bazel `TEST_INFRASTRUCTURE_FAILURE_FILE`) | partly | toolchain failures abstain; a dedicated declaration channel is not mentioned |
| 22 | Signed in-toto Statement in a DSSE envelope with a git-tree subject (in-toto, cosign, sigstore-python API) | no | the summary says there are no signed attestations |
| 23 | VSA/SVR-shaped verdict: verifier id and version, policy digest, input attestation digests, result, levels (SLSA VSA, in-toto SVR) | partly | verdict.json and the level vector hold similar content, but unsigned and not in a standard schema |
| 24 | Signing key held by the control plane and never reachable from the agent's sandbox (SLSA L3 "unforgeable") | partly | the seal uses an engine-side key for some checks; verdict signing is not mentioned |
| 25 | Transparency-log inclusion (Rekor), public or private | no | — |
| 26 | Signed, expiring policy over attestations: steps × functionaries × Rego deny × material/product chaining (Witness) | no | `certify` produces a certificate; no policy engine over attestations is mentioned |
| 27 | Command-run attestation capturing material hashes before and product hashes after the verifier command (Witness) | partly | the ledger binds to the tree hash; before and after file digests of the verifier step are not mentioned |
| 28 | Correct the aggregate pass rate for judge TPR/TNR with a bootstrap CI; refuse when TPR + TNR ≤ 1 (judgy) | partly | the Wilson lower bound on agreement gates lanes; no correction of aggregate rates is mentioned |
| 29 | Per-slice κ, α, τ and ρ agreement tables (verdict) | partly | per-lane agreement exists; per-slice breakdown and chance-corrected statistics are not mentioned |
| 30 | Structured judge-time compute: judge, then verifier-of-explanation, repeated and max-pooled, with logprob-weighted scores (verdict) | unclear | not mentioned |
| 31 | Cheap-first scorer cascade recording `decided_by` (Inspect `cascade`) | unclear | not mentioned |
| 32 | Result cache keyed by patch content, not run id (SWE-bench's run_id cache is the anti-pattern) | unclear | not mentioned |
