# What 305 papers from 2026 say mini-ork should change

2026-12-22. Covers coding agents, autonomous agents and verification.

**Short version:** mini-ork does not need more verification instruments. Its verifier rejects too much correct work, some
of its generated tests are broken, and its lesson experiment cannot give an answer. Fix those three first. The papers
support all three, and mini-ork's own data shows them.

## How this was done

- Searched the 252,519-paper arXiv corpus with 142 queries: 2,315 unique 2026 papers. Dropped those already in
  mini-ork's earlier reviews or cited in the repo, then picked 307 by title.
- Downloaded all 307 in full. Two were off topic (selection mistakes), leaving **305**.
- Ten model readers read a trimmed version of each paper (abstract, method, results, limitations) and searched the full
  text where needed. **They did not read every paper end to end.**
- A script matched the readers' quotes to the papers. 17 of 219 did not match; those spot-checked differed in maths
  formatting or wording. The headline numbers below were re-checked in the full text, except where marked "reader notes".
- The local numbers come from the live `state.db` and run folders on the same day.

Per-paper notes are in [`lit-2026-12/`](lit-2026-12/).

## What was built (2026-12-23)

"Unmeasured" means that nobody has shown yet that the change helps in mini-ork.

| # | On `main` | Default | What is known so far |
|---|---|---|---|
| 1 | Spec-test check before the implementer (`6662fae6`), two judges `MO_SPEC_JUDGES` (`586e3fe5`) | check on, judges off | Numbers under item 1 |
| 2 | The prompts ask for the regression test the verifier demands, and the mutant audit stops early (`83527fef`) | on | Old and new verifier gave the same verdicts on 6 patches with a one-hour limit: 4 of 5 correct ones accepted, the wrong one refused. The new one took 22 minutes instead of 37. The prompt change is unmeasured |
| 2 | Scoring the shadow checks and a larger patch set (steps 3 and 4) | not built | Needs hours on an idle machine |
| 3 | Holdout drawn per run and lesson, 5% of runs without lessons, results saved by every reflect pass (`3a6a1ab9`) | on | No effect to report yet: a comparison needs 30 runs on each side. Step 3 mostly existed; the 18 directives of step 4 were already gone |
| 4 | The implementer can stop with a reason and evidence (`7b7236e0`, `4acfc36b`) | on | Unmeasured |
| 5, 8 | Three rules in the `code-fix` and `framework-edit` implementer prompts (`7b7236e0`) | on | Unmeasured |
| 6 | `make worktree-conflicts` (`fffba2db`) | run by hand; a landing also warns | The first run found 17 of 22 live branches in conflict with `main` |
| 7 | Second scoring before a promotion, `MO_APPLY_CONFIRM` (`8db45734`) | off | Unmeasured; can double the cost of a promotion |
| 9 | Retry from a clean tree, `MO_REVISE_FRESH_TREE` (`272a1ef5`) | off | Unmeasured; `mini-ork metrics revise` compares the two sides |

## Do first

### 1. Test the spec tests before the implementer starts

**Problem here.** Spec tests failed 41 of 220 checks in 30 days, more than any other verifier. All 11 runs whose final
spec-test result was a failure had a defect report filed against the test, and so had one whose check gave no verdict. Since October, 25 runs have such a report:
1 was published, 13 failed, and together they cost $48. In the reports read, helpers were called with missing arguments,
folders were never created, or the assertion could not be satisfied.

