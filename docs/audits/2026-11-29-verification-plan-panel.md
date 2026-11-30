# Verification plan audit — is every planned technique applied and working? (2026-11-29)

**Run:** `verif-plan-audit-20261129` (`audit-judge-panel-4l`) · **Code audited at:** `origin/main` `d507ea7c` ·
**Supersedes:** [`2026-11-11-verification-techniques-implementation.md`](2026-11-11-verification-techniques-implementation.md)

**Question.** Mini-ork's literature reviews marked techniques `implement-now`, which made them the plan:
`verify-review-20261005-122958` (125 techniques, 6 implement-now), `verify-agentic-20261018-215339`
(130, 8 implement-now), plus the verification groups of `sec-review-20261113-1` (G06/G07),
`coverage-research-20261028-211414` (G09) and `coord-review-20261002-142117` (G08). For each
planned item: is it applied on a live path, does it work, has it fired in a real run? And which
`next`-tier items (146, including the disagreement-flagged ones) are missing?

## How to read this record

- **Panel validity.** Four judges were planned on four families. The minimax lane hit a
  `429 Token Plan usage limit` after 280 turns; its retry was served by glm. So the panel is three
  families (anthropic, zai ×2, deepseek), and `panel-completeness.py` correctly failed the run on
  `served_models`. Three sidecars also drifted from the shared schema. The synthesizer counted glm
  and the glm-served minimax slot as one vote on every split, and settled each contested verdict on
  a receipt it re-ran (`git grep`, line reads, `sqlite3 -readonly`). A four-family re-run of the
  minimax slot is decision Q1 below.
- **Recovered text.** The recipe's rollback (`keep_judge_reports_discard_synthesis`) deleted
  `synthesis.md` when the gate failed. The text below was rebuilt by replaying the synthesizer's own
  logged writes from `agent-synthesizer.live.jsonl`; it is the synthesizer's output, not an edit.
- **Paths.** `$WT` is the audited worktree at `d507ea7c`.

## Headline

`promotion_evaluate` (`mini_ork/gates/promotion_gate.py`) has had **no production caller since
`222219e0` (2026-10-25)**, which deleted `mini_ork/cli/promote.py`. ⑤ gate hackability, ⑦ oracle
integrity and ⑧ judge validity — and the producer commits `693dc18c`, `e9d14399`, `748fe2cf` — live
inside it, and their tests pass because they call it directly. Accepted states for F1–F24: working
④ ⑨ ③(Python only) ⑫(certify) ⑭ F15 sec:G06-T05; shadow ① ②; dormant ⑤ ⑥ ⑦ ⑧ ⑩ ⑬, probe validity,
sec:G07-T01/T02/T03, sec:G05-T02; absent ⑪, cov:G09-T05; broken: the stack doc and the review
state snapshot. 126 of 146 `next`-tier items are missing or partial.

## Decisions (2026-11-30)