**What papers found.**
- When a model-written test fails, the failure is reliable only 12.6-31.5% of the time ([2612.33596](https://arxiv.org/abs/2612.33596)).
- Verifiers that reject everything cause 87.9-96.0% of false rejections ([2610.28679](https://arxiv.org/abs/2610.28679)).
- Two model judges, both required to agree, flagged 89% of known overspecified tests and 4% of good ones ([2611.31839](https://arxiv.org/abs/2611.31839)).

**What exists.** Since `e5e0a367` (Dec 5), a suite whose failures all come from its own code abstains. That happens
after the implementer has been paid for.

**Change.** Add a check between `spec_test_author` and `implementer`:
1. Run the tests on the untouched tree. Expected: they fail because the feature is missing.
2. If a failure starts inside the test's own code, send it back to the author once, with the traceback.
3. For what execution cannot catch, two judges from different model families may mark a test overspecified. That only
   turns a rejection into UNVERIFIED, never into a pass.

**Limit.** If the new module does not exist yet, the import fails first and hides later mistakes, so the check needs a stub module.

**Done when** broken-test reports filed after implementation fall well below the current rate, with no rise in false accepts.

**Built and measured (2026-12-22).** Steps 1 and 2 run by default (`spec-tests-preflight.py`). Step 3 is opt-in,
`MO_SPEC_JUDGES="lane_a,lane_b"`, and is weaker than proposed: a test that both judges name goes back to its author
once, and the judges never touch a verdict. It was tried on 50 past suites with `deepseek_flash` and `glm`; both gave
a usable answer on 43.

| | 22 suites with a defect report | 21 suites whose run passed |
|---|---:|---:|
| named by `deepseek_flash` alone | 19 | 12 |
| named by `glm` alone | 10 | 6 |
| both name the same test | 9 | 4 |
| caught by steps 1 and 2 | 4 | 0 |
| caught by steps 1 and 2 or by both judges | 11 | 4 |

- In 6 of the 9, the test is one the defect report names. The other 3 name a different test, which nobody has checked.
- Of the 4 in runs that passed, 2 were real. In `eco6-k10-otel-export-live` the product code patched pytest until an
  impossible assertion passed; in `rsi-gap-routemoa` it paired lane statistics with unrelated lanes. A person removed
  both before merging. The other 2 look like false alarms.
- One judge alone is not usable: it names a test in up to 12 of 21 suites that passed.
- Cost: about $0.18 per suite for both calls; the slower judge took 4 minutes at the median and 15 at most, and the
  check stops waiting after 10.
- The prompt was first tried on a few of these suites, and all come from one repository. Turn it on for a while and read the
  `judges` field of `verifier_spec-tests-preflight.json` before making it a default.

### 2. Reduce false rejections, and use that benchmark to decide what to enforce

**Problem here.** The `verifier-replay` benchmark (2026-10-29, 36 scored patches):

| | Accepted | Not accepted |
|---|---:|---:|
| 22 correct patches | 3 | 19 (15 rejected, 4 no verdict) |
| 14 wrong patches | 0 | 14 |

Nine of the correct patches were turned down because no existing test exercised the change. This result is eight weeks
old. It was not rerun today because the machine was already overloaded, which would have caused false timeouts.

**What papers found.**
- Verifiers with nearly the same accuracy (82.7-84.4%) ranged from 0.20 to 0.45 in sensitivity, so accuracy alone is
  not enough to choose by ([2612.28564](https://arxiv.org/abs/2612.28564); medical images, not code).
- Checks that only prove code runs accepted 72% of wrong attempts ([2612.10099](https://arxiv.org/abs/2612.10099)). Loosening the gate is not the answer.

**Change.**
1. Rerun the benchmark on current `main` (about 13 minutes on an idle machine).
2. When no test exercises the change, generate one that fails on the old code, using the preflight from item 1.
3. Score each shadow instrument on the same patches. Enforce it only if it catches bad patches the others miss and its
   false rejections stay under a limit set in advance.
4. Grow the set. Zero mistakes on 14 wrong patches still allows a true false-accept rate of up to about 19% (95% bound).
   The mined corpus has 92 fixes.

**Done when** clearly more than 3 of 22 correct patches are accepted, still with no false accepts.

### 3. Make the lesson experiment able to answer

**Problem here.** `lesson_held_out` (`mini_ork/context_assembler.py`) picks the holdout from the lesson ID alone. A lesson
is always shown or always hidden, so its own effect can never be measured. Results are also saved only when someone runs
`mini-ork metrics lessons`. Matched by date, shown minus hidden was -0.001 (95% range -0.026 to +0.026) in clean runs. That
does **not** show lessons are useless, because most of those nodes received other lessons too.

**What papers found.**
- Always showing a fixed playbook lowered reward from 0.364 to 0.296; showing it only on a matching failure helped ([2610.02994](https://arxiv.org/abs/2610.02994)).
- A rule fixed its own incident (6 of 6 violations to 0 of 6) and did nothing on a different one ([2612.27948](https://arxiv.org/abs/2612.27948); one rule, 6 runs per cell).
- Without its "applies when" condition, a lesson misfired on 23 of 30 near-miss tasks instead of 6 ([2612.07455](https://arxiv.org/abs/2612.07455)).
- Linking lessons to their source run beat the same lessons alone by 3.2 points ([2611.14320](https://arxiv.org/abs/2611.14320)).

**Change.**
1. Choose the holdout from run + node + lesson, and add a small group of nodes that get no lessons at all.
2. Save outcomes when a run finishes.
3. Require each lesson to carry a trigger, an "applies when" line and its source run. Show it only when the trigger matches.
4. Retire lessons that never fire or show no benefit. Start with the 18 unvetted prompt directives.

## Do next

| # | Change | Evidence | Already in mini-ork |
|---|---|---|---|
| 4 | **Let a node stop as BLOCKED**, with the reason and evidence | An escalation tool cut budget exhaustion from 34.0% to 6.7% ([2610.31895](https://arxiv.org/abs/2610.31895)). Keep-going harnesses raised rule-breaking from 38.9% to 68.8% on impossible tasks ([2611.19911](https://arxiv.org/abs/2611.19911)) | Only for spec-test defects and questions |
| 5 | **Two prompt sentences**: check the kickoff's or reviewer's claim against the code first; when docs and code disagree, follow the code | Checking raised correct handling of false claims to 96-100%, from 46% (Sonnet) and 86% (Opus) ([2612.01056](https://arxiv.org/abs/2612.01056)). Following the code rose from 4.2% to 91.4% ([2610.30571](https://arxiv.org/abs/2610.30571)) | Not confirmed; check the prompts first |
| 6 | **Trial-merge every live worktree** against `main` and each other, then run the joint tests for close pairs | 47.3% of text conflicts came from changes with no shared files ([2610.04779](https://arxiv.org/abs/2610.04779)), so path claims miss them | `scope_overlap.py` exists but the scheduler never calls it |
| 7 | **Confirm harness edits with a fresh second run**, and measure run-to-run noise first | A +4.86 point gain shrank to +0.69 on confirmation ([2612.06134](https://arxiv.org/abs/2612.06134)). Paired testing found 27 of 31 real gains against 12 for before/after, but also passed 6 of 11 useless edits ([2612.17171](https://arxiv.org/abs/2612.17171)) | Zero-regression gate, no confirmation run |
| 8 | **After editing, ask which dependent code or assumptions changed** | Missed follow-up edits fell from 10.1% to 2.4%; a general "check your work" gave 9.6% ([2611.29242](https://arxiv.org/abs/2611.29242)) | Not checked |
| 9 | **Test retrying from a clean tree** against continuing failed work | Starting from failed work cost 20.6-53.5 points ([2610.25899](https://arxiv.org/abs/2610.25899)). But for runs still in progress, continuing beat restarting in 216 of 224 setups ([2610.35971](https://arxiv.org/abs/2610.35971)) | Not checked in code; needs an A/B test, not a switch |

Item 5 is the cheapest. Items 5 and 8 should go through item 7's test, because prompt changes often look better by chance.

## Do not build

- **More agents for quality.** At equal cost, planner + executor + critic added 1.5 points, not significant (reader notes,
  [2609.04217](https://arxiv.org/abs/2609.04217)). An audit of nine studies found multi-agent not ahead in 74% of contrasts ([2611.17610](https://arxiv.org/abs/2611.17610)).
- **Bigger review panels.** Panel disagreement added nothing to failure detection, while one strong judge did
  ([2612.22849](https://arxiv.org/abs/2612.22849)). Those panels were weaker than ours, so test one strong reviewer against the panel at equal cost before removing anything.
- **A larger skill library.** Pass rate fell by up to 21% with 202 skills, mostly from choosing the wrong one ([2605.24050](https://arxiv.org/abs/2605.24050)).
- **Telling agents their budget.** It did not help beyond a placebo sentence ([2611.21614](https://arxiv.org/abs/2611.21614)).
- **Predicting failure early to restart.** Early signals were about as good as a coin flip ([2610.35971](https://arxiv.org/abs/2610.35971)).

## Limits

- Most effects were measured on public benchmarks with other harnesses. Treat the sizes as reasons to test, not forecasts.
- Many papers are weeks-old preprints; several effects rest on one model or a few runs.
- Papers were chosen by title from search results, so relevant ones may be missing.
- The items are written as they were proposed on 2026-12-22. "What was built" says what exists now.