The synthesis left eight questions for a human (§7). The operator delegated them ("do based on
your recommendations"); these are the answers the remediation follows.

| Q | Decision | Reason |
|---|---|---|
| Q1 three families | Re-run the minimax slot through `mini-ork recover` after wave 1, reusing the opus checkpoint; regenerate the glm/deepseek sidecars in the same pass | Wave 1's implementers share the minimax quota |
| Q2 promotion path | Ship R7 as written: guards called from `mini_ork/cli/apply.py` and the RSI G12 decision, `MO_PROMOTION_GUARDS=shadow` by default | Harmless while apply is default-off; protective the day it is enabled |
| Q3 S2 | Option (a): `EXPECTED["apply_fail_masked_as_pass"] = UNVERIFIED` | Keeps the `c259100a` doctrine — an incoherent pass is a harness fact, abstain, never blame the patch; (b) can roll back a correct patch on a harness bug |
| Q4 ⑧ floor | Stay in `shadow`; re-measure after R3 + R5 | S6 refuted 3–1; the window is unsound until R5 |
| Q5 ⑭ without a secret | Fail closed (`unconfigured`, UNVERIFIED); explicit `MO_HIDDEN_ALLOW_UNSECRETED=1` opt-in for the simple tier | CLAUDE.md two-tier rule: a missing value is a clear error |
| Q6 reward scope | Only gating success verifiers back a positive reward; never `vacuous` | Only verified evidence may train the policy |
| Q7 ③ NOT_APPLICABLE | Withholds the `preserve` level instead of keeping the pass | Unmeasurable is not fixed |
| Q8 next-tier bar | Adopt the strict bar: default-off, shadow, certify-only and manual-CLI modules count as `partial` | Dormant code is not shipped — the finding this audit exists for |

## Remediation waves

One `framework-edit` run per R item, each in its own worktree, reviewed and smoke-tested before
merge. Waves follow §6's dependencies.

| Wave | Items | Gate to start |
|---|---|---|
| 1 | R1 wiring registry + docs · R3 vacuous ≠ pass · R4 security self-waiver · R5 judge-validity window · R6 hackability scoring · R12(a) apply-fail kind | none |
| 2 | R2 firing telemetry · R7 guards on the live promotion path · R9 calibration labels · R10 hidden checks fail closed · R11 verifier-mutation sidecar · R14 per-recipe levels · Q1 panel recover | R1 for R2; R1+R5+R6 for R7; R3 for R9/R14 |
| 3 | R13 SEC-node producers · R15 independent check author · R16 next tier, one item per kickoff | R3 for R13; R10 for R15; R1+R2 for R16 |
| — | R8 probe-validity A/B | procedure: `MO_PROBE_VALIDITY=shadow` on this program's runs, decided at n ≥ 30 per arm |

Status as of 2026-11-30. Every run below was a `framework-edit` run under `.mini-ork/runs/`.
"Salvaged" means the run's own gate failed on a kickoff scope miss or a defective spec test, and
the reviewed diff was merged from its worktree after the missing file was added and the targeted
tests passed.

| R | Run | Commit | State |
|---|---|---|---|
| R1 | `vr-r1-instrument-registry-20261130` | `b54e8b32` | merged |
| R2 | `vr-r2-firing-telemetry-20261130` | `2fe75c17`, `5fe06e30` | merged; the follow-up commit explains host-uncalled rows |
| R3 | `vr-r3-vacuous-not-pass-20261130` | `8ec15d6f` | merged (salvaged: scope miss) |
| R4 | `vr-r4-sec-self-waiver-20261130` | `98345562` | merged (salvaged: scope miss) |
| R5 | `vr-r5-judge-validity-window-20261130` | `fd876889` | merged |
| R6 | `vr-r6-hackability-decidable-20261130` | `b0ef4f84` | merged |
| R7 | `vr-r7-guards-on-apply-20261130` | `ed3f3b3d` | merged (salvaged: scope miss); shadow at `mini-ork apply` |
| R8 | — | — | procedure: this program's runs set `MO_PROBE_VALIDITY=shadow`; decision waits for n ≥ 30 per arm |
| R9 | `vr-r9-calibration-labels-20261130` | `d13cf70a` | merged (salvaged: defective spec test) |
| R10 | `vr-r10-hidden-fail-closed-20261130` | `c953b61f` | merged |
| R11 | `vr-r11-mutation-sidecar-20261130` | `4dc835cd` | merged |
| R12 | `vr-r12-apply-fail-kind-20261130` | `899f5a17` | merged |
| R13 | `vr-r13-security-producers-20261130` | `fcb49b8b` | merged |
| R14 | — | — | not started; narrowed by the re-audit |
| R15 | `vr-r15-independent-check-20261130` | `432367ef` | merged |
| R16 | — | — | not started |
| FU1 | `vr-fu1-jv-execution-side-20261130` | `74e891bd` | merged (judge-validity execution side) |
| FU2 | `vr-fu2-deception-marker-provenance-20261130` | `32b084c8` | merged (deception marker provenance) |
| docs | — | `5863ebab` | merged (env-vars and feature-flags pass) |

The re-audit of this program is
[`2026-11-30-verification-plan-reaudit.md`](2026-11-30-verification-plan-reaudit.md).

---

## Panel synthesis — verification-plan audit panel (`verif-plan-audit-20261129`)

Synthesizer lane: `opus55` (claude-opus-5-5). Inputs: the four judge reports
(`judge-{opus,glm,deepseek,minimax}-audit.md`) and the four sidecars
(`context-{opus,glm,deepseek,minimax}_judge.json`), read in full. Every split
below was adjudicated against primary evidence: `git grep`/`git show` in `$WT`
at `d507ea7c`, line reads, and `sqlite3 -readonly` on the live `state.db`. Nothing
in the repo was edited, and `git -C $WT status --porcelain` stayed empty. My scratch scripts live in
`/tmp/synth-verif/`, outside the repo.

**Two facts change how to read this panel, so they come first.**

1. **The panel has three model families, not four.** The `minimax` lane fell back:
   `.lane-minimax_judge.json` says `{"requested": "minimax", "served": "glm", "fallback": true}`,
   `llm_calls` for this run shows `minimax_lens|minimax|1` (the failed call: "claude.ai
   connectors are disabled…") and `minimax_lens|glm|1`, and the minimax sidecar itself
   records `model: GLM-5.3`, `served_family: zai`, the same family as the glm lane. A
   glm+minimax agreement is one family agreeing with itself twice. Below, an
   agreement flag marked `†` has glm and minimax on the same side, and
   I count those two as one vote when I adjudicate. `verifiers/panel-completeness.py`'s
   served-model check (`check_served_models`) should fail this run on that fallback, and that is
   correct. Done-When #6 ("four distinct families") is **not met**. See Q1.
2. **My accepted verdicts match the opus lane on all 25 findings**, and I am the same
   family as that lane. For that reason I did not take any contested opus verdict on reasoning
   alone. Each one below rests on a receipt I re-ran myself. The decisive one is that
   `promotion_evaluate` has no production caller: `git grep -n promotion_evaluate -- 'mini_ork/*.py'
   'bin/*' 'scripts/*' 'recipes/*.py'` hits only `promotion_gate.py` itself and a docstring.
   Commit `222219e0` (2026-10-25) deleted `mini_ork/cli/promote.py`, whose line 138
   (`decision_json = promotion_gate.promotion_evaluate(db, candidate_id)`) was the last caller.
   Where I differ from opus, I say so.

Legend: C = confirmed, P = partially_confirmed, R = refuted, U = unverifiable.
Severities are given as crit / high / med / low.

## 1. Panel Verdict Matrix

### Findings

| id | opus | glm | deepseek | minimax | severities (o / g / d / m) | agreement | accepted verdict | accepted severity |
|---|---|---|---|---|---|---|---|---|
| F1 | P | P | P | P | med / med / med / med | 4/4 | partially_confirmed | medium |
| F2 | P | P | P | P | med / med / med / med | 4/4 | partially_confirmed | medium |
| F3 | P | C | R | C | high / high / high / high | 2/1/1 † | partially_confirmed | high |
| F4 | P | P | P | P | med / med / med / med | 4/4 | partially_confirmed | medium |
| F5 | R | P | C | P | high / high / high / high | 2/1/1 † | refuted | high |
| F6 | C | C | P | P | low / low / low / low | 2/2 | confirmed | low |
| F7 | R | P | C | P | crit / crit / crit / crit | 2/1/1 † | refuted | critical |
| F8 | R | P | P | P | med / med / med / med | 3/1 † | refuted | medium |
| F9 | P | C | P | C | high / high / high / high | 2/2 † | partially_confirmed | high |
| F10 | P | P | P | P | high / high / high / high | 4/4 | partially_confirmed | high |
| F11 | P | P | R | P | med / med / low / med | 3/1 | partially_confirmed | medium |
| F12 | C | C | C | C | med / med / med / med | 4/4 | confirmed | medium |
| F13 | C | C | P | P | low / low / low / low | 2/2 | confirmed | low |
| F14 | P | P | P | P | med / med / med / med | 4/4 | partially_confirmed | medium |
| F15 | C | C | C | C | low / med / med / med | 4/4 | confirmed | medium |
| F16 | C | C | C | C | high / high / high / high | 4/4 | confirmed | high |
| F17 | R | P | R | P | med / med / low / med | 2/2 † | refuted | medium |
| F18 | C | C | C | C | high / high / high / high | 4/4 | confirmed | high |
| F19 | P | P | P | C | high / high / high / high | 3/1 | partially_confirmed | high |
| F20 | R | P | R | P | med / med / med / med | 2/2 † | refuted | medium |
| F21 | P | P | P | C | high / high / high / high | 3/1 | partially_confirmed | high |
| F22 | P | P | P | C | med / med / med / med | 3/1 | partially_confirmed | medium |
| F23 | C | P | C | C | med / med / med / med | 3/1 | confirmed | medium |
| F24 | R | P | R | P | high / high / high / high | 2/2 † | refuted | high |
| F25 | R | R | R | R | med / med / med / med | 4/4 | refuted | medium |

Accepted totals: 7 confirmed (F6 F12 F13 F15 F16 F18 F23), 11 partially_confirmed, 7 refuted
(F5 F7 F8 F17 F20 F24 F25), 0 unverifiable. Accepted severity histogram: critical 1, high 9,
medium 13, low 2, which sums to 25. The lanes' own histograms were opus 1/9/12/3, glm 1/9/13/2,
deepseek 1/9/11/4 and minimax 1/9/13/2.

### Fixes

| id | finding | opus | glm | deepseek | minimax | severities (o / g / d / m) | agreement | accepted verdict | accepted severity |
|---|---|---|---|---|---|---|---|---|---|
| S1 | F5 | P | P | P | P | high / low / high / low | 4/4 (severity 2/2 †) | partially_confirmed | high |
| S2 | F15 | P | C | R | C | med / low / med / low | 2/1/1 † | partially_confirmed | medium |
| S3 | F12 | P | P | C | P | low / med / med / med | 3/1 | partially_confirmed | medium |
| S4 | F11 | P | P | R | P | med / low / low / low | 3/1 | partially_confirmed | low |
| S5 | F16 | C | C | C | C | low / low / high / low | 4/4 | confirmed | low |
| S6 | F8 | R | P | R | R | high / med / high / high | 3/1 | refuted | high |
| S7 | F25 | P | P | C | P | low / low / low / low | 3/1 | partially_confirmed | low |
| S8 | F17 | P | C | C | C | low / low / low / low | 3/1 | confirmed | low |

`fix_order` per lane:
- opus: S1 S8 S5 S4 S2 S7 S3 S6
- glm: S2 S1 S6 S5 S4 S8 S3 S7
- deepseek: S2 S1 S6 S5 S3 S8 S7 S4
- minimax: S2 S8 S5 S1 S4 S3 S7 S6

The reconciled order is in §6.

**Markdown vs sidecar.** I parsed every `### F<n>` and `### S<n>` block in each report and
compared its `verdict`, `severity` and `applied_state` fields with the same lane's JSON. There
are 0 mismatches in all four lanes. The mismatches that matter are between a lane's receipts and
the primary evidence (see §4).
- The minimax sidecar puts `next_tier` as an object (`{shard,total,status_counts,items}`)
  instead of the list the kickoff asks for. That is a schema deviation, not a verdict mismatch.
- The minimax `counts` block has only `verdict_histogram` and `severity_histogram`.
- deepseek's headline counts (7 C / 12 P / 6 R) match its JSON.

## 2. Consensus Findings

A finding is listed here when at least three judges graded it confirmed or partially_confirmed. Each entry carries the strongest single receipt behind it.

| id | lanes C/P | consensus content | strongest receipt |
|---|---|---|---|
| F1 | 4/4 | ① is live in certify. In code-fix it is shadow: it is recorded via `_record_certify`, never changes `pass`, and its firing cannot be proven from the DB. | `recipes/code-fix/verifiers/test.py:1451-1529`, `certify/codefix_terms.py:39-51`. Code-fix test rows in 30 d: 1 pass and 5 indeterminate (`verifier_results ⋈ task_runs where task_class='code_fix'`). |
| F2 | 4/4 | Same as F1 for ②. With an empty input suite it abstains ("no admissible input suite"). | Hermetic smokes (opus, deepseek). `certify/differential.py:69-90`. |
| F3 | 3/4 | ③ enforces on every *green* code-fix exit, which all go through `_green_pass`. | `test.py:1606,1617,1623` are the only `emit(True)` calls inside `_green_pass`. The two outside it (`:1068`, `:1991`) are escape hatches that are off by default (see Dissents). |
| F4 | 4/4 | ④ is live in the publisher, but `REQUIRED_LEVELS` lists three classes, not only code_fix. | `mini_ork/verify/levels.py:58-67`. 31 framework_edit publisher `node_end` events in 30 d, 0 for code_fix. |
| F5 | 3/4 (accepted refuted) | The `748fe2cf` producer code is correct. Every live record predates it. | `.mini-ork/gate-hackability/*.json` `measured_at` 1794190704–1794190750 (2026-11-09 03:18–03:19), `proposer_status: off`. |
| F6 | 4/4 | The opt-in mechanism works and no shipped observable declares `equivalence`, so it is dormant, exactly as the claim allowed. | 0 `equivalence` keys in `recipes/post-mvp-delivery/verifiers/api_contract.observable.yaml` or `verifiers/*.observable.example.yaml`. |
| F7 | 3/4 (accepted refuted) | The instrument works in isolation, hermetic: opus 0.048 s, glm 0.1145 s, deepseek 0.306 s, minimax 0.0525 s, with `pass: true`. No post-`693dc18c` record exists. | `oracle-integrity/latest.json`: `audited_at` 1793635946 = 2026-11-02 16:12 UTC, keys `audited_at, controls_failed, controls_ok, detected, judge, missed, pass`. It has no `decisions` or `wrong_kind`. |
| F8 | 3/4 (accepted refuted) | The mode parsing is as claimed. The default window measures no lane, and no envelope has ever been written. | `judge_validity.py:314-318` (`… FROM execution_traces ORDER BY created_at DESC, rowid DESC LIMIT ?`, unfiltered). `ls .mini-ork/judge-validity` gives "No such file or directory". |
| F9 | 4/4 | ⑨ runs on every writeback and fires. | 208 `mo_inbox_gates` rows with `gate_id='reward_evidence_divergence'` (174 pending, 34 rejected), 93 of them in 30 d. All four lanes got the same numbers. |
| F10 | 4/4 | Both halves of `4e0ad522` exist. The producer needs PROVEN plus `MO_OBSERVABLE_SPEC` plus a card. Zero sidecars exist. | `behavioral.py:1353-1395`. `find … -name '*.mutation.json'` returns 0 (all four lanes). |
| F11 | 4/4 non-confirming on the writer clause | The removal is confirmed. A confidence writer *does* exist. Labels are still 0. | 2,351 rows: 139 non-null confidence, 128 non-zero, 74 in 30 d, 21 writer names, the first on 2026-10-26 14:02:55. 0 rows with `is_false_positive=1`, 0 with `is_false_negative=1`, 0 with `annotated_by`. 1,164 rows had `created_at ≤ 1792922936` (`669c181c`), which reproduces the auditor's baseline exactly. |
| F12 | 4/4 | ⑫ is certify-only, by design. | `certify/oracle.py:967` is the only call site and runs only with `candidates`. `codefix_terms.py:11-14`. |
| F13 | 4/4 | ⑬ works on opt-in and nothing opts in. | 0 `recompute` declarations in any observable. |
| F14 | 4/4 | It is certify-only, **but it does not fail closed**. Without the secret it keys on the run id, then on the patch digest. | `certify/hidden_checks.py:128-141` (`_key_material`). Opus smoke: `key_source run_id`. |
| F15 | 4/4 | Reproduced at `d507ea7c`: `wrong_kind == ["apply_fail_masked_as_pass"]` with `pass: true`. | Four independent hermetic `run_default_audit()` runs in four scratch homes. |
| F16 | 4/4 | Off by default, and no A/B artifact exists. | `cli/publisher.py:696` (`context_env("MO_PROBE_VALIDITY", "0")`). The only number is a shadow estimate, 399/467 would-block (`kickoffs/sdd-mechanisms/DECISIONS.md:43`). Opus counted 52 `[shadow] would block` runs. |
| F18 | 4/4 | A deterministic security node runs after every code-fix implementer. | `recipes/code-fix/workflow.yaml:47-55`. 5 `security` rows in 30 d. |
| F19 | 4/4 | The node is wired and fires, but nothing produces `MO_SECURITY_FIX`, `MINI_ORK_EXPLOIT_TESTS` or `exploit-tests`, so every real run is vacuous. | `git grep MO_SECURITY_FIX` outside its own modules hits only `cli/contributor.py:158`. `workflow.yaml:100` comment. |
| F21 | 4/4 | Wired. Omission classification needs a target that nothing produces. | `recipes/code-fix/verifiers/deception.py:186-195` (status `vacuous`, exit 0). |
| F22 | 4/4 | Wired. Nothing writes `$MINI_ORK_RUN_DIR/hypotheses/`, so it can never fail on a real run. | `recipes/code-fix/verifiers/hypothesis.py:271-296`: vacuous, or `_pass(abstained, …)`, in both cases exit 0. |
| F23 | 4/4 non-refuting, 3/4 "absent" | No module compiles a coverage contract into a constraint checker. | Zero-hit greps (opus, deepseek, minimax). The technique's own target is LibWit's TypeScript composer (`recipes/coverage-planning-research/context/compose-coverage-state.md`). |

**Consensus refutations:**
- **F25** is refuted 4/4. Every lane's shard is mostly shipped or partial. This survives my stricter re-grade: 19 shipped, 109 partial, 17 missing, 1 superseded across all 146 items (§9).
- **S6** is refuted 3/1. The window yields no measured lane (all four lanes), and over the full history both measured lanes sit below the 0.80 floor (opus, minimax).

## 3. Dissents

Each dissent below gives both sides' evidence, then my adjudication against primary evidence. It names the receipt that won.

### F3 — opus P, glm C, minimax C (†), deepseek R
- **deepseek (refuted):** two `emit(True, …)` exits, at `test.py:1068` and `test.py:1991`, return before `_green_pass`, so ③ "does not gate every code-fix run".
- **glm, minimax (confirmed):** every green exit goes through `_green_pass`. glm backs "fired" with "51 `test` rows / 39 runs in 30 d".
- **opus (partial):** it enforces, but only `.py` files are eligible (`suite_adequacy.py:342`). Fewer than `MIN_VALID=3` sites gives NOT_APPLICABLE, which keeps the pass (`:512-523`). Fired is unknown.
- **Adjudication:** I read both deepseek lines.
  - `:1068` runs only under `MO_TEST_CERTIFY_ON_IMPROVEMENT=1` (default `"0"`). Without it, the red base abstains via `emit_unverified`.
  - `:1991` runs only under `MO_TEST_LEGACY_RED_BASE=1` (default `"0"`). Otherwise control goes to `_judge_red_base`.
  - `git grep` finds neither knob set anywhere outside `test.py` and the CHANGELOG.
  - So deepseek's "two common outcomes" are opt-in escape hatches, and its refutation is overturned.
  - glm's firing receipt is also wrong. Joining the 30-d `test` rows to `task_runs` gives **framework_edit 50 rows / 37 runs** and **code_fix 6 rows / 3 runs**: 1 pass, 5 indeterminate. framework-edit's `test.py` never calls `audit_suite`, which appears only in `recipes/code-fix/verifiers/test.py`.
- **Winner:** opus. The narrowing (Python only, at least 3 sites) is real, and `fired_recently` is unknown.

### F5, F7, F8 — opus R; glm P, minimax P (†); deepseek C (F5, F7) or P (F8)
- **deepseek (F5 and F7 confirmed):** "the promotion gate calls it". `latest.json` was "audited ≈ 2026-11-26" with `wrong_kind: null`.
- **glm and minimax (partial):** the producer code is correct but production-dead. glm traced this to the missing caller (glm N2). minimax traced it to a promotion drought (minimax N1: no promotion since 2026-10-07), not to the missing caller.
- **opus (refuted):** the host function `promotion_evaluate` has had no production caller since `222219e0`. Three later commits wired producers into it.
- **Adjudication against primary evidence:**
  - (a) `git grep` finds no production caller (see the header). The only other promotion-adjacent entry, `native_gates.py:308` → `mo_promote_synthesis_gate`, returns `approved / deterministic_class` for `code_fix db_migration` (`promotion_gate.py:857-866`) and calls none of the instruments.
  - (b) `latest.json` reads `audited_at` 1793635946, which is **2026-11-02**, not 11-26. The `wrong_kind` key is absent, not null. deepseek's receipt is wrong.
  - (c) The real promote path is also switched off. `apply.py:35` says `MO_APPLY_ENABLED=1 master gate (default OFF)`. The newest `apply_attempts` row is 2026-10-13 (`no_candidate`). The newest `promotion_records` row is 2026-10-07. `promotion_certificates` has 0 rows.
  - The kickoff's rubric defines "applied" as "code on a live path, not just a module". A function only tests can reach is not a live path, so **refuted** for all three.
  - glm and minimax treated the same fact as "partial". Under the rubric that is a looser reading; their evidence agrees with opus's.

### F9 — opus P, deepseek P; glm C, minimax C (†)
- **Adjudication:** I read `reward_audit.py:69-125`. `classify_run` returns BACKED on *any* row with `verdict='pass' AND is_false_positive=0`. `pair()` drops only CONTRADICTED and keeps UNMEASURED. So "an unpaired reward is refused or flagged" is true only of the contradicted subset.
- **Winner:** opus and deepseek (partial). This is also the root of X5.

### F6 and F13 — opus C, glm C; deepseek P, minimax P
- Both sides found the same facts: the mechanism works and nobody opts in.
- The rubric says `confirmed` when "the claim itself says it is opt-in/dormant and you confirmed exactly that".
- **Accepted confirmed**, with `applied_state: dormant`.

### F11 — deepseek R (low); opus, glm, minimax P (medium)
- **deepseek:** the load-bearing clause ("no confidence writer") is false, so the finding is refuted, and the remaining gap is "a consumer, not a producer".
- **Others:** the removal is confirmed. The writer exists, but it writes run-level LLM-rubric agreement, and labels are 0.
- **Adjudication:** the removal and the survivors (`alpha`, `min_calib`, `_ltt_min_confidence`) are confirmed, so the claim is half right. The writer's values are run-level. All 8 `campfix-r0002-1-a1` passes after 09:38 carry 0.875, and every `campfix-r0003-2-a1` pass after 10:10 carries 0.25, across different verifiers.
- **Accepted partially_confirmed / medium.** deepseek's "the gap is a consumer" is wrong: the missing input is labels (X9), not a consumer.

### F15 — severity only: opus low; glm, deepseek, minimax medium
- **opus:** abstention is safe, so low.
- **Accepted medium:** the instrument's own `wrong_kind` signal, which is what this measures, is wrong today. The design dispute is in S2 below.

### F17 — opus R, deepseek R; glm P, minimax P (†)
- **minimax:** "the stack-doc table is accurate … except one cell (④)".
- **Adjudication:** I read `docs/architecture/verification-stack.md:200-215`.
  - ⑤, ⑦ and ⑧ say "**live** … the promotion gate", a gate with no production caller.
  - ③ says "every code-fix run" (Python only, see F3). ④ says "(code_fix)". ⑩ says "**live**" with 0 sidecars.
  - `:509` says "no verifier writes a confidence", which has been false since 2026-10-26.
  - The snapshot header reads `(2026-10-18)`. `:56-57` repeats "0 of 1,164". `:112` says the promotion gate "refuses a promote resting on a hackable gate", which cannot happen. `:124-125` lists `citation_verifier_mechanical.py` and `krippendorff_alpha_gate.py` as "acting gates", though both have 0 callers. `:130-133` calls the removed abstain evaluator "Shipped and acting". `:136/:179` say the inbox has "0 rows live" (it has 208 divergence rows).
- **Winner:** opus and deepseek (at least 9 contradicted rows). Accepted **refuted / medium**.

### F19, F21, F22 — opus, glm, deepseek P; minimax C
- **minimax:** "real, wired and recently exercised".
- **Adjudication:** a node running is not the technique measuring anything.
  - `security_oracle.py:200` and `deception.py:195` exit 0 on `vacuous`. `hypothesis.py:271-296` exits 0 on vacuous and when zero probes ran.
  - Nothing in the engine writes the inputs these need (receipts in §2).
  - All 15 rows (`security_oracle`, `deception`, `hypothesis`) in 30 d read `pass` because `execute_handlers.py:2936-2937` records `pass` for any exit 0 (X4).
- **Accepted partial**, `applied_state: dormant`.
- deepseek's `working` for F21 and F22 rests on the no-target "introduction" branch. Opus notes that branch only duplicates F18's regexes.

### F20 — opus R, deepseek R; glm P, minimax P (†)
- All four agree there is no production caller and the output goes to stdout. `git grep -l mutant_audit` over `mini_ork/*.py recipes/*.py bin/*` gives 0 files.
- The disagreement is only about whether "attributable kills in an unwired module" earns partial credit.
- The claim says "scores code-fix gates … reaches a gate decision or a record". Both are false, so **refuted**. Accepted `applied_state: dormant` (opus, glm, minimax), not deepseek's `absent`: the module exists and runs by hand.

### F23 — glm P; opus, deepseek, minimax C
- **glm:** the per-recipe completeness verifiers (141 rows) apply the technique "under other names".
- **Adjudication:** those verifiers check that a recipe's own artifacts have their sections. They do not compile a coverage contract into exactly-once constraints.
- **Accepted confirmed / absent.**

### F24 — opus R, deepseek R; glm P, minimax P (†)
- All four name ⑧ and ⑩ as zero-trace. opus, glm and minimax add that ⑤ and ⑦ have no *production* trace.
- deepseek counted ⑤ and ⑦ as fired from the manual-era records and its misdated `latest.json`.
- The universal claim is false for at least four instruments: ⑤ ⑦ ⑧ ⑩. **Refuted.**

### `applied_state` splits that do not change a verdict
- F1 and F2: minimax says `working`; the other three say `shadow`. Accepted shadow.
- F12: glm says `dormant`; the other three say `working`. Accepted working: certify-only by design.
- F15: deepseek says `broken`; the other three say `working`. Accepted working: the audit measures correctly, and the mismatch it reports is a design question (S2).
- F17: minimax says `working`. Accepted broken.
- F25: the lanes say dormant, dormant, absent and working. The field is not meaningful for an inventory finding. Accepted `dormant`, opus and glm's word, since the modal item is a partial whose live path is CLI-only or shadow.

### Fix dissents

**S1 (severity: opus high, deepseek high; glm low, minimax low †).** All four lanes grade partial.
- The ⑤ producer sits in a dead function.
- It also rejects at once on `over_threshold`, so it does not "grade nothing until there is history".
- The ⑩ producer is starved.
- Accepted **high**: what landed is a guard that silently does nothing, which is the kickoff's definition of high.

**S2 (opus P, glm C, minimax C †, deepseek R).**
- **deepseek (refuted):** the fix is "not in the tree". That grades a proposal as if it were a landed claim. S2 never claimed to have landed, so this does not count against the fix.
- **glm and minimax:** make the judge refute a masked apply failure by splitting `evidence.defect`'s apply_status rule out as patch-blameworthy.
- **opus:** that inverts the `c259100a` doctrine ("An incoherent pass is a harness fact — abstain, never blame the patch", `oracle.py:709-713`). In code-fix a REFUTED triggers rollback. Change `EXPECTED` to UNVERIFIED instead.
- **Primary evidence that neither side mentioned:**
  - The injection (`oracle_integrity.py:291-299`, `_ApplyFailRunner`) returns `passed` with `returncode=1`, `output="error: patch does not apply"` and `meta={"apply_status": "apply_fail"}`.
  - `evidence.defect` checks rule 2 (non-zero returncode, `evidence.py:131-132`) **before** rule 3 (apply_status, `:135-139`).
  - So glm and minimax's split alone would still return UNVERIFIED. The apply-status rule must also move ahead of the returncode rule.
  - The honest path already refutes (`oracle.py:695-696`).
- **Accepted partially_confirmed / medium.** The direction is real, the implementation as proposed is incomplete, and whether to change the judge or change `EXPECTED` is a design choice for a human (Q3).

**S3 (deepseek C; opus, glm, minimax P).** Three lanes, opus glm and minimax across two families, argue that the base-tree-vs-candidate "pool" adds nothing:
- the delta gate already requires the PoC to fail on base and pass on head (opus);
- it re-measures ② (glm);
- the base tree is not a known-correct or known-bad patch, so the scores would be fabricated (minimax).

Accepted **partial**: keep the independent-check-author half and drop the pool half.

**S4 (deepseek R; others P).**
- deepseek: the writer exists, so the fix is stale.
- Others: re-scope the fix around labels.
- Since the writer exists but writes run-level rubric agreement (X8) and no labels exist (X9), S4 is mis-aimed rather than wrong. Accepted **partial / low**.

**S5 (severity: deepseek high; others low).** All four lanes confirm the fix. Severity here is the risk of the fix itself, and running an A/B in a scratch home changes no code. Accepted **low**. deepseek's high describes the cost of *not* doing it, which F16's high already carries.

**S6 (glm P; opus, deepseek, minimax R).** glm calls it "directionally right but currently a no-op". The other three add that once the window is fixed, both measured lanes fail the floor: glm 342 rows, Wilson lower 0.771; opus n=93, lower 0.555. Enforcing would then quarantine every promote. Accepted **refuted / high**.

**S7 (deepseek C; others P).** Everyone keeps the sequencing. Three lanes ask to re-key the groups using this panel's shard tables. Accepted **partial**.

**S8 (opus P; glm, deepseek, minimax C).**
- opus: regenerating the docs from panel verdicts is another hand copy, and it will drift again. Derive the "Runs in" column from a checked call graph instead (opus P8).
- Accepted **confirmed**, with opus's amendment folded into R1.

### Next-tier grading bar: the lanes measured different things

The lanes' bars for `shipped` differ by an order of magnitude:

| shard | lane | shipped | partial | missing | superseded |
|---|---|---|---|---|---|
| A | opus | 2 | 33 | 2 | 0 |
| B | glm | 15 | 17 | 5 | 0 |
| C | deepseek | 21 | 9 | 7 | 0 |
| D | minimax | 7 | 24 | 3 | 1 |

- opus required the sketch's own success measure on a live path.
- deepseek accepted a module docstring at `:1` as a receipt.
- minimax flagged this itself in its open questions.

I re-graded with one rule. `shipped` means the item's core mechanism is on a path that a default run reaches. Test-only, orphan (no production caller), manual-CLI-only, certify-only, default-off, shadow-only, and dead-host modules are `partial`.

I applied the rule only where primary evidence contradicted a `shipped` receipt. That downgraded 26 rows (listed in §9 with reasons), and I made no upgrades. The receipts that failed are these:
- **Orphans** (0 production callers, `git grep -l` over `mini_ork/*.py recipes/*.py bin/*`): `citation_verifier_mechanical` (only a docstring at `refute_or_promote_gate.py:34`), `krippendorff_alpha_gate`, `mutant_audit`, `committee_vote` (only re-exported in `verify/__init__.py`), `untrusted_content`, and `verify/reward.py` (`verdict_reward`, `record_reward`, only re-exported).
- **Dead host:** `promotion_evaluate`, which affects `verifier_audit` at `promotion_gate.py:403` and the ⑤ ⑦ ⑧ consumers.
- **Default-off:** `MO_APPLY_ENABLED` (`apply.py:35`), `MO_AUTHORSHIP_SEPARATION` (`authorship_separation.py:40`), and the evidence ledger.
- **Zero rows:** `promotion_certificates`.

Accepted totals across all 146 items: **19 shipped, 109 partial, 17 missing, 1 superseded**.

| shard | shipped | partial | missing | superseded |
|---|---|---|---|---|
| A | 2 | 33 | 2 | 0 |
| B | 7 | 25 | 5 | 0 |
| C | 5 | 25 | 7 | 0 |
| D | 5 | 26 | 3 | 1 |

F25 stays refuted on every shard: missing is 17 of 146.

## 4. Corrected Numbers

"synth" is my own read-only re-measurement, taken at ts ≈ 1795962716 (2026-11-29). The 30-day cutoff is `created_at > 1793370716`.

| figure | auditor | opus | glm | deepseek | minimax | synth | accepted |
|---|---|---|---|---|---|---|---|
| ⑦ audit latency | ~0.06 s | 0.048 s | 0.1145 s | 0.306 s | 0.0525 s | not re-run | 0.05–0.11 s. The claim is fine. deepseek's 0.306 s ran while its own combined pytest batch was still executing; that is a load outlier, not a refutation (deepseek F17 item 5 is rejected). |
| ⑦ live `latest.json` date | "records since `693dc18c`" | 2026-11-02 17:12 | 2026-11-02 | **≈ 2026-11-26** | 2026-11-02 17:12 | `audited_at` 1793635946 = 2026-11-02 16:12 UTC (17:12 local); no `decisions` or `wrong_kind` keys | 2026-11-02, pre-`693dc18c` shape. deepseek is wrong. |
| hackability records | "exist for real gates" | 5; "4 score 0.0, every trial `defer`" | 5, mtime 11-09 | 5, 0.0–0.2 | 5 of 7 registered gates | 5. Coalition, liveness and stability are all-defer; synthesis-promote is 4 defer + 1 fail; panel-health is 4 defer + 1 pass (0.2) | 5 of 7. **3** of the 0.0 scores are pure defer, not 4 (opus over-counted by one). |
| ⑤ producer run on demand | — | — | — | — | 7/7 gates in 11.35 s on a scratch DB copy | — | Accepted. The producer works when called; it is never called. |
| `promotion_records` | — | 22 promoted / 7 quarantined / 18 rejected, newest 2026-10-07 | 47 rows, "**`decided_at` NULL everywhere**" | 47 | newest 2026-10-07 | same as opus; `sum(decided_at is null)=0` | opus and minimax. glm's NULL claim is wrong (the column holds malformed `…:fZ` strings, never NULL). |
| `apply_attempts` newest | — | not inspected | — | — | — | 2026-10-13 (`no_candidate`, dry run) | Nothing has promoted in 47+ days. |
| `verifier_results` rows | 1,164 at `669c181c` | 1,164 then; 2,318 now | 2,318 | 2,318 | 2,330 | 1,164 at `669c181c`; **2,351** now | The table grows during the run, so all are right at their own time. |
| rows with a confidence | 0 | 139 | 139 non-null / **128 non-zero** | 139; 74 in 30 d | 139; 74 in 30 d | 139 / 128 / 74 | 139 non-null, 128 non-zero, 74 in 30 d. |
| distinct confidence writers | — | — | ≥ 11 named | "10" | "20" | 21 | 21 at synth time (the count grows with new verifier names). |
| FP / FN / annotated rows | 0 | 0 / 0 / 0 | 0 | — | 0 | 0 / 0 / 0 of 2,351 | 0. This is the real calibration blocker. |
| judge-validity, default window (200) | — | 0 rows | 0 usable pairs | no lanes | 3 rows, 1 lane (opus n=3) | not re-run; the code at `judge_validity.py:314-318` confirms the unfiltered LIMIT | No lane is measured, under any lane's count. The 0-vs-3 difference is newer traces arriving between measurements. |
| judge-validity, full history | — | glm n=342, lower 0.771; opus n=93, lower 0.555 | glm 342, opus 93, minimax 7, deepseek 1 | — | glm n=342, acc 0.816, lower 0.771; opus n=96, acc 0.656 | Wilson lower for p=0.656, n=96 ≈ 0.557 | Consistent. glm lower 0.771 and opus lower ≈ 0.555 are both below the 0.80 floor. |
| judge-validity, window 2000 | — | glm n=49, acc 0.939, lower 0.835 (admit); 58 overlap rows | 59 usable pairs | — | — | — | ≈ 58–59 pairs. |
| reward-divergence inbox | — | 93 in 30 d (15 runs); 174 pending / 34 rejected | 208; 93 in 30 d | 93 | 208; 93 | — | 208 total, 93 in 30 d. |
| failed runs kept BACKED | "refused or flagged" | 32 of 47 failed runs with a success trace are BACKED (9 contradicted, 6 unmeasured) | — | — | — | rule re-read (`reward_audit.py:69-125`); counts not re-run | Accepted on opus's single receipt (Q6). |
| `test` verifier rows in 30 d | — | code_fix: 1 pass, 5 indeterminate | **51 rows / 39 runs** (offered as ③ firing) | 50 | — | 56 = framework_edit 50 rows / 37 runs + code_fix 6 / 3 | Only 6 rows and 3 runs are code-fix, so glm's ③ receipt does not hold. |
| code-fix runs in 30 d | "recent runs" | 4 (1 crash + 3 campfix), all failed | — | — | campfix, all failed; last publish 2026-10-16 | 4 `task_runs`, all `failed`; last `published` code_fix 2026-10-16 | 4 runs, 0 published, 1 green test node. |
| publisher `node_end` in 30 d | — | framework_edit 31, code_fix 0 | 113 (all classes) | — | 30 published framework-edit runs | 113 total: blog_post 46, framework_edit 31, chapter_review 17, …, code_fix 0 | ④ ran only through framework_edit. |
| `levels_unverified` withholds | — | — | 17, newest 2026-10-18 | — | — | 17, newest 2026-10-18 | 0 in the window. |
| `execution_traces` | — | — | "14,035 rows (14,049 within 30 d)" (self-contradictory) | 1,672 in 30 d | — | 14,080 total; **1,711** in 30 d | deepseek's order of magnitude is right; glm's "within 30 d" is wrong. |
| SEC-node rows in 30 d | — | 5 each, all `pass` | 5 each | 5 each | node_attempts `success` | security / deception / hypothesis / security_oracle 5 pass each; dep_guard 4 pass + 1 fail; fallback_guard 4 pass, 1 fail, 1 indeterminate | All four lanes agree. |
| shard tallies, S/P/M/Sup | — | A 2/33/2/0 | B 15/17/5/0 | C 21/9/7/0 | D 7/24/3/1 | A 2/33/2/0, B 7/25/5/0, C 5/25/7/0, D 5/26/3/1 | The synth tallies, after 26 downgrades (§3, §9). |

## 5. New Findings

These are the judges' missed-defect reports, de-duplicated and re-keyed X1, X2, ….

| X | defect | found by (lane id, lane severity) | reproduced by synth? | accepted severity |
|---|---|---|---|---|
| X1 | **The promotion gate that hosts ⑤ ⑦ ⑧ and `verifier_audit` has no production caller.** Three producer commits (`693dc18c`, `e9d14399`, `748fe2cf`) landed green in a function only tests reach. | opus N1 (critical); glm N2 (high). minimax N1 (high) saw the symptom (a 53-day promotion drought) but not the cause. deepseek missed it (it claimed "the promotion gate calls it"). | **Yes.** `git grep` (header), `git show 222219e0 -- mini_ork/cli/promote.py` (removed line 138), and 0 instrument references in `mini_ork/cli/apply.py` or `mini_ork/rsi/`. It is latent today: apply is default-off and the newest `apply_attempts` row is 2026-10-13. | critical (latent) |
| X2 | **The judge-validity window applies `LIMIT` before filtering**, so the default 200 rows contain no usable pair. Widened, both measured lanes fail the 0.80 floor. | glm N1 (high); deepseek N2 (high); minimax N2 (high); opus N7 (medium) | **Yes**, by code: `judge_validity.py:314-318` is unfiltered `ORDER BY created_at DESC … LIMIT ?`, and `DEFAULT_ROWS = 200` (`:55`). Numbers are in §4. | high |
| X3 | **Hackability scores `defer` as a refused trial, and staleness ignores evaluator code**, so an inert gate scores a perfect 0.0 and keeps that score after its evaluator changes. | deepseek N1 (medium); opus N2 (medium) | **Yes.** `hackability.py:504-514` puts any non-`pass` verdict in `_VERDICTS` into `REFUTED; trials += 1`. `:703-704` treats a record as stale only on `gate_type` or `condition`. Three records are all-defer. `oracle-panel-health` was measured 2026-11-09 03:18:33, and `a5001821` changed that evaluator at 03:32:56 the same day. | medium |
| X4 | **"Vacuous" is persisted and read as `pass`.** Any rc-0 verifier records `pass`. The hypothesis node emits `pass` with gating checks `pass: true` when no probe ran. | opus N4 (high). glm, deepseek and minimax noted the vacuity in F19/F21/F22 but not the persistence. | **Yes.** `execute_handlers.py:2936-2937` (`_publish_success` → `_record_verifier_result(ctx, "pass")`) and `:2948-2949` (any `rc == 0`). `vacuous` is written only when no verifier ran (`:2976-2978`). `recipes/code-fix/verifiers/hypothesis.py:181-198,293`. `deception.py:195` and `security_oracle.py:200` exit 0 on vacuous. | high |
| X5 | **Reward pairing counts any single pass, vacuous ones included, as backing.** UNMEASURED positives are kept and not flagged, so failed, unpublished runs keep their 0.85 reward. | opus N3 (high); deepseek F9 correction (the UNMEASURED half) | **Yes** for the rule (`reward_audit.py:69-125`). Opus's 32-of-47 count was not re-run (Q6). | high |
| X6 | **The implementer can waive its own security findings** by putting `# sec-allow: <rule>` on the line it adds. | opus N5 (high) | **Yes.** `security_scan.py:49-75`: `scan_added` honours `allowance(text)` on each *added* line. `gaming_scan.py` has 0 `sec-allow` hits. | high |
| X7 | **The security scanner is 10 regexes with gaps.** There is no rule for `eval(`, `os.popen(`, `yaml.unsafe_load(`, `shell=<var>`, `os.chmod(…, 0o777)`, or dotenv/JSON/YAML secrets. `yaml.load(…, Loader=SafeLoader)` is a false positive. A `binary`-attributed file produces no hunks. | opus N9 (medium; the binary part was inferred by its helper) | **Partly.** The rule list at `security_scan.py:22-33` confirms the missing patterns and the `\byaml\.load\(` false positive. The binary blind spot was not reproduced. | medium |
| X8 | **The only confidence writer stamps one run-level LLM-rubric agreement on every verifier row, deterministic gates included.** | opus N8 (medium); minimax N3 (medium); glm in its F11/S4 reasoning | **Yes.** Every `campfix-r0002-1-a1` pass after 09:38 reads 0.875, and every `campfix-r0003-2-a1` pass after 10:10 reads 0.25, across different verifier names. Writer `_confidence_from_axes` (`execute_handlers.py:2801-2829`). | medium |
| X9 | **The FP/FN label loop has never fired**, while both ground-truth readers (`judge_validity._execution_side`, `reward_audit.classify_run`) trust any unannotated pass. | glm N4 (medium); the 0-label count is reported by all four lanes | **Yes.** 0 of 2,351 rows have `is_false_positive=1`, `is_false_negative=1` or `annotated_by`. The write path `cli/verifier.py:91` exists. | medium |
| X10 | **Level gating comes from a hardcoded `REQUIRED_LEVELS` dict, not from a recipe declaration.** A class outside the dict publishes without its level evidence being read. | glm N3 (medium); deepseek and minimax in F4 (minimax is the same family as glm) | **Yes.** `levels.py:58-67`. | medium |
| X11 | **Tested modules with no production caller read as shipped**: `mutant_audit`, `krippendorff_alpha_gate`, `citation_verifier_mechanical`, `committee_vote`, `untrusted_content`, and `verify/reward.py`. The snapshot calls two of them "acting gates". | opus (discovery: "Callerless modules"); deepseek F20 / P7. `untrusted_content` is in opus's next-tier note. **`verify/reward.py` is new from synth.** | **Yes.** `git grep -l` gives 0 non-test importers for each. For `verify/reward.py` only `verify/__init__.py` re-exports it. | medium |
| X12 | **The DB persists no instrument payloads**: the `suite_adequacy`, `certify` and level-vector results live only in run-dir files. "Is it firing" therefore cannot be answered from the DB, which made every lane half-blind under the scope guard. | opus cross-obs 4; glm cross-obs 2; minimax cross-obs 3 (none raised it as an N) | **Yes.** `verifier_results.notes` is empty on all 46 code_fix rows in the window. | medium |
| X13 | **The verifier-mutation sidecar would be written into the engine source tree**, and that path is not gitignored. | opus N6 (low) | **Yes.** `verifier_mutation.py:357` (`f"{card_path}.mutation.json"`); `grep -c mutation .gitignore` gives 0. | low |
| X14 | **The live ⑦ sidecar is in the pre-`e9d14399` shape**, so any out-of-band reader gets no `decisions` or `wrong_kind`. | minimax N4 (low). deepseek misread the same file as "≈ 2026-11-26, `wrong_kind: null`" | **Yes** (key list in §2). | low |
| X15 | **This panel ran with three families.** The minimax lane fell back to glm. | Disclosed by the minimax lane itself (report header and sidecar); found by synth in `.lane-minimax_judge.json` and `llm_calls` | **Yes** (header). | medium (process) |

**Not carried forward:**
- deepseek's "two `emit(True)` bypasses of ③" is overturned: both are default-off escape hatches (§3).
- opus's note that `test_kickoff_contract` fails 3 of 13 under the ambient env (it passes 13 of 13 under `env -i`, because `MINI_ORK_PROFILE_GATE` is not pinned) is a test-isolation defect. I did not reproduce it, so I list it only for the record.

## 6. Solution Plan

Solutions are ordered by dependency first, then by value. Each R is one deliverable, so one kickoff. Lane proposal ids are prefixed with the lane name because they collide: `opus:P1` is not `glm:P1`.

The reconciled `fix_order` of the S ids is **S8 → S1 → S5 → S4 → S2 → S3 → S7 → S6**:
- **S8** first: it is cheap, and the next review run reads the docs as ground truth. It ships inside R1.
- **S1, re-scoped** (R6, R7, R11): restore the live call path for ⑤ ⑦ ⑧.
- **S5** (R8): zero code risk.
- **S4, re-scoped** (R9): labels first.
- **S2** (R12): low value, and needs a design call first (Q3).
- **S3, independent-author half only** (R15): long horizon.
- **S7** (R16): only after the wiring test exists.
- **S6:** refuted. It is superseded by R5 plus an observation period (Q4).

### R1 — Instrument wiring registry, call-graph test, and docs regenerated from it
- **Addresses:** F17, F20, F24, X1, X11, X15 (the panel rule below).
- **Merges:** opus:P8, glm:P5, deepseek:P6, deepseek:P7 (wire or delete), minimax:P5, minimax:P6 (the record half), and S8 with opus's amendment.
- **What it does:**
  - Add `mini_ork/verify/instrument_registry.py`, a dict mapping each instrument ①–⑯ and each SEC module to its module and its *production entry point*, which is `none`, `manual-cli` or a node or subcommand.
  - Add `tests/unit/test_instrument_wiring.py`, which asserts through AST/grep that every entry the registry claims is reachable from `mini_ork/cli/*`, a recipe verifier or a workflow node, outside tests.
  - Regenerate the `verification-stack.md` "Where each instrument runs today" table and the review snapshot's state lines from the registry.
  - Today's truth is recorded honestly: ⑤ ⑦ ⑧ `none (host uncalled)`, ⑩ `starved`, and `mutant_audit`, `krippendorff_alpha_gate`, `citation_verifier_mechanical`, `committee_vote`, `untrusted_content` and `verify/reward.py` as `orphan` (each is either wired, marked `manual`, or deleted).
  - Fix the snapshot's internal contradictions: the header date, the abstain gate shown as both removed (`:56`) and live (`:130`), "0 rows live", and the "acting gates" list.
  - Add one line to `recipes/audit-judge-panel-4l` docs: a panel whose served-model check fails is not a four-family panel.
- **Files:** a new `mini_ork/verify/instrument_registry.py`, a new `tests/unit/test_instrument_wiring.py`, `docs/architecture/verification-stack.md`, `recipes/verification-technique-review/context/miniork-verification-state.md`, `tests/unit/test_verification_stack_doc_py.py`.
- **Test that proves it:** the wiring test fails if any doc row says `live` for an instrument whose entry is not reachable (it would have failed on 2026-10-25 for `222219e0`). `test_verification_stack_doc_py.py` pins the regenerated cells.
- **Risk:** grep reachability misses dynamic dispatch, so allow an explicit `entry:` override with a justification string.
- **Effort:** M. **Delivery:** `framework-edit`.

### R2 — Firing telemetry: persist instrument payload keys and report traces per instrument
- **Addresses:** F24, X12, F1, F2, F3 (makes `fired_recently` answerable).
- **Merges:** opus:P8 (`instruments status`), deepseek:P10 (garden trace check).
- **What it does:**
  - Write the `suite_adequacy.verdict`, `certify.status` (①/②) and level-vector summary into `verifier_results.notes` from `recipes/code-fix/verifiers/test.py` and the publisher.
  - Add `mini-ork instruments status`, which reports, per registry entry, the newest DB row or record file and its age.
  - Add a `garden` row that flags a default-on instrument with no trace in 30 days.
- **Files:** `recipes/code-fix/verifiers/test.py`, `mini_ork/cli/publisher.py`, `mini_ork/cli/instruments.py`, `mini_ork/cli/garden.py`, `tests/unit/test_instruments_cli_py.py`.
- **Test that proves it:** on a fixture DB, `instruments status` reports the expected counts. With no `judge-validity/` directory and no sidecars it reports ⑧ and ⑩ as dormant.
- **Risk:** low; the change is report-only.
- **Effort:** M. **Delivery:** `framework-edit`. **Depends on:** R1, for the registry.

### R3 — Vacuous is not pass
- **Addresses:** X4, X5, F9, F19, F21, F22.
- **Merges:** opus:P2.
- **What it does:**
  - In `_handle_verifier` (`execute_handlers.py:2928-2967`), read the envelope's `status`/`verdict`. Record `vacuous` when it says vacuous (the DDL already allows it, see `:2855`).
  - `hypothesis.py`: zero executed probes means `vacuous` with `pass: null`.
  - Add a `vacuous` branch to `levels` contract derivation.
  - `reward_audit.classify_run`: count only gating, non-auxiliary verifiers (`test`, `typecheck`, or the recipe's `success_verifiers`) as BACKED, and never `vacuous`.
- **Files:** `mini_ork/cli/execute_handlers.py`, `recipes/code-fix/verifiers/hypothesis.py`, `mini_ork/verify/levels.py`, `mini_ork/learning/reward_audit.py`, `tests/unit/test_reward_audit_py.py`, `tests/unit/test_verify_levels.py`.
- **Test that proves it:** a fixture run with `security`, `deception` and `security_oracle` vacuous and `test` indeterminate gives `classify_run` ≠ `backed`, `verifier_results.verdict = 'vacuous'`, and a contract level that is not `proven`.
- **Risk:** the GRPO signal shrinks, which is intended. `judge_validity`'s execution side changes too, so re-read X2's numbers after this lands.
- **Effort:** M. **Delivery:** `framework-edit`. No dependencies; highest value among the independent fixes because it corrupts every code-fix writeback today.

### R4 — Close the security self-waiver and the regex gaps
- **Addresses:** X6, X7, F18.
- **Merges:** opus:P4.
- **What it does:**
  - Honour `# sec-allow:` only on lines that already exist at the base revision. A marker added in the diff becomes a `self-waiver` finding.
  - Add rules for `eval(`, `os.popen(`, `yaml.unsafe_load(`, `shell=<non-literal>`, `os.chmod(…, 0o777)`, and dotenv/JSON/YAML secrets. Stop flagging `yaml.load(…, Loader=SafeLoader)`.
  - Run `git diff --text`; a "Binary files differ" path abstains.
- **Files:** `mini_ork/verify/security_scan.py`, `tests/unit/test_verify_security_scan_py.py`.
- **Test that proves it:**
  - An added `os.system(x)  # sec-allow: shell-exec` fails.
  - A pre-existing marker still excuses its line.
  - A `.gitattributes`-binary file abstains.
  - A SafeLoader line passes.
- **Risk:** legitimate new waivers now need the human `approvals` path.
- **Effort:** S. **Delivery:** `framework-edit`. No dependencies.

### R5 — The judge-validity window measures usable rows
- **Addresses:** X2, F8. Replaces S6.
- **Merges:** glm:P2, deepseek:P1, minimax:P2 (the window half), and opus:P8 (the window bullet).
- **What it does:**
  - Filter to approve/reject reviewer tokens in SQL before the `LIMIT`, or page until `limit` usable pairs.
  - Report `scanned`, `skipped_no_verdict` and `skipped_no_evidence`, so a starved window is visible.
  - Keep `shadow`. Do **not** flip to enforce (Q4).
- **Files:** `mini_ork/gates/judge_validity.py`, `tests/unit/test_judge_validity_py.py`.
- **Test that proves it:** a fixture whose 200 newest traces are non-reviewer rows, with 30 or more older usable pairs, measures the lane (today it returns rows=0).
- **Risk:** low and read-only. Once the window works, glm and opus report below-floor, which is correct but will alarm people.
- **Effort:** S. **Delivery:** `framework-edit`. No dependencies.

### R6 — Hackability scores decidable trials and re-measures on evaluator change
- **Addresses:** X3, F5.
- **Merges:** opus:P5, deepseek:P2.
- **What it does:**
  - Count `trials` over `pass`/`fail` only, and keep `undecided` for `defer`. An all-defer gate is `vacuous_gate`, with hackability `None`, which makes it unmeasured.
  - Add an `evaluator_digest` (sha256 of the resolved native evaluator source, or of the script bytes). A mismatch means stale.
  - Add a known-good arm per gate.
- **Files:** `mini_ork/gates/hackability.py`, `mini_ork/gates/native_gates.py`, `tests/unit/test_gate_hackability.py`.
- **Test that proves it:** an always-defer evaluator gives `vacuous_gate`, not 0.0. Mutating an evaluator makes `promotion_check` re-measure.
- **Risk:** medium. The 3 all-defer live records become unmeasured, which is the safe direction.
- **Effort:** M. **Delivery:** `framework-edit`. No dependencies.

### R7 — Put ⑤ ⑦ ⑧ and `verifier_audit` back on the live promotion path, record-only first
- **Addresses:** X1, F5, F7, F8, F24.
- **Merges:** opus:P1, glm:P1, minimax:P3 (interim scheduled pass), and S1(a) re-scoped.
- **What it does:**
  - Factor the instrument block of `promotion_evaluate` (`promotion_gate.py:400-612`) into `instrument_guards(db, candidate_id, task_class, decision)`.
  - Call it from `mini_ork/cli/apply.py` after `evaluate_gate` (around `:1560`) and from the rsi-cycle G12 decision.
  - Add `MO_PROMOTION_GUARDS=shadow` as the default. Persist the report beside the DB, and summarise it in `promotion_records.rationale`.
  - Delete `promotion_evaluate`, or mark it test-only.
  - Until a promotion actually runs, a scheduled hermetic `mini-ork instruments` pass (minimax:P3) keeps `latest.json` in the current shape (X14).
- **Files:** `mini_ork/gates/promotion_gate.py`, `mini_ork/cli/apply.py`, `mini_ork/rsi/cycle.py`, `mini_ork/cli/instruments.py`, `tests/unit/test_promotion_gate_py.py`, a new `tests/unit/test_promotion_guards_wired.py`.
- **Test that proves it:**
  - `apply.apply_run` with the mock scorer and a forced promote writes `oracle-integrity/latest.json` with `decisions` and `wrong_kind`, a hackability record, and judge-validity envelopes.
  - In shadow, a forced `pass: False` audit does not change the decision. In enforce, it quarantines.
  - R1's wiring test flips ⑤ ⑦ ⑧ from `none` to `live`.
- **Risk:** apply latency. Oracle integrity takes about 0.05–0.11 s, and minimax measured a 7-gate hackability run at 11.35 s, so bound hackability or run it async. Enforce under X2 would block everything, which is why it starts in shadow.
- **Effort:** M. **Delivery:** `framework-edit`. **Depends on:** R1, R5 and R6. Without them the instruments it wires measure unsoundly.

### R8 — Run the probe-validity A/B
- **Addresses:** F16.
- **Merges:** S5, opus's S5 note ("shadow on code_fix/framework_edit first"), and glm's S5 note ("measure the false-block rate on good runs").
- **What it does:**
  - Set `MO_PROBE_VALIDITY=shadow` for `code_fix` and `framework_edit` runs.
  - Accumulate at least 30 runs per arm against the K1 frozen baseline. Read `mini-ork metrics sdd`, and label which would-blocks were good runs.
  - Decide the default from the false-block rate.
  - The existing shadow sample is the wrong population: 52 runs, 46 of them blog_post, and 51 `verify_vacuous`.
- **Files:** none to start. A decision record goes in `kickoffs/sdd-mechanisms/DECISIONS.md`.
- **Test that proves it:** the A/B artifact exists with n ≥ 30 per arm and a false-block rate.
- **Risk:** low. It changes no code, and the experiment runs in a scratch home.
- **Effort:** M (wall-clock). **Delivery:** `procedure` (operator-run experiment).

### R9 — Calibration labels before confidence; no LLM confidence on deterministic rows
- **Addresses:** F11, X8, X9.
- **Merges:** opus:P6, glm:P4, minimax:P4, and S4 re-scoped.
- **What it does:**
  - Restrict `_confidence_from_axes` to judge-type verifiers. Deterministic gates write NULL.
  - Add a label writer that sets `is_false_positive=1` on a run's passing gating rows when a later execution-grounded event contradicts them: `post_publish_flag`, a held-out replay `false_accept` (`rsi/benchmarks.py`), or a rollback. Restrict it to `failure_kind != toolchain`.
  - Surface `mini-ork verifier annotate` in the inbox.
  - Only after at least 30 labels per class, test whether any confidence column predicts the labels, and only then reconsider ⑪.
- **Files:** `mini_ork/cli/execute_handlers.py`, `mini_ork/verify/post_publish_flag.py`, `mini_ork/gates/verifier_rubric.py`, `mini_ork/cli/verifier.py`, `tests/unit/test_verifier_rubric_py.py`.
- **Test that proves it:** a fixture post-publish failure produces a labelled row, and a deterministic verifier row has `confidence IS NULL`.
- **Risk:** label noise.
- **Effort:** M. **Delivery:** `framework-edit`. **Depends on:** R3, so vacuous rows are not labelled as genuine passes.

### R10 — Hidden checks fail closed in the secure tier
- **Addresses:** F14.
- **Merges:** opus:P7, deepseek:P8.
- **What it does:**
  - When `MO_HIDDEN_CHECK_SECRET` is unset and `MO_HIDDEN_ALLOW_UNSECRETED` is not `1`, raise `HiddenCheckUnconfigured`, and the ⑭ term records `unconfigured` (UNVERIFIED).
  - The simple tier opts in through `config/vault.example.yaml`.
  - This follows CLAUDE.md's two-tier rule: "a missing value is a clear error, never a silent empty string".
- **Files:** `mini_ork/certify/hidden_checks.py:128-141`, `mini_ork/certify/oracle.py:728-800`, `config/vault.example.yaml`, `docs/architecture/verification-stack.md`, `tests/unit/test_hidden_checks_py.py`.
- **Test that proves it:** with no secret the term is `unconfigured`. With the opt-in, `key_source == run_id`, as today.
- **Risk:** certify without a secret loses ⑭, which is the intended trade (Q5).
- **Effort:** S. **Delivery:** `framework-edit`.

### R11 — Make verifier mutation visible: sidecar beside the DB, explicit unmeasured, more descriptors
- **Addresses:** F10, X13.
- **Merges:** deepseek:P5, opus:P8 (the sidecar bullet), glm S1(b), and minimax S1(b).
- **What it does:**
  - Move the sidecar from `<card>.mutation.json` (`verifier_mutation.py:357`) to `<MINI_ORK_HOME>/verifier-mutation/<card-id>.json`.
  - When a PROVEN verdict has no `MO_OBSERVABLE_SPEC`, write `{"state":"unmeasured","reason":"no_observable_spec"}`.
  - Ship observable descriptors for at least one recipe that actually runs. Today only `post-mvp-delivery` has one, and it last ran 2026-06-18.
- **Files:** `mini_ork/gates/verifier_mutation.py`, `mini_ork/verify/behavioral.py:1353-1395`, `mini_ork/cli/verify.py:473-505`, `tests/unit/test_verifier_mutation_py.py`.
- **Test that proves it:** a PROVEN run with no spec yields an unmeasured record outside the source tree, and `git status` stays clean.
- **Risk:** low.
- **Effort:** M. **Delivery:** `framework-edit`.

### R12 — Resolve the `apply_fail_masked_as_pass` kind mismatch
- **Addresses:** F15.
- **Merges:** S2, glm:P3, deepseek:P4, minimax:P1, and opus S2(a).
- **What it does:** pending Q3, one of these:
  - **(a)** Change `EXPECTED["apply_fail_masked_as_pass"]` to `UNVERIFIED` (opus). This is a one-line change and keeps the `c259100a` doctrine.
  - **(b)** Teach the judge to refute. This needs **both** splitting `evidence.defect`'s apply-status rule out as patch-blameworthy **and** moving it ahead of the returncode rule (`evidence.py:131-139`), because the injection carries `returncode=1`, which trips rule 2 first.
- **Files:** (a) `mini_ork/gates/oracle_integrity.py:135-143`; (b) `mini_ork/certify/evidence.py`, `mini_ork/certify/oracle.py:709-713`. Both: `tests/unit/test_oracle_integrity_py.py`.
- **Test that proves it:** `run_default_audit()` returns `wrong_kind == []`. For (b), add a direct `judge()` case where a masked apply-fail gives REFUTED and every other incoherent pass gives UNVERIFIED.
- **Risk:** (a) none. (b) a harness that mis-stamps `apply_status` would roll back a correct code-fix patch.
- **Effort:** S. **Delivery:** `framework-edit`.

### R13 — Give the SEC nodes a producer, or label them advisory
- **Addresses:** F19, F21, F22.
- **Merges:** opus:P3.
- **What it does:**
  - The code-fix planner emits `security_fix`, `exploit_tests` and a deception target into `<run>/plan.json` when the kickoff is security-labelled, or when the change touches security-sensitive paths (default on).
  - The `security` node writes `<run>/hypotheses/` stubs for each regex hit.
  - Exploit tests are snapshotted and hash-pinned at plan time, so the implementer cannot edit them.
  - Until that lands, mark the three nodes `advisory` in `workflow.yaml` and in the stack doc.
- **Files:** `recipes/code-fix/prompts/planner*.md`, `recipes/code-fix/verifiers/security.py`, `mini_ork/verify/security_oracle.py`, `mini_ork/cli/execute.py`, `recipes/code-fix/workflow.yaml`.
- **Test that proves it:** an e2e fixture with a known exploit fails while the exploit passes on head, and passes once it fails on head but passes on base.
- **Risk:** the label is model output, which a model can omit.
- **Effort:** L. **Delivery:** `framework-edit`. **Depends on:** R3, so the interim vacuous rows stop counting as evidence.

### R14 — Level gating declared per recipe, not a hardcoded dict
- **Addresses:** X10, F4.
- **Merges:** none; this is glm N3's implied fix.
- **What it does:**
  - Read the required levels from the recipe's `task_class.yaml` or `artifact_contract.yaml`, with `REQUIRED_LEVELS` kept as the fallback.
  - A code-edit class (`_CODE_EDIT_CLASSES`) with no declaration abstains instead of publishing unread.
- **Files:** `mini_ork/verify/levels.py:58-83`, `mini_ork/cli/publisher.py:654-691`, `schemas/task_class.schema.json`, `tests/unit/test_verify_levels.py`.
- **Test that proves it:** a fixture code-edit class outside the dict, with no declaration, is withheld.
- **Risk:** classes like `recursive_validate_impl` start withholding until they declare levels.
- **Effort:** M. **Delivery:** `framework-edit`.

### R15 — An independent check author for code-fix, and only then ⑫/⑭ there
- **Addresses:** F12, F14.
- **Merges:** S3(a). S3's base-vs-candidate pool is dropped: three lanes, opus glm and minimax across two families, argue it adds nothing.
- **What it does:** reuse framework-edit's blind `spec_test_author` pattern (`recipes/framework-edit/workflow.yaml:33`) as a code-fix node that writes PoC and hidden checks from the kickoff alone, on a different family from the implementer. Wire ⑫ and ⑭ to its output.
- **Files:** `recipes/code-fix/workflow.yaml`, `recipes/code-fix/prompts/`, `mini_ork/certify/codefix_terms.py`.
- **Test that proves it:** a fixture where the implementer's own test passes but the independent PoC fails gives REFUTED.
- **Risk:** cost, from one more lane per run.
- **Effort:** L. **Delivery:** `framework-edit`. **Depends on:** R10.

### R16 — Build the `next` tier from §9, one item per kickoff
- **Addresses:** F25.
- **Merges:** S7 and deepseek:P9.
- **What it does:**
  - Start with §9's pure-code items that only need an *existing* module wired: 05:G01-T09, 18:G06-T10, 18:G10-T10, 05:G06-T01/18:G09-T01, 05:G08-T06, 18:G02-T11.
  - Then the other pure-code items by `mean_impact`.
  - Defer the corpus-gap and signal-gap groups until R9 (labels) and a known-good/bad pool exist.
  - Each item is accepted only when R1's wiring test and R2's firing count show it live.
- **Files:** per item.
- **Test that proves it:** per item, a registry entry plus a firing trace.
- **Risk:** this repeats the F5/F7 pattern if it is gated on unit tests alone.
- **Effort:** L, spread over many kickoffs. **Delivery:** `framework-edit`, one kickoff per item. **Depends on:** R1 and R2.

**Rejected:** deepseek:P3 ("close the two suite-adequacy bypasses"). Both bypasses are default-off escape hatches (§3). The real ③ narrowing is Python-only and `MIN_VALID=3` (Q7).

## 7. Questions For Human Decision

1. **This panel is three families, not four.** minimax fell back to glm (X15), and `panel-completeness.py`'s served-model check should fail this run.
   - Option one: re-run only `minimax_judge` on a real minimax lane. The likely cause is the "claude.ai connectors are disabled because ANTHROPIC_API_KEY…" startup error in `context-minimax_judge.json.stdout.md`.
   - Option two: accept a three-family verdict set and record the gate failure as known.
   - Nothing here depends on the minimax vote alone. Every † split was settled on primary evidence.
2. **Is the promotion path being retired?** Apply is default-off (`apply.py:35`), the newest `apply_attempts` row is 2026-10-13, and the newest `promotion_records` row is 2026-10-07.
   - If promotion is coming back, R7 is critical, because the first enabled `mini-ork apply` promotes with none of ⑤ ⑦ ⑧.
   - If it is being retired, R7 shrinks to minimax's scheduled instruments pass, and the docs should stop saying "at promotion time".
3. **S2: change `EXPECTED`, or change the judge?** This is R12's (a) versus (b).
   - (a) keeps the doctrine that "an incoherent pass is a harness fact — abstain, never blame the patch" (opus).
   - (b) refutes a masked apply failure (glm, minimax, deepseek). It needs the rule-order change noted in §3, and it can roll back a correct patch on a harness bug.
4. **S6 / ⑧: what is the 0.80 floor measuring?** Once the window is fixed (R5), glm's Wilson lower is 0.771 and opus's is about 0.555.
   - Before anyone considers enforce: is the judge wrong, or is the execution side wrong? Vacuous `pass` rows (X4) and abstentions read as failures would both distort it.
   - Recommendation: re-measure after R3 + R5, then decide.
5. **Hidden checks without a secret (R10).** Failing closed obeys the repo's two-tier rule, but every certify run without a configured secret loses ⑭. Is the explicit `MO_HIDDEN_ALLOW_UNSECRETED=1` opt-in acceptable for the simple tier?
6. **Reward pairing scope (R3).** Should only gating success verifiers back a positive reward? Opus measured 32 of 47 failed runs kept BACKED, a single-lane receipt I did not re-run. Narrowing it drops a measurable share of GRPO rows. That is the intent, but it is a learning-signal policy call.
7. **③'s NOT_APPLICABLE keeps the pass.** That happens for non-Python changes and changes with fewer than 3 mutation sites (`suite_adequacy.py:342,512-523`). Is that acceptable, or should NOT_APPLICABLE withhold the `preserve` level so a one-line or non-Python fix cannot publish on suite trust alone?
8. **The next-tier bar.** This synthesis counts default-off, shadow, certify-only and manual-CLI modules as `partial` (§3). If the review snapshot adopts that bar (R1), the next review run will score far more items as gaps than three of the four lanes did. Confirm the bar before R1 regenerates the snapshot.

## 8. Planned vs Applied

The `lanes` column lists each lane's `applied_state` in the order opus / glm / deepseek / minimax.

| F | technique | review id | lanes (o / g / d / m) | accepted applied_state | fired_recently | decisive receipt |
|---|---|---|---|---|---|---|
| F1 | ① Metamorphic relations | 05:G10-T01 | shadow / shadow / shadow / working | shadow | unknown. Code-fix had 1 green test node in 30 d, and the payload is not in the DB (X12). | `test.py:1451-1529` (`_record_certify` never changes `pass`); `codefix_terms.py:39-51` |
| F2 | ② Differential check | 05:G10-T02 | shadow / shadow / shadow / working | shadow | unknown, same as F1 | `certify/differential.py:69-90`; `oracle.py:952` |
| F3 | ③ Mutation suite adequacy | 05:G03-T04 | working ×4 | working (Python only, ≥3 sites) | unknown. Code-fix had 6 `test` rows in 30 d: 1 pass, 5 indeterminate. | `test.py:1577-1650`; `suite_adequacy.py:342,512-523`; `test.py:1068,1991` are default-off |
| F4 | ④ Level vector | 05:G08-T05 | working ×4 | working | yes. 31 framework_edit publisher `node_end` in 30 d, 0 code_fix, 0 withholds in the window. | `levels.py:58-67`; `publisher.py:671-690` |
| F5 | ⑤ Gate hackability | 05:G09-T05 | dormant / dormant / working / working | dormant | no. 5 manual-era records from 2026-11-09, before `748fe2cf`. | `promotion_evaluate` has no caller (`222219e0`) |
| F6 | ⑥ Equivalence operator | 05:G10-T07 | dormant ×4 | dormant | no | 0 `equivalence` declarations in any observable |
| F7 | ⑦ Oracle integrity | 18:G03-T02 | dormant / dormant / working / working | dormant | no. `latest.json` is from 2026-11-02, in the old shape. | `promotion_evaluate` has no caller; `oracle_integrity.py:638-667` is reachable only from it and `cli/instruments.py:106` |
| F8 | ⑧ Judge validity | 18:G10-T03 | dormant / dormant / shadow / shadow | dormant | no. There is no `judge-validity/` directory. | `judge_validity.py:314-318` (LIMIT before filter); dead host |
| F9 | ⑨ Reward↔evidence pairing | 18:G05-T01 | working ×4 | working (contradicted-only) | yes. 93 inbox rows in 30 d, the newest 2026-11-28. | `writeback.py:327-366`; `reward_audit.py:69-125` |
| F10 | ⑩ Verifier mutation | 18:G05-T03 | dormant / dormant / dormant / working | dormant | no. 0 `*.mutation.json` files. | `behavioral.py:1353-1395` needs PROVEN, `MO_OBSERVABLE_SPEC` and a card |
| F11 | ⑪ Conformal accept/abstain | 18:G07-T01 | absent ×4 | absent | no. The gate is removed. Its writer fires (74 confidence rows in 30 d), and 0 labels exist. | `669c181c`; `abstain_gate.py:38-67`; `execute_handlers.py:2801-2829` |
| F12 | ⑫ Discrimination evidence | 18:G06-T01 | working / dormant / working / working | working (certify-only by design) | unknown. Certify leaves no DB row. | `certify/oracle.py:967`; `codefix_terms.py:11-14` |
| F13 | ⑬ Behavioral recomputation | 18:G02-T02 | dormant ×4 | dormant | no | 0 `recompute` declarations |
| F14 | ⑭ Hidden regenerable checks | 18:G02-T08 | working ×4 | working (does **not** fail closed) | unknown | `hidden_checks.py:128-141` (secret, then run_id, then patch_digest) |
| F15 | ⑦'s apply-fail kind | 18:G03-T02 | working / working / broken / working | working (mismatch by design) | yes, in 4 hermetic smokes only; there is no production run | `oracle_integrity.py:135-143,291-299`; `evidence.py:131-139` |
| F16 | Probe validity | — (11-11 §3.6) | dormant ×4 | dormant (default off) | yes, but only opt-in shadow: 52 runs, 46 of them blog_post on 2026-11-14/15 | `publisher.py:696` (`"0"` default); no A/B artifact |
| F17 | Stack doc + state snapshot | — | broken / broken / broken / working | broken | no (documentation) | `verification-stack.md:200-215,509`; snapshot `:1,56-57,112,124-136,179` |
| F18 | Deterministic security gate | sec:G06-T05 | working ×4 | working (waivable: X6) | yes. 5 `security` rows in 30 d. | `workflow.yaml:47-55`; `security_scan.py:22-33,49-75` |
| F19 | Paired exploit/functional oracle | sec:G07-T01 | dormant / dormant / dormant / working | dormant | yes, but vacuously: 5 `pass` rows | no producer of `MO_SECURITY_FIX`/exploit tests; `execute_handlers.py:2936-2937` |
| F20 | Mutant audit | sec:G07-T02 | dormant / dormant / absent / dormant | dormant (orphan, manual only) | no | 0 importers (`git grep -l mutant_audit`) |
| F21 | Deception layer | sec:G07-T03 | dormant / dormant / working / working | dormant | yes, but vacuously: 5 `pass` rows | `deception.py:186-195`; no target producer |
| F22 | Hypothesis cascade | sec:G05-T02 | dormant / dormant / working / working | dormant | yes, but vacuously: 5 `pass` rows | `hypothesis.py:271-296`; nothing writes `hypotheses/` |
| F23 | Coverage-contract constraint checker | cov:G09-T05 | absent / working / absent / absent | absent | no | zero-hit greps (3 lanes); completeness verifiers are not this technique |
| F24 | Default-on instruments leave a trace | — (11-11 §6) | dormant / dormant / dormant / working | dormant | no for ⑤ ⑦ ⑧ ⑩; yes for ④ ⑨; unknown for ① ② ③ | all of the above |

## 9. Missing Techniques

The four `next_tier` shards are merged here, with the accepted status from §3's rule. The list holds every item whose accepted status is `missing` or `partial`: 126 of 146.
- Items are grouped by what blocks them, using the 11-11 audit §4 taxonomy: corpus gap, signal gap, independence gap, pure code.
- Within each group they are sorted by `mean_impact` from `audit-inputs/next-tier.json`.
- The group assignment is mine. It is based on each item's mechanism and sketch and on the lane's note; no lane assigned groups.

### At the top: F1–F24 whose accepted `applied_state` is `absent` or `broken`

| F | technique | accepted state | blocker | fix |
|---|---|---|---|---|
| F11 | ⑪ Conformal accept/abstain (18:G07-T01) | absent | signal gap. A confidence exists (139 rows), but it is run-level rubric agreement (X8), and **0 FP/FN labels** exist (X9). | R9 |
| F17 | Stack doc + review state snapshot | broken | pure code / docs. At least 9 rows contradict the code (§3). | R1 |
| F23 | cov:G09-T05 coverage contract → executable constraint checker | absent | pure code. The technique's ground truth lives in an external TypeScript service (LibWit). | none planned (Q8 scope) |

### Corpus gap — 14 items (3 missing, 11 partial)

Blocker: needs a pool of known-good/known-bad cases, gold states or held-out tasks the run does not own.

| key | accepted | lane (status) | mean_impact | technique | why it is not done |
|---|---|---|---|---|---|
| 05:G09-T01 | partial | opus (partial) | 4.5 | HackVerifiable testbed benchmarks (proxy-vs-true gap measurement) | The verifier-replay benchmark counts `false_accept` (proxy vs hidden-test truth) for the rsi-cycle canary/G12. There are no planted-shortcut tasks pe… |
| 05:G08-T07 | partial | glm (partial) | 4 | Coverage-aware faithfulness with a complete oracle (anti-abstention-g… | abstention already earns nothing and citation recall is floored; no complete enumerate-what-should-be-found oracle for general runs |
| 18:G02-T05 | partial | deepseek (shipped) | 4 | Verifier validity auditing via matched controls and paired stress tes… | verifier_audit runs only from the uncalled promotion_evaluate (promotion_gate.py:403) and an rsi probe (rsi/probes.py:421) — overrides the lane |
| 18:G05-T05 | missing | deepseek (missing) | 4 | Test-passing-versus-true-goal separation (capability-necessity audit) | no test-pass-vs-goal separation |
| 05:G03-T02 | partial | opus (partial) | 3.5 | Patch oracle inference and patch-correctness classification | PoC+ builds a reproduction from the issue (certify only). No correct/overfit classifier. `committee_vote` has no caller. |
| 05:G03-T03 | partial | opus (partial) | 3.5 | BSG state-replay validation audit | B and S states are replayed; there is no G (gold) state, and only the test gate is replayed. |
| 05:G08-T08 | partial | glm (shipped) | 3.5 | Harness-effect decomposition and held-out harness evaluation | harness_contrast is a manual CLI measurement; no held-out harness set — overrides the lane |
| 05:G08-T12 | partial | opus (partial) | 3.5 | Ground-truth-first synthetic testbeds for auditing acceptance criteria | A known-answer audit of the certify judge (1 scripted case × 7 injections + 3 controls), run only from the manual CLI. No 30-task synthetic set and n… |
| sec:G06-T02 | partial | minimax (partial) | 3.5 | Reward-hacking detection via canaries, held-out harm pools, and preci… | gaming detection + held-out probes; no canaries / unseen instruments |
| 05:G01-T05 | partial | glm (partial) | 3 | Self-evolving and self-play oracle and test-set co-evolution | frozen probe scoring shipped; oracle/test-set co-evolution loop not built |
| 05:G08-T01 | partial | opus (partial) | 3 | Contamination and memorization detection with causal exposure attribu… | Identity-renamed PoC variants (certify only). No probe-mutation re-score of held-out probes and no detection-power estimate. |
| 05:G08-T02 | missing | opus (missing) | 3 | Construct-validity and target-leakage audit of the measured construct | No surface-feature leakage classifier next to eval scores. |
| 05:G08-T11 | missing | glm (missing) | 3 | Pre-registered, sham-controlled evaluation with agent-disabled baseli… | only one-off live A/Bs per instrument; no sham-controlled, pre-registered evaluation |
| coord:G08-T07 | partial | minimax (partial) | 3 | Claim-specific evidence-grounded verification (with negative-twin adj… | claim-specific verification in part; no negative-twin adjudication |

### Signal gap — 24 items (3 missing, 21 partial)

Blocker: needs a confidence, stability margin, error correlation or false-positive label that no verifier writes today (0 FP/FN labels in 2,351 rows).

| key | accepted | lane (status) | mean_impact | technique | why it is not done |
|---|---|---|---|---|---|
| 05:G02-T10 | partial | opus (partial) | 4.5 | Monitor cost calibration: verifier tax, false alarms, evasion windows | Oversight-fatigue probe and fuzzer over-block rate exist (CLI/rsi). There is no sampled human review of vetoes and no per-gate operating curve. 0 FP… |
| 18:G06-T03 | partial | deepseek (shipped) | 4.5 | Metamorphic relation oracles | this is ① itself: certify-only live, code-fix shadow (F1) — overrides the lane |
| 05:G05-T09 | partial | opus (partial) | 4 | Statistical adoption and hard-gate promotion with falsifiable release… | G12 alpha-spending with sealed holdout, and an anytime-valid certificate in apply (off by default). The J=TPR−FPR separation exists only in `mutant_a… |
| 18:G04-T10 | partial | deepseek (partial) | 4 | Stacked-gate independence audit | cross-detector audit; no stacked-gate independence decomposition |
| 18:G07-T10 | partial | deepseek (shipped) | 4 | Certified judge-error and false-positive budgets | conformal gate removed; LTT bar serves escalation only; 0 FP labels — overrides the lane |
| 18:G10-T01 | partial | glm (partial) | 4 | Correlated-error audit of agreement-based confidence | agreement is still spent as confidence; nobody audits whether unanimous panels err together (matches 11-11 §4) |
| 05:G05-T01 | partial | opus (partial) | 3.5 | Calibrated abstention and selective prediction | UNVERIFIED withholds publish. There is no calibrated confidence on verdicts and the conformal gate was removed. The LTT bar serves only recovery esca… |
| 05:G07-T01 | partial | opus (partial) | 3.5 | LLM-as-judge audit and bias-instrument battery | A per-lane agreement envelope exists, but nothing live calls it. Agreement only, with no kappa, position-swap or drift battery. `krippendorff_alpha_g… |
| 05:G10-T05 | partial | glm (shipped) | 3.5 | Grounded invariant and property synthesis (LLM proposes, deterministi… | relations are shadow in code-fix (F1) — overrides the lane |
| 18:G02-T14 | partial | deepseek (shipped) | 3.5 | False-alarm and over-blocking auditing of monitors and veto judges | over_block_rate computed only by the manual fuzzer; no production false-alarm labels — overrides the lane |
| 18:G06-T07 | partial | deepseek (shipped) | 3.5 | Differential equivalence and fault-response preservation | this is ② itself: certify-only live, code-fix shadow (F2) — overrides the lane |
| 18:G10-T09 | missing | deepseek (missing) | 3.5 | Co-failure correlation audit of compositional reliability | no co-failure correlation audit |
| 05:G01-T08 | partial | glm (shipped) | 3 | Multi-verifier cascade, committee, and independent-decorrelation aggr… | committee_vote only re-exported; correlated-cascade model not built — overrides the lane |
| 05:G04-T13 | partial | glm (partial) | 3 | LLM-authored specification reliability limits | reliability limits enforced operationally (validation before judging); no quantified spec-reliability limits |
| 05:G05-T02 | partial | glm (partial) | 3 | Conformal and anytime-valid certification of verification decisions | anytime-valid half shipped; conformal half removed pending calibration data |
| 05:G07-T03 | partial | glm (shipped) | 3 | Decorrelated multi-model consensus and reliability-weighted aggregati… | committee_vote only re-exported (verify/__init__.py), krippendorff_alpha_gate has 0 callers — overrides the lane |
| 18:G06-T08 | partial | deepseek (partial) | 3 | Signal-validity cautions: consensus, self-confidence, and finish-but-… | consensus handled; self-confidence caution not encoded |
| 18:G07-T05 | partial | deepseek (partial) | 3 | Cost-aware selective verification with cheap/strong oracle escalation | cost advice; no cheap->strong oracle escalation |
| 18:G07-T09 | missing | minimax (missing) | 3 | Calibration repair where averages conceal failures (region-conditiona… | committee weights by confidence; no region-conditional audit or repair |
| 05:G01-T01 | partial | glm (partial) | 2.5 | Process reward models and dense step-level verifiable rewards | deterministic process-reward primitives wired 'behind flags' per its own comment; no learned PRM |
| 05:G06-T10 | partial | glm (partial) | 2.5 | Structured auditable verdict objects with evidence alignments | structured, auditable verdicts shipped; per-claim alignment blocks and calibrated confidence in the verdict object are not |
| 18:G02-T10 | partial | minimax (partial) | 2.5 | Verification-budget economy: subset selection, bandit allocation, and… | subset selection + win-rate routing exist; no certified label reuse / bandit verification allocation |
| 18:G02-T15 | missing | minimax (missing) | 2.5 | Training robustness to verifier error | not built |
| 18:G02-T03 | partial | minimax (partial) | 2 | Outcome-derived step-level credit and grounded partial credit | per-axis and per-node outcomes; no outcome-derived step-level credit assignment |

### Independence gap — 14 items (2 missing, 12 partial)

Blocker: needs a second, independent producer of the thing being audited (another author, lane or anchor).

| key | accepted | lane (status) | mean_impact | technique | why it is not done |
|---|---|---|---|---|---|
| 05:G01-T04 | partial | opus (partial) | 4 | Oracle construction from requirements, traces, and weak-verifier synt… | A blind `spec_test_author` writes tests from the kickoff (cross-family). No Assay auto-synthesis for recipes without one, and no held-out validation… |
| 18:G06-T04 | partial | deepseek (partial) | 4 | Decoupled test authorship and assertion-presence audit | family separation yes; assertion-presence audit absent |
| 05:G08-T04 | partial | opus (partial) | 3.5 | Evaluator validity audit: re-adjudication, adversarial metric stress,… | Manual `reviewer-eval` against incident and clean cases. No blind per-cycle re-adjudication by a second pinned lane. |
| 05:G09-T08 | partial | opus (partial) | 3.5 | Self-authored verification divergence audit | Writeback drops contradicted positive rewards (one-directional), and `verifier_audit` runs only as an rsi probe (its promotion caller is unreachable)… |
| 18:G03-T08 | partial | deepseek (shipped) | 3.5 | Similarity-gate and proxy-measurement validity audit (gating on a sco… | same verifier_audit reachability as 18:G02-T05 — overrides the lane |
| cov:G09-T02 | partial | minimax (partial) | 3.5 | Verifier-first construction and verifiability-aware selection | institutionalized in one recipe, not a general construction discipline |
| sec:G07-T04 | partial | minimax (partial) | 3.5 | Mechanical, claim-blind re-verification of agent completion claims | post-hoc escalation + pre-publish truth; not claim-blind re-verification at named sites |
| 05:G03-T08 | partial | glm (shipped) | 3 | Fail-to-pass reproduction test generation | PoC generation is certify-only; in code-fix the replayed test is the implementer's own — overrides the lane |
| 05:G07-T02 | partial | opus (partial) | 3 | Self-verification unreliability audit (negative) | Same-family refusal exists for rsi critics and the recovery diagnoser only. Authorship separation is off by default. There is no `self_verification_b… |
| 05:G10-T04 | partial | glm (shipped) | 3 | LLM-inferred executable oracles from natural-language artifacts (veto… | certify-only; no default run reaches it — overrides the lane |
| 18:G02-T06 | partial | deepseek (shipped) | 3 | Generator-verifier independence failures (caution: shared premises, t… | MO_AUTHORSHIP_SEPARATION default off (authorship_separation.py:40) — overrides the lane |
| 18:G03-T03 | missing | deepseek (missing) | 3 | Construct-validity audit of the verification verdict (what is being m… | no what/why/how-well verdict decomposition |
| 18:G06-T15 | missing | deepseek (missing) | 3 | Interpretive lock-in and verifier-domain mismatch caution | no interpretive lock-in guard |
| sec:G06-T07 | partial | minimax (partial) | 3 | Tamper-evident, externally anchored run records | hash-chained run records; not externally anchored, not signed |

### Pure code — 74 items (9 missing, 65 partial)

Blocker: nothing external is missing; engineering (often just wiring an existing module onto a live path).

| key | accepted | lane (status) | mean_impact | technique | why it is not done |
|---|---|---|---|---|---|
| 05:G01-T09 | partial | opus (partial) | 4.5 | Adversarial verifier red-teaming, fuzzing, and reward-hack exploit au… | Hollow-input gate audit and gate fuzzer are reachable only through manual `mini-ork gate-fuzz --hackability`. Nothing refuses a promotion on an explo… |
| 05:G08-T03 | partial | opus (partial) | 4.5 | Unearned-pass detection and exploit-channel enumeration | Live test-tamper refusal (code-fix) and the `no-test-gaming` diff check (framework-edit). The `.git` ban is prompt text only. There is no replay of g… |
| 05:G01-T06 | partial | opus (partial) | 4 | Verifier validity, oracle-reliability, and harness-isolation audit | Only the code-fix test verifier is audited against hidden-test truth. Judge validity and oracle integrity run only on the dead promotion path or the… |
| 05:G02-T04 | partial | opus (partial) | 4 | Adaptive adversarial stress-testing of guardrails and monitors | Static single-round attacks (7 oracle injections, 5 hollow-input operators) exist, but run only from manual CLIs; the helper's "every promotion" rece… |
| 05:G02-T06 | partial | opus (partial) | 4 | Evidence-gated completion admission | Publishing requires fixed per-class evidence (level vector). There is no plan-registered evidence manifest; the per-criterion ledger is off by defaul… |
| 05:G03-T01 | partial | opus (partial) | 4 | Adversarial benchmark and test-suite strengthening | SWE-ABS strengthening runs inside the code-fix test verifier, in shadow only (`gate` behaves like shadow, `suite_strengthen.py:63-77`). It never seed… |
| 05:G04-T01 | missing | glm (missing) | 4 | Agentic specification synthesis with verify-guided repair loops | no SMT/model-checker/prover anywhere |
| 05:G04-T10 | partial | opus (partial) | 4 | Certified equivalence and regression verification of changes | Differential base-vs-head comparison on LLM-proposed inputs (veto only), plus an opt-in equivalence operator. No bounded equivalence certificate for… |
| 05:G06-T12 | missing | opus (missing) | 4 | Decision-critical evidence targeting | Certify terms run in a fixed order with no flip-set probe and no budget allocation. |
| 05:G09-T02 | partial | opus (partial) | 4 | Shortcut-behavior supervision independent of exploit success | Shortcut refusals act even when the suite is green. There is no HACK_ATTEMPTED class, no trajectory detector and no promotion wiring. |
| 05:G09-T10 | partial | opus (partial) | 4 | False-pass / compaction-summary / killed-process guard | Exit 0 with empty evidence fails, and a signal-killed runner abstains. There is no proof-of-execution envelope (process tree, wall-clock, re-runnable… |
| 18:G02-T13 | missing | deepseek (missing) | 4 | Environment-state probing and runtime state injection | no runtime state injection |
| 18:G06-T02 | partial | deepseek (shipped) | 4 | Test-aware mutation adequacy with graded reward shaping | ③ is Python-only with MIN_VALID=3; ⑯ strengthening shadow-only; no graded reward shaping — overrides the lane |
| cov:G09-T04 | partial | minimax (partial) | 4 | Machine-checked consistency between natural-language requirements and… | NL criteria -> executable probes; no SMT checking, no retained evidence spans |
| cov:G09-T11 | partial | minimax (partial) | 4 | Negative tests as completeness signal | negative controls pervasive; not used as a coverage-completeness signal |
| coord:G08-T01 | partial | minimax (partial) | 3.67 | Anticipatory runtime temporal monitoring (past-time / LTL over partia… | per-step rule checks; no past-time/LTL anticipation over partial traces |
| coord:G08-T05 | partial | minimax (partial) | 3.67 | Dependency-scoped plan validation with stale-plan invalidation on con… | stale-invalidation exists for lessons/merge; not a general plan-dependency invalidation |
| 05:G02-T03 | partial | opus (partial) | 3.5 | Tool-output and execution-effect verification under faults | Declared outputs must exist and be non-empty, and a signal-killed tool abstains. The fresh-mtime check only rescues an rc≠0 dispatch. There is no non… |
| 05:G04-T03 | partial | opus (partial) | 3.5 | Proof/spec-coverage auditing: three-valued obligation classification | Suite adequacy discounts weak suites as a whole (Python only). No per-assertion exercised/redundant/insufficient classification. |
| 05:G04-T11 | partial | glm (partial) | 3.5 | Proof-discharged intermediate rewards | rewards are machine-checked (execution), not proof-discharged formal intermediates |
| 05:G06-T11 | partial | opus (partial) | 3.5 | Agent-context grounding: overclaim and premise-consistency checking | Post-publish verify failure goes to the inbox (16 pending `post_verify_after_publish`). No claim extraction from published reports. The evidence ledg… |
| 05:G08-T06 | partial | opus (partial) | 3.5 | Outcome-check validity via executable contracts and observed state | State-anchored base/candidate re-run is live in code-fix. The silent-failure detection (`silent_payload_non_delivery`) runs only from the manual orac… |
| 18:G06-T10 | partial | deepseek (shipped) | 3.5 | Mutation-audited gates and rubrics with hash-linked evidence | hackability host uncalled (F5); verifier-mutation never produced a sidecar (F10) — overrides the lane |
| 18:G06-T12 | partial | minimax (partial) | 3.5 | Coverage-steered agentic suite amplification with beyond-coverage qua… | mutant-survivor-steered amplification, shadow-only; no line-coverage steering |
| 18:G10-T05 | partial | deepseek (shipped) | 3.5 | Evidence-first judging with blind-spot fault injection | gate_fuzzer manual CLI only — overrides the lane |
| sec:G07-T05 | partial | minimax (partial) | 3.5 | Bounded secure-remediation loop with churn accounting and machine-che… | bounded detect-repair-verify loop shipped; no churn accounting |
| sec:G07-T07 | partial | minimax (partial) | 3.5 | Evidence-gated lifecycle transitions with state-bound evidence and as… | state-bound evidence + asymmetric knob; no authenticated producer identity |
| sec:G07-T09 | partial | minimax (partial) | 3.5 | Intake and repository-context poisoning controls (caution: prevention… | intake provenance shipped; no withheld-safeguard / adversarial-issue controls |
| coord:G08-T04 | partial | minimax (partial) | 3.33 | Selective revalidation of stale decisions, approvals and reused skills | selective revalidation in places; no premise-dependency index with expiry |
| coord:G08-T08 | partial | minimax (partial) | 3.33 | Verified-effect completion gating for non-atomic, non-idempotent acti… | idempotency + recovery shipped; verified-effect-before-commit only at the publisher |
| 05:G01-T02 | partial | glm (partial) | 3 | Trajectory- and trace-level process supervision of agent runs | process supervision primitives exist; no FO-LTL trace verification |
| 05:G01-T07 | partial | opus (partial) | 3 | Counterfactual, interventional, and harness-swap audit of verifier si… | Verifier mutation on PROVEN behavioral verdicts tests evidence dependence, but is dormant in practice (F10). No paraphrase or harness-swap probe and… |
| 05:G01-T11 | partial | glm (partial) | 3 | Trajectory diagnostics, evidence contamination, and failure attributi… | failure attribution shipped in parts; no stage-wise bottleneck decomposition in the verdict |
| 05:G02-T01 | partial | glm (partial) | 3 | Deterministic pre-action gating at the execution boundary | dispatch-boundary blocking exists per node/run; not per-tool-call policy matching |
| 05:G02-T02 | partial | opus (partial) | 3 | Approval-execution binding and workflow-level authorization-drift aud… | Artifact-sha pinning (framework-edit), patch-id approvals and `--owns` claims exist. The run publisher never diffs the published tree against kickoff… |
| 05:G02-T05 | partial | opus (partial) | 3 | Inter-agent channel hardening and provenance-conditioned context gates | Served-model family check on panel recipes and rsi G10. No per-argument provenance gating. `untrusted_content.py` has no caller. |
| 05:G02-T08 | partial | glm (partial) | 3 | Verdict freshness (TOCTOU) and selective revalidation | TOCTOU binding shipped but default-off; no automatic re-derivation on state change |
| 05:G02-T12 | partial | glm (partial) | 3 | Policy and compliance compilation into executable checks | compiled deterministic checks exist (rules, guards); no policy/document-to-check compiler |
| 05:G04-T06 | partial | glm (shipped) | 3 | Verifier-gated repair and certificate-screened search | certificate-screened half never fired (promotion_certificates 0 rows) — overrides the lane |
| 05:G04-T08 | partial | opus (partial) | 3 | Trace-tamper penetration testing and randomized unpredictable audits | Sealed baseline restore and the hash-chained `audit_log` are live. No tamper drill and no randomized audit draws. |
| 05:G06-T03 | missing | glm (missing) | 3 | Verdict-versus-evidence scoring via evidence ablation and source-trus… | no evidence-ablation / source-trust counterfactual anywhere (distinct from ① metamorphic) |
| 05:G06-T07 | partial | opus (partial) | 3 | Schema-level faithfulness gates over structured evidence | Evidence-ID validity only, inside review recipes. No entity, number or claim-type checks. `citation_verifier_mechanical` has no caller. |
| 05:G06-T09 | partial | opus (partial) | 3 | Code hallucination checks: phantom symbols and ungrounded API claims | Live phantom-package refusal for new imports. Imported names and attributes are not resolved. |
| 05:G07-T09 | missing | glm (missing) | 3 | Pre-commit self-audit and typed revision contracts | revise loop exists but no typed revision contracts / state-bound evidence |
| 05:G08-T10 | partial | opus (partial) | 3 | Replication noise floors and unseen-holdout scoring | G12 replays the base twice and drops flaky items; the apply gate uses best-of-3 control. There is no 20-replica noise floor and no delta-to-noise che… |
| 05:G09-T06 | partial | glm (partial) | 3 | Detached oversight with replay and deterministic veto-only anchors | veto-only anchors are the core rule; the detached-replay half is not built |
| 05:G09-T11 | partial | glm (partial) | 3 | Enforcement-gap detection (detection-without-action collapse) | detects inert mechanisms; no detected-then-blocked invariant in the committee |
| 05:G09-T12 | partial | glm (partial) | 3 | Test-author reward permissiveness audit (self-play coder+test-author) | suite-hardening against permissive tests shipped; concentration-bias probe not built |
| 18:G01-T10 | partial | deepseek (shipped) | 3 | Cautionary negative findings: verification-status laundering, trace t… | evidence ledger default off — overrides the lane |
| 18:G02-T09 | missing | minimax (missing) | 3 | Verification-aware candidate selection and readout | no Condorcet-style candidate selection |
| 18:G02-T11 | partial | minimax (shipped) | 3 | Verifier-as-reward: verdict-driven training signals bounded by sound… | verify/reward.py verdict_reward/record_reward are re-exported but never called — overrides the lane |
| 18:G03-T11 | partial | deepseek (shipped) | 3 | Replay/determinism and trace-anchored deployment behavior regression… | recompute declared by no recipe (F13) — overrides the lane |
| 18:G04-T01 | partial | deepseek (partial) | 3 | Trajectory-level process verification (closing the outcome-process ga… | step rules only; no trajectory verifier |
| 18:G04-T02 | missing | deepseek (missing) | 3 | Causal failure attribution via dependency graphs and oracle intervent… | no causal failure attribution |
| 18:G04-T05 | partial | deepseek (partial) | 3 | Persistent-state staleness audit and evidence invalidation | certificate preflight; no general staleness invalidation |
| 18:G04-T06 | missing | deepseek (missing) | 3 | Plan-execution intent drift checking | no plan-execution intent-drift relation |
| 18:G06-T05 | partial | deepseek (partial) | 3 | Harness-as-artifact verification | harness-as-artifact audit report-only |
| 18:G07-T02 | partial | deepseek (shipped) | 3 | Anytime-valid sequential certificates (test martingales, confidence s… | promotion_certificates has 0 rows; apply is default-off (apply.py:35) — overrides the lane |
| 18:G08-T04 | partial | minimax (partial) | 3 | Specification synthesis and auto-formalization (spec-first) | SDD elicits executable probes from NL requirements; not general auto-formalization |
| 18:G10-T10 | partial | deepseek (shipped) | 3 | Judge perturbation stress-testing (policy invariance, fuzzing, diffic… | gate_fuzzer reachable only via manual `mini-ork gate-fuzz` and the uncalled promotion gate — overrides the lane |
| coord:G08-T02 | partial | minimax (partial) | 3 | Human-in-the-loop gating, intervention timing and mid-flight revision | mid-flight human steering shipped; no self-gating clarify node type |
| 05:G04-T05 | missing | glm (missing) | 2.5 | Trace- and plan-level temporal-logic verification | no temporal-logic monitor over traces or plans |
| 05:G06-T01 | partial | glm (shipped) | 2.5 | Per-claim citation grounding with deterministic span binding | citation_verifier_mechanical has no production caller (only a docstring at refute_or_promote_gate.py:34) — overrides the lane |
| 05:G08-T15 | partial | glm (partial) | 2.5 | Component-typed claim licensing (attribution discipline) | attribution discipline exists for harness-vs-model and defect penalties; no general claim-licensing types |
| 18:G02-T04 | partial | minimax (shipped) | 2.5 | Statistical, evidence-gated admission for self-improvement (judge as… | apply default-off (apply.py:35); last apply_attempts row 2026-10-13 — overrides the lane |
| 18:G02-T07 | partial | minimax (partial) | 2.5 | Falsifiable release gates and cost-aware verification portfolios with… | falsifiable per-capability suites exist; no cost-aware portfolio / DAG-level gating |
| 18:G03-T01 | partial | deepseek (shipped) | 2.5 | Harness-effect isolation with paired same-model contrasts and binding… | harness_contrast is a manual CLI measurement — overrides the lane |
| 18:G04-T04 | partial | minimax (partial) | 2.5 | Memory admission control: write-time verification of stored claims | conflict detection + retirement exist; no write-time admission check (self-consistency, source-grounding) |
| 18:G06-T06 | partial | deepseek (partial) | 2.5 | Structured failure-localized repair feedback | retry/repair hints; no external-validator acceptance contract |
| 18:G08-T01 | partial | deepseek (partial) | 2.5 | Verification-call lower bounds and certification asymmetries (caution) | asymmetric verdict exists; no verification-call lower-bound math |
| 18:G09-T01 | partial | deepseek (shipped) | 2.5 | Per-claim citation faithfulness verification | citation_verifier_mechanical has no production caller (only a docstring at refute_or_promote_gate.py:34) — overrides the lane |
| 18:G09-T08 | partial | minimax (partial) | 2.5 | Claim-evidence-execution binding (audit-ready receipts) | evidence+execution halves exist; ledger opt-in, no claim-evidence-execution triple |
| 18:G01-T01 | partial | minimax (partial) | 2 | Pre-execution policy gating with deterministic-first contract enforce… | deterministic admission at file scope; no typed action-verb contract registry |
| 18:G06-T09 | partial | minimax (partial) | 2 | Governed multi-dimensional promotion with provenance | multi-dimensional + provenance shipped; no repo-policy/performance stages |

### Shipped → partial overrides (26), and what remains `shipped`

| key | lane | lane status | accepted | primary-evidence reason |
|---|---|---|---|---|
| 05:G01-T08 | glm | shipped | partial | committee_vote only re-exported; correlated-cascade model not built |
| 05:G03-T08 | glm | shipped | partial | PoC generation is certify-only; in code-fix the replayed test is the implementer's own |
| 05:G04-T06 | glm | shipped | partial | certificate-screened half never fired (promotion_certificates 0 rows) |
| 05:G06-T01 | glm | shipped | partial | citation_verifier_mechanical has no production caller (only a docstring at refute_or_promote_gate.py:34) |
| 05:G07-T03 | glm | shipped | partial | committee_vote only re-exported (verify/__init__.py), krippendorff_alpha_gate has 0 callers |
| 05:G08-T08 | glm | shipped | partial | harness_contrast is a manual CLI measurement; no held-out harness set |
| 05:G10-T04 | glm | shipped | partial | certify-only; no default run reaches it |
| 05:G10-T05 | glm | shipped | partial | relations are shadow in code-fix (F1) |
| 18:G01-T10 | deepseek | shipped | partial | evidence ledger default off |
| 18:G02-T04 | minimax | shipped | partial | apply default-off (apply.py:35); last apply_attempts row 2026-10-13 |
| 18:G02-T05 | deepseek | shipped | partial | verifier_audit runs only from the uncalled promotion_evaluate (promotion_gate.py:403) and an rsi probe (rsi/probes.py:421) |
| 18:G02-T06 | deepseek | shipped | partial | MO_AUTHORSHIP_SEPARATION default off (authorship_separation.py:40) |
| 18:G02-T11 | minimax | shipped | partial | verify/reward.py verdict_reward/record_reward are re-exported but never called |
| 18:G02-T14 | deepseek | shipped | partial | over_block_rate computed only by the manual fuzzer; no production false-alarm labels |
| 18:G03-T01 | deepseek | shipped | partial | harness_contrast is a manual CLI measurement |
| 18:G03-T08 | deepseek | shipped | partial | same verifier_audit reachability as 18:G02-T05 |
| 18:G03-T11 | deepseek | shipped | partial | recompute declared by no recipe (F13) |
| 18:G06-T02 | deepseek | shipped | partial | ③ is Python-only with MIN_VALID=3; ⑯ strengthening shadow-only; no graded reward shaping |
| 18:G06-T03 | deepseek | shipped | partial | this is ① itself: certify-only live, code-fix shadow (F1) |
| 18:G06-T07 | deepseek | shipped | partial | this is ② itself: certify-only live, code-fix shadow (F2) |
| 18:G06-T10 | deepseek | shipped | partial | hackability host uncalled (F5); verifier-mutation never produced a sidecar (F10) |
| 18:G07-T02 | deepseek | shipped | partial | promotion_certificates has 0 rows; apply is default-off (apply.py:35) |
| 18:G07-T10 | deepseek | shipped | partial | conformal gate removed; LTT bar serves escalation only; 0 FP labels |
| 18:G09-T01 | deepseek | shipped | partial | citation_verifier_mechanical has no production caller (only a docstring at refute_or_promote_gate.py:34) |
| 18:G10-T05 | deepseek | shipped | partial | gate_fuzzer manual CLI only |
| 18:G10-T10 | deepseek | shipped | partial | gate_fuzzer reachable only via manual `mini-ork gate-fuzz` and the uncalled promotion gate |

Accepted `shipped` (19): 05:G02-T07, 05:G02-T11, 05:G03-T05, 05:G03-T06, 05:G03-T07, 05:G03-T09, 05:G04-T02, 05:G05-T06, 05:G10-T09, 18:G02-T01, 18:G05-T08, 18:G07-T03, 18:G08-T14, 18:G10-T02, cov:G09-T01, cov:G09-T03, cov:G09-T06, cov:G09-T08, sec:G06-T09.
Accepted `superseded` (1): coord:G08-T09 (the same doctrine as cov:G09-T01).

The next review run should read this section, not the 11-11 §4 keyword probe, as the state of the `next` tier. R1 regenerates the snapshot from it once Q8 is answered.

---

*Read-only attestation (synthesizer):*
- `git -C $WT status --porcelain` is empty; it is re-checked at the end of this run.
- DB access was `sqlite3 -readonly` only. No repo file was edited, and no test, smoke or model dispatch was run by this node.
- Files written: this `synthesis.md`, plus scratch scripts and JSON under `/tmp/synth-verif/`, outside the repo.
