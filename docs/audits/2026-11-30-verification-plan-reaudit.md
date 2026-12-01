# Verification plan re-audit — after the remediation (2026-11-30)

**Run:** `verif-plan-audit-20261130-post` (`audit-judge-panel-4l`) · **Code audited at:** `origin/main` `432367ef` ·
**Previous panel:** [`2026-11-29-verification-plan-panel.md`](2026-11-29-verification-plan-panel.md)

The same 25 claims (F1–F25) and 8 fixes, unchanged, re-judged after the remediation program
(R1–R7, R9–R13, R15 and two follow-ups, merged 2026-11-30). This panel **passed its gate**: four
model families served exactly as pinned (opus `claude-opus-5-5`, glm `GLM-5.3`, deepseek
`deepseek-v4-flash`, minimax `MiniMax-M3`), with the dispatch fallback disabled so no judge could be
served by another family. Judges were told not to read the previous panel's verdicts.

## What moved

| Item | 2026-11-29 (accepted) | 2026-11-30 (accepted) | Why |
|---|---|---|---|
| ⑤ ⑦ ⑧ promotion guards | dormant — host never called | **shadow** at `mini-ork apply` | R7 moved them onto the surviving promotion path; no apply has run since 10-13, so still no trace (X1) |
| F15 ⑦'s apply-fail kind | mismatch | **working** (`wrong_kind=[]`) | R12 |
| F16 probe validity | dormant | **shadow** | live home sets `MO_PROBE_VALIDITY=shadow` |
| ⑫ ⑭ | working, certify-only | **dormant** | stricter reading: `mini-ork certify` never passes `candidates`/`poc` (X11); the code-fix slots (R15) wait for a kickoff section nobody writes (X2) |
| SEC G07-T01, G07-T03, G05-T02 | dormant | dormant | R13/R15 added producers, but no recipe or template emits their kickoff sections (X2) |
| ① ② ③ ④ ⑨, SEC G06-T05 | shadow / working | unchanged | — |
| F17 stack doc + state snapshot | broken | broken | snapshot still lists orphan modules as acting (X7); doc/registry ⑫ inconsistencies (X28) |

**Reading.** The remediation made the wiring real and the records honest. What still keeps
instruments dormant is mostly upstream of the code: nothing invokes `mini-ork apply` (Q1), and no one
authors the opt-in kickoff sections (Q3). The panel also found new defects; the security-relevant
ones are X14 (hypothesis probes inherit provider keys and the hidden-check secret) and X13
(`deception-plan.json` is not sealed).


## Follow-up fixes (2026-11-30)

The re-audit's defects that needed no operator decision, each shipped as one `framework-edit` run
and merged after a scoped green gate:

| X | Fix | Run | Commit |
|---|---|---|---|
| X14 | Hypothesis probes run under `scrubbed_test_env`: no provider keys, no `MO_HIDDEN_CHECK_SECRET`, no state pointers | `vr-x14-probe-env-20261130b` | `15016f75` |
| X13, X19 | `deception-plan.json` is sealed (`deception_plan_sha256`); a deleted or rewritten plan fails the deception verifier (`plan_tampered`) and `verify_pins`. An independent-check manifest without its seal is `seal_missing`, recorded as an error with `would_block`, and never falls back to the implementer's test | `vr-x13-seal-hardening-20261130b` | `8fa40645` |
| X10 | ⑤ and ⑧ measure and record after a flagged verifier audit; the downgrade order is unchanged | `vr-x10-guards-measure-after-flag-20261130` | `ed75f40f` |
| X7, X29 | The review snapshot lists every `orphan` registry row under "Present but not called" and describes the guards at `mini-ork apply`; the `codefix_terms` docstring names ⑫ and ⑭ | `vr-x7-snapshot-truth-20261130` | `dcf6cd29` |
| X6, X9 | One token parser (`mini_ork/verify/knobs.py`): `MO_PROBE_VALIDITY=enforce` enforces; `true` keeps ③ and ④ on; an unknown `MO_JUDGE_VALIDITY` token is `shadow`, with a one-time warning | `vr-x9-one-knob-parser-20261130` (salvaged: two pinning tests were outside the kickoff scope) | `56db346e` |

Still open: X1, X2, X3, X4, X5, X8, X11, X12, X15 to X18 and X20 to X28. X1, X2, X3, X11 and X15 wait on §7's decisions (Q1, Q3, Q2, Q8, Q4); the rest are unscheduled.


## Operator decisions on §7 (2026-11-30)

The operator accepted every recommendation:

| Q | Decision |
|---|---|
| Q1 | Do not turn on auto-apply. Add `mini-ork instruments sweep`, which runs ⑤ ⑦ ⑧ in shadow against the live DB, independent of `mini-ork apply`. |
| Q2 | The execution side passes only when **all** backing verifiers pass. A lane is admitted only if it clears 0.80 at each of the 200-, 400- and 2000-row windows. |
| Q3 | A planner node authors the opt-in sections (`## Independent check`, `## Security fix`, `- Deception target:`). It runs on a different model family from the implementer, and its output is sealed before the implementer starts. A section the human kickoff author wrote always wins. |
| Q4 | No back-fill. Rows recorded before `8ec15d6f` are excluded by one date cutoff that every consumer reads through a single shared query. |
| Q5 | Shadow evaluates every probe-validity rule. Next, analyse the existing shadow corpus. Run an A/B (n ≥ 30 runs per arm) only for rules with a non-zero would-block rate. |
| Q6 | S2 is retired. A masked apply failure is an abstention, not a refutation. |
| Q7 | cov:G09-T05 is skip. Coverage ground truth lives in the external TypeScript service. |
| Q8 | Delete the "⑫ runs in certify when given candidates" claim from the stack doc and the registry. Add `--candidates` only once a producer of candidate pools exists. |
| Q9 | A dormant-instrument warning gets a 30-day grace period, counted from the later of the instrument's registration and the install's first run. The re-audit's "fails CI" premise is wrong: the dormant check is a `mini-ork garden` warning, and there is no `instruments verify` command. |



## Decisions implemented (2026-11-30 to 12-01)

Each decision shipped as one `framework-edit` run. I reviewed each diff and merged it after a
scoped green gate.

| Q | Change | Commit |
|---|---|---|
| Q1 | `mini-ork instruments sweep`: the four promotion guards in shadow, without `apply` | `80a3bbd0` |
| Q2 | Judge validity: a run passes only when every backing verifier passes; one pair per `(lane, run)`; admitted only if it clears the floor at 200, 400 and 2000 pairs | `71203c4b` |
| Q3a | Code-fix `independent_check_author` node, on a different family from the implementer. The check is sealed at the first implementer dispatch, behind an engine-side authoring window. | `e2bf24e4` |
| Q3b | The same author writes `## Security fix` for vulnerability kickoffs. The baseline seal is now read-modify-write, so a recovery cannot erase the window or the pin seals. | `5892c34f` |
| Q4 | One shared predicate (`reward_audit.pre_vacuous_pass`) excludes the 15 pre-`8ec15d6f` vacuous-as-pass rows. A declared skip is recorded as `vacuous`. | `2068b4b7` |
| Q5 | Probe-validity shadow records every failing rule. `AB_ARTIFACT` gates the default flip. | `adba7143` |
| Q6, Q7 | Recorded only: S2 retired, cov:G09-T05 skipped | `53168a3e` |
| Q8 | ⑫ and ⑭ are `opt-in` (code-fix independent check only). The certify claim is removed from the registry and the stack doc. | `f21359d4` |
| Q9 | A dormant-instrument warning waits 30 days after the later of registration and the install's first run | `671e4e23` |

**⑧ after Q2, live (code_fix, 2026-12-01).** `false_approve` is no longer 0 by construction:

| Lane | Runs (traces) | Accuracy | Wilson lower | False approve | 200 / 400 / 2000 |
|---|---|---|---|---|---|
| glm | 207 (228) | 0.870 | 0.817 | 10.6% | fail / ok / ok |
| opus | 105 (164) | 0.829 | 0.745 | 10.5% | fail / fail / fail |

No lane is admitted. ⑧ is still in shadow, so nothing is quarantined.

**Still open.** X30 (the inert gate set) waits on an operator decision. Unscheduled: X4, X5, X8,
X12's A/B, X17, X18 and X20 to X28.

## Live measurements after the decisions (2026-11-30)

**First live sweep.** `mini-ork instruments sweep` (Q1, `80a3bbd0`) ran against the primary
`state.db` across 17 task classes plus the all-classes case. It ran in shadow, with no model
calls, and wrote `.mini-ork/instrument-sweeps/20261130T224907694206Z.json`.

| Guard | Live result |
|---|---|
| Verifier audit | ok, no flags, every class |
| ⑦ oracle integrity | pass |
| ⑧ judge validity | measured. Not admitted: lane glm has `accuracy_lower=0.790 < 0.80` (accuracy 0.882, n=76). `would_change=false` is correct, because `MO_JUDGE_VALIDITY` is itself in shadow. This is still the pre-Q2 "any backing pass" ground truth. |
| ⑤ gate hackability | **unmeasured for all 6 active gates, each `vacuous_gate`** |

**New finding X30 — the live gate set decides nothing.**
- The six active gates are `oracle-coalition`, `oracle-panel-health`, `oracle-stability`,
  `oracle-liveness`, `mutation-adversary-gate` and `step-rules-gate`.
- Each defers on every hackability trial, so ⑤ cannot score them.
- The same gates appear in every framework-edit run's verdict as
  `__gates_unmeasured__: gate(s) did not run`.
- A hackability of zero would therefore not mean the gates are safe; the gates are inert.
  Until they decide, ⑤ has nothing to measure, and promotion rests on the verifiers alone.
- Making them decide needs design work and an operator decision. It is not scheduled.

**Probe-validity shadow corpus (Q5).**
- There are 494 shadow records in `.mini-ork/runs/*/probe-validity.json`. The re-audit's "52"
  was the would-block count.
- All 52 would-blocks are `verify_vacuous`.
- Only 2 runs carried probes, and both ran on the base tree clean.
- Under the Q5 rule, `verify_vacuous` is the only rule eligible for an A/B.
- The aliased, vacuous-probe and base-green rules have no data. Almost no run produces
  probes, so this is input starvation, not evidence that those rules are safe. From
  `adba7143` on, shadow records every failing rule, so new runs fill this in.

---

## Panel synthesis — four-lane audit judge panel, verification plan re-audit (2026-11-30, post-remediation)

Panel `verif-plan-audit-20261130-post` · tree `432367ef` (`$WT`) · live DB `/Volumes/docker-ssd/ps/mini-ork/.mini-ork/state.db` (read-only).
Lanes and served models (from the sidecars): **opus** `claude-opus-5-5` (anthropic) · **glm** `glm-5.3` (zai) · **deepseek** `deepseek-v4-flash` (deepseek) · **minimax** `MiniMax-M3` (minimax).

## Method and receipts the synthesizer re-ran

I read all four reports and sidecars in full. The verdict matrix is a mechanical join on `finding_id` / `fix_id`. Where lanes split, I re-ran the deciding check myself, read-only. I did not open, list or glob any run directory other than this one, so I re-ran no run-dir count. When a lane's count came from run dirs, this document says so. Receipts I re-derived:

- **Commit dates** (`git log -1 --format=%ad`): `8ec15d6f` 2026-11-30 10:22 (vacuous recorded as vacuous). `fcb49b8b` 2026-11-30 12:09 (security-fix producer). `ed3f3b3d` 2026-11-30 13:28 (guards on `mini-ork apply`). `d13cf70a` 2026-11-30 11:35 (no rubric confidence on script verifiers). `748fe2cf` / `4e0ad522` 2026-11-25. `693dc18c` 2026-11-08. `bdd5e02b` 2026-10-27 (code-fix certify shadow).
- **SEC rows.** `security`, `security_oracle`, `deception` and `hypothesis` each have 5 `pass` rows, created 1795851184–1795860663 (2026-11-28) on `campfix-r0001-2-a1`, `r0002-1-a1` and `r0003-2-a1`. All three runs ended `failed`. `run_events` gives node durations of 1.5 s for `hypotheses` and `security_oracle`. The `git show 8ec15d6f` diff shows the recorder wrote `pass` for every exit-0 envelope before that commit. It also shows that `hypothesis.py` emitted `_pass` with zero executed probes before it.
- **code_fix `test` rows since 2026-10-31.** 1 `pass` (`campfix-r0001-2-a1`) and 5 `indeterminate`. The 167 `pass` rows in that window belong to every recipe's `test` verifier.
- **Judge validity, `judge_validity.audit()` run against the live DB** (`sqlite3.connect` forced to `mode=ro`):
  - limit 200: glm n=86, accuracy .860, lower bound .772; opus n=114, .588, .496. Both `admit=False`.
  - limit 400: glm 235, .864, .814 (admitted); opus 157, .599, .521.
  - limit 2000: glm 342 / .771; opus 197 / .529; minimax 7; deepseek 1.
  - `false_approve` is 0.0 for every lane in every window.
- **Trace tool.** `instrument_traces.py:335` parses with strict `json.loads`. `execute.py` (comment at :3082-3086, local branch `stderr=STDOUT`) merges stdout and stderr into `verifier_<stem>.json`. `test.py:1919` writes `[test] cmd:` to stderr before any payload.
- **Green path.** `test.py:1963-2010`: `_replay_applies` (`:1822-1860`) returns True for any detected pytest, jest, vitest, go or cargo runner, so the early `emit_unverified` affects only commands with no recognised runner. `_green_pass` is at `:1650-1688`.
- **⑩ producer.** `behavioral.py` `main()` calls `_produce_mutation_score` after every behavioral verdict, and that function returns early unless the verdict is PROVEN (`:1375-1395`). It writes an "unmeasured" record when no spec exists. The recompute handler is only one of five registered surfaces.
- **certify.py:355** calls `judge(issue_text, patch_text, runner=c, mr_n=..., context=ctx)`, passing neither `candidates` nor `poc`. `git grep` finds no production `judge(... candidates=...)`, and the only `poc=` caller is `oracle_integrity.py:398,460`.
- **Knob parsers:**
  - `probe_validity.py:66` is `{"1": "enforce", "shadow": "shadow"}.get(raw, "off")`, while `settings_catalogue.py:117` documents `enforce`.
  - `suite_adequacy.py:134` checks `== "1"`, but its docstring at `:21` says it is on unless `"0"`.
  - `levels.py:99` checks `== "1"`.
  - `judge_validity.py:110-116` maps an unknown token to enforce; `promotion_gate.py:269-279` maps one to shadow.
- **Live home:**
  - `config/secrets.local.sh:13` sets `MO_APPLY_ENABLED=1`, while the code default is `"0"` (`apply.py:1096,1454`). `:16` sets `MO_PROBE_VALIDITY=shadow`. `MO_HIDDEN_CHECK_SECRET` appears 0 times.
  - `gate-hackability/`: 5 files with `measured_at` 1794190749 (2026-11-09) and `evaluator_digest` None. Scores are 0.0 ×4 and 0.2 ×1.
  - `oracle-integrity/latest.json` has keys `audited_at`, `controls_failed`, `controls_ok`, `detected`, `judge`, `missed` and `pass`. It has no `decisions` and no `wrong_kind`.
  - The directories `judge-validity/`, `verifier-mutation/` and `promotion-guards/` do not exist.
- **Promotion and apply DB rows:**
  - `promotion_records` 47 rows, max `2026-10-07T15:01:fZ`; `apply_attempts` 43, max `2026-10-13T22:17:fZ`; `promotion_certificates` 0.
  - `mo_inbox_gates` `reward_evidence_divergence`: 221 rows, 106 since 2026-10-31, latest 2026-11-30 10:30:55.
  - 52 `task_runs` carry a `[shadow] would block` note, spanning 2026-09-29 to 2026-11-15.
- **Calibration columns.** 147 of 2,873 `verifier_results` rows carry a `confidence`, 78 of them since 10-31. Nearly all are on script verifiers (static-check 21, test 19, spec-tests 19, schema 19, panel-completeness 19, kickoff-contract 19, …). `is_false_positive=1` and `is_false_negative=1` are both 0. `0025_verifier_rubrics.sql:72` declares the label `NOT NULL DEFAULT 0`.
- **Reward pairing and lane router.**
  - `reward_audit.pair()` (`:156-171`) keeps an `unmeasured` positive reward.
  - `lane_router.recompute_advantages` (`mini_ork/lane_router.py:109`) reads `advantage_store.fetch_source_rows` (`mini_ork/learning/advantage_store.py:267-284`). That is raw `reward_g`, with no pairing and no validity filter. `execute.py:2545-2550` calls it right after `write_grpo_advantages`.
- **No producer for the opt-in kickoff sections.** `git grep` over `recipes`, `docs/operator` and templates, outside the code-fix verifiers, finds 0 hits for `## Security fix`, `Deception target` or `## Independent check`.
- **Publisher outcomes since 2026-10-31** (`run_events` `node_end`, publisher): framework_edit `done` 83, chapter_review `publish_abstain` 17, code_fix 0. There are 17 `levels_unverified` events, dated 2026-10-13 to 2026-10-18.
- **Read-only attestation.** `git -C $WT status --porcelain` printed nothing, both before I started and after I finished. The only files I wrote are this `synthesis.md` and a generator script under `/tmp`.

**Each lane's markdown against its own sidecar.** Parsing every `F`/`S` block, no lane's markdown verdict or severity disagrees with its JSON. Two schema gaps: the glm and minimax sidecars omit `applied_state` and `fired_recently`, which appear only in their markdown. Several lanes graded against their own evidence:

- minimax F24 is `confirmed` although its own receipts show five instruments never fired, which refutes the claim "each has fired".
- minimax F4 and F11 are `confirmed` although its own corrections contradict a stated sub-claim.
- deepseek F19, F21 and F22 are `confirmed` although its reasoning calls them starved and vacuous. Under the kickoff rule that is `partially_confirmed`.
- deepseek F20 is `partially_confirmed` although its reasoning says the score reaches no gate and no record.

## 1. Panel Verdict Matrix

Legend: C = confirmed, P = partially_confirmed, R = refuted, U = unverifiable; severities are crit/high/med/low. "Accepted" is the synthesizer's adjudicated value; where it departs from the plurality, §3 gives the receipt that decided it.

| Finding | opus | glm | deepseek | minimax | agreement | accepted |
|---|---|---|---|---|---|---|
| F1 | P · med | P · med | C · med | P · med | 3/1 | **P · med** |
| F2 | P · med | P · med | C · med | P · med | 3/1 | **P · med** |
| F3 | P · high | P · high | C · high | R · high | 2/1/1 | **P · high** |
| F4 | P · med | P · med | P · med | C · med | 3/1 | **P · med** |
| F5 | P · high | P · high | C · high | P · high | 3/1 | **P · high** |
| F6 | C · low | C · low | C · low | P · low | 3/1 | **C · low** |
| F7 | P · high | C · crit | C · crit | P · crit | 2/2 · sev split | **P · crit** |
| F8 | P · high | P · med | C · med | P · med | 3/1 · sev split | **P · med** |
| F9 | P · high | C · high | P · high | C · high | 2/2 | **P · high** |
| F10 | P · high | P · high | P · high | P · high | 4/4 | **P · high** |
| F11 | P · med | P · med | P · med | C · med | 3/1 | **P · med** |
| F12 | R · med | P · med | P · med | P · med | 3/1 | **R · med** |
| F13 | C · low | C · low | C · low | P · low | 3/1 | **C · low** |
| F14 | P · med | P · med | P · med | P · med | 4/4 | **P · med** |
| F15 | R · low | R · med | P · med | R · med | 3/1 · sev split | **R · med** |
| F16 | C · high | C · high | C · high | C · high | 4/4 | **C · high** |
| F17 | R · med | R · med | R · med | R · med | 4/4 | **R · med** |
| F18 | C · high | C · high | C · high | C · high | 4/4 | **C · high** |
| F19 | P · high | P · high | C · high | C · high | 2/2 | **P · high** |
| F20 | R · med | R · med | P · med | R · med | 3/1 | **R · med** |
| F21 | P · high | P · high | C · high | C · high | 2/2 | **P · high** |
| F22 | P · med | P · med | C · med | C · med | 2/2 | **P · med** |
| F23 | C · med | C · med | C · med | C · med | 4/4 | **C · med** |
| F24 | R · high | P · high | P · high | C · high | 2/1/1 | **R · high** |
| F25 | R · med | R · med | R · med | R · med | 4/4 | **R · med** |

| Fix (→ finding) | opus | glm | deepseek | minimax | agreement | accepted |
|---|---|---|---|---|---|---|
| S1 (→ F5) | P · med | P · high | C · low | P · high | 3/1 · sev split | **P · high** |
| S2 (→ F15) | R · med | R · med | R · high | R · med | 4/4 · sev split | **R · med** |
| S3 (→ F12) | P · low | P · med | P · med | P · med | 4/4 · sev split | **P · med** |
| S4 (→ F11) | P · med | P · med | P · med | P · med | 4/4 | **P · med** |
| S5 (→ F16) | P · med | R · high | C · low | R · high | 2/1/1 · sev split | **P · med** |
| S6 (→ F8) | R · high | R · med | P · med | R · high | 3/1 · sev split | **R · high** |
| S7 (→ F25) | P · low | R · med | P · low | P · med | 3/1 · sev split | **P · low** |
| S8 (→ F17) | P · low | R · med | C · low | C · med | 2/1/1 · sev split | **P · med** |

Accepted finding severity histogram: critical 1 · high 9 · medium 13 · low 2 (sums to 25). Accepted finding verdicts: confirmed 5 · partially_confirmed 14 · refuted 6 · unverifiable 0.

## 2. Consensus Findings

Findings where at least three judges returned `confirmed` or `partially_confirmed`, with the strongest single receipt.

- **F1 ① metamorphic relations (4/4 C+P)** — wired live in certify (`oracle.py:958`) and as a shadow slot in code-fix (`codefix_terms.py:349-359`). The shadow is record-only. Strongest receipt: minimax counted 0 `certify_terms.json` files at any status since the writer landed (`bdd5e02b`, 2026-10-27). That window holds exactly one green code_fix `test` row (`campfix-r0001-2-a1`).
- **F2 ② differential (4/4 C+P)** — same call sites as F1 and the same zero firing. Receipt: `codefix_terms.py:360-365`, plus minimax's hermetic audit output `"reason": "no admissible input suite"`.
- **F3 ③ suite adequacy (3 C+P; minimax R)** — live and enforcing on the green path. Receipt: opus's hermetic smoke with the real verifier and real pytest: a weak suite came back INADEQUATE (0.182) with `pass:false` and `status:unverified`, and a strong suite came back ADEQUATE 11/11.
- **F4 ④ level vector (4/4 C+P)** — default on. Strongest receipt: `levels.py:58`, where `REQUIRED_LEVELS` covers **three** classes (code_fix, verified_artifact, framework_edit). All four lanes agree the "code_fix only" sub-claim is false.
- **F5 ⑤ hackability producer (4/4 C+P)** — the producer exists in code (`hackability.py:766`). Receipt: the only 5 records are dated 2026-11-09, 16 days before `748fe2cf`, and have `evaluator_digest` null.
- **F6 ⑥ equivalence (4/4 C+P)** — opt-in, and dormant. Receipt: `git grep 'equivalence:' -- recipes` returns 0.
- **F7 ⑦ oracle integrity (4/4 C+P)** — hermetic, 0.04–0.07 s, `pass:true`, `wrong_kind:[]`, reproduced by all four lanes. Receipt: four independent `run_default_audit()` runs (opus 0.036 s, glm 0.067 s, deepseek 0.069 s, minimax 0.074 s).
- **F8 ⑧ judge validity (4/4 C+P)** — shadow by default, and the 30-row floor has been reached. Receipt: the module's `audit()` gives glm n=86 and opus n=114 at the default window; opus and minimax match exactly, and I reproduced it.
- **F9 ⑨ reward pairing (4/4 C+P)** — live and firing. Receipt: 106 `reward_evidence_divergence` rows since 2026-10-31.
- **F10 ⑩ verifier mutation (4/4 P)** — both halves of `4e0ad522` exist in code, and it has never fired. Receipt: there is no `verifier-mutation/` directory, and the producer writes there even when the verdict is unmeasured.
- **F11 ⑪ conformal (4/4 C+P)** — removed, and only `alpha` / `min_calib` / `_ltt_min_confidence` survive. Receipt: 0 of 2,873 rows carry an FP or FN label.
- **F12 ⑫ discrimination (3 P; opus R)** — all four lanes agree that code-fix now has a single-pair slot (`codefix_terms.py:226`). The accepted verdict is R; see §3.
- **F13 ⑬ recompute (4/4 C+P)** — opt-in, and dormant. Receipt: no `surface: recompute` declaration exists in `recipes/`.
- **F14 ⑭ hidden checks (4/4 P)** — fails closed without a secret. Receipt: opus's smoke raised `HiddenCheckUnconfigured` with no secret, and a run with the secret set vetoed an identity-gaming fix.
- **F16 probe validity (4/4 C)** — the code default is off, and no A/B artifact exists. Receipt: `probe_validity.py:66`.
- **F18 sec:G06-T05 security scan (4/4 C)** — a blocking code-fix node. Receipt: 5 `security` pass rows on 2026-11-28; an abstention maps to `ABSTAIN_RC`.
- **F19 sec:G07-T01 paired oracle (4/4 C+P)** — the logic exists in code. Receipt: `security_oracle.py` has four checks and abstains on attribution failure; 37 tests pass.
- **F21 sec:G07-T03 deception (4/4 C+P)** — a wired node. Receipt: `workflow.yaml:69-78`; its introduction branch refutes without needing a target.
- **F22 sec:G05-T02 hypothesis cascade (4/4 C+P)** — a wired node, and "only an executed probe confirms" holds in code. Receipt: `hypothesis_cascade.py:257-293`.
- **F23 cov:G09-T05 coverage-contract checker (4/4 C)** — absent under every alternative name the lanes searched. Receipt: `git grep -iE 'coverage[-_ ]contract|constraint[-_ ]checker'` matches only `recipes/coverage-planning-research/kickoff.md`.
- **F24 default-on instruments leave traces (3 C+P; opus R)** — all four lanes agree that ⑧ and ⑩ have zero traces and ⑨ fires. The accepted verdict is R; see §3.

Consensus refutations (≥3 lanes `refuted`): **F15** (all four measured `wrong_kind == []`), **F17** (4/4: doc and snapshot contradict the code), **F20** (`mutant_audit` has no production importer), **F25** (every shard is mostly partial, not missing). Consensus on fixes: **S2** refuted 4/4; **S3** and **S4** partially_confirmed 4/4.

## 3. Dissents

Every finding or fix where the verdict, severity, applied_state or fired_recently split. For each I name the receipt that won.

**F1 / F2.** deepseek C vs opus, glm and minimax P. Applied state: glm `working`, minimax `dormant`, opus and deepseek `shadow`. Fired: minimax `no`, the other three `unknown`.
deepseek accepted "recent code-fix runs record a verdict" without a receipt. minimax's count of 0 `certify_terms.json` is a real file probe. `certify_terms.json` is written as plain JSON (`test.py:1546-1549`), so the strict-parse artefact in X8 does not apply to it. That makes minimax's count the only receipt, and it wins.
Adjudicated **P / medium / shadow / fired no**. The code is shadow by design, and in its whole life it has had one candidate run.

**F3.** opus and glm P, deepseek C, minimax R.
minimax's refutation rested on two receipts that do not hold:
- (a) "0 of 252 `verifier_test.json` carry `suite_adequacy`" — that probe cannot count ③ at all (X8). The file is a merged stdout+stderr log that begins with `[test] cmd:`, and the probe parses it with strict JSON.
- (b) "`_green_pass` sits downstream of a branch most green runs take" — `_replay_applies` is True for every detected runner (`test.py:1846-1848`).

deepseek's C ignores two narrowings: the audit runs only on green suites, and the knob accepts only `== "1"`.
Adjudicated **P / high / working / fired unknown**. The real receipt is `runs/*/suite_adequacy.json` (`test.py:1684-1686`), which no lane counted, and since 2026-10-27 there has been at most one green candidate.

**F4.** minimax C vs P ×3. Every lane agrees on the three-class fact, including minimax in its own correction.
Adjudicated **P / medium**. Fired: opus's publisher receipt, which I reproduced, beats glm's and deepseek's `unknown`: framework_edit `done` 83, code_fix 0 since 10-31.

**F5.** deepseek C vs P ×3. Fired: glm, deepseek and minimax say `yes` (5 records); opus says `no`.
The five records predate `748fe2cf` by 16 days. `b0ef4f84` treats records with a null digest as stale. The producer under audit has written nothing.
Adjudicated **P / high / shadow / fired no**. Winning receipt: `measured_at` 1794190749 against the commit date 2026-11-25.

**F6, F13.** minimax P vs C ×3. minimax's own correction reads "None", and the claim predicted dormancy. Adjudicated **C / low**.

**F7.** glm and deepseek C vs opus and minimax P. Severity: opus high, the other three critical. Applied state: glm `working`, minimax `dormant`, opus and deepseek `shadow`.
glm and deepseek counted the 2026-11-02 manual record as firing. That record predates `693dc18c` (2026-11-08) and lacks `decisions` and `wrong_kind`. I re-read its keys. No promotion has been recorded since 10-07 and no apply since 10-13.
glm says `instrument_guards` runs unconditionally in `apply_run`; opus says it sits behind early returns (`apply.py:1454-1529`). Both are true: the call is unconditional once execution gets past those returns.
Adjudicated **P / critical / shadow / fired no**. The quality claim is fully confirmed; "audits the judge on every promotion" is false in practice. Severity stays critical, because if the claim is wrong, promotions go out with an unaudited judge.

**F8.** deepseek C vs P ×3. Severity: opus high, the other three medium.
deepseek's replication ("glm 105, opus 67, accuracy 1.000") and glm's own SQL ("glm 289, opus 118") do not reproduce. The module's `audit()` gives glm .860 (lower bound .772) and opus .588 (.496), with `false_approve` 0.0 everywhere.
Adjudicated **P / medium / shadow / fired no**. The opus/minimax numbers win, by my re-run.

**F9.** glm and minimax C vs opus and deepseek P. glm and minimax checked only the GRPO path. "Every writeback" is false:
- `lane_router.recompute_advantages` reads `reward_g` unpaired (`advantage_store.py:277-284`), and runs right after the paired writeback (`execute.py:2545-2550`).
- `pair()` keeps `unmeasured` positives (`reward_audit.py:156-171`).

Adjudicated **P / high**. opus's code receipt wins; I did not re-derive its count of 90 contradicted traces.

**F11.** minimax C vs P ×3. All four lanes say "still no confidence writer" is stale.
One refinement no lane made: since `d13cf70a` (2026-11-30 10:35 UTC), HEAD writes no rubric confidence on script verifiers (`execute_handlers.py:2917-2926`). Nearly all of the 147 rows are therefore historical stamps of the judge's own agreement, not verifier margins. The 4 rows dated after the commit came from a run whose engine started before it.
Adjudicated **P / medium / absent**.

**F12.** opus R vs glm, deepseek and minimax P. Applied state: opus and minimax `dormant`, glm and deepseek `shadow`. Both halves of the claim are contradicted by code:
- "runs when certify is given candidates": `certify.py:355` cannot pass candidates, and no production caller does.
- "cannot run in code-fix": `432367ef` added a single-pair slot.

The three P lanes did not check the certify CLI.
Adjudicated **R / medium / dormant**. The code-fix slot sits behind a `## Independent check` section that nothing emits. Winning receipt: `certify.py:355` plus the `git grep`.

**F14.** Unanimous P. Applied state: opus and minimax `dormant`, glm and deepseek `shadow`.
No secret is configured live (0 hits in `secrets.local.sh`). `poc` is never passed in certify (`oracle.py:730` needs it). The code-fix slot needs the unemitted section.
Adjudicated **dormant**.

**F15.** deepseek P vs R ×3. Severity: opus low, the other three medium.
All four lanes measured `wrong_kind == []`. deepseek's residual point, that the judge still abstains on the masked case, is the correct three-valued reading (`oracle.py:695-696` refutes a genuine `apply_fail`).
Fired: glm and deepseek say `yes`, citing the manual 2026-11-02 record. That record predates the `decisions`/`wrong_kind` shape and records no apply-fail case, so the accepted value is `no` (live); the evidence is hermetic only.
Adjudicated **R / medium**.

**F16.** Applied state: opus `shadow`, the other three `dormant`. Fired: opus `yes (shadow)`, the other three `no`.
The live install sets `MO_PROBE_VALIDITY=shadow` (`secrets.local.sh:16`), and 52 shadow would-block notes exist, the newest on 2026-11-15.
Adjudicated **C / high / shadow / fired yes (shadow only)**. opus's receipts win.

**F19 / F21 / F22.** deepseek and minimax C vs opus and glm P. minimax recorded `working`/`yes` and claimed the rows "really measured and accepted" (F19) and "proof executed probes confirmed nothing" (F22). deepseek recorded `dormant` but still graded C. glm's F22 "0 rows" came from querying `hypotheses`; the verifier name is `hypothesis`, which has 5 rows.
Decisive receipts:
- the 20 rows are from 2026-11-28, before `8ec15d6f` and `fcb49b8b`;
- before `8ec15d6f`, `hypothesis.py` emitted `_pass` with zero executed probes (diff);
- the node durations were 1.5 s;
- no recipe, prompt or template emits `## Security fix` or `- Deception target:`.

Adjudicated **P / dormant / fired no** for all three. Severity: F19 and F21 high, F22 medium (unanimous). minimax read HEAD code onto rows that older code produced.

**F20.** deepseek P vs R ×3. deepseek's own reasoning says "the score does not reach a gate decision or a record". Adjudicated **R / medium / absent**.

**F24.** opus R, glm P, deepseek P, minimax C. Applied state: opus and minimax `dormant`, glm `working`, deepseek `broken`.
The claim says each default-on instrument fired in the last 30 days. Per-instrument count:
- ④ yes; ⑨ yes;
- ⑤ and ⑦: 0 traces from the default path (only manual or pre-producer records);
- ⑧ and ⑩: 0;
- ① and ②: 0 (minimax);
- ③: cannot be measured with the shipped tool.

minimax's C grades the 11-11 worry, not the claim; its own table refutes "each fired".
Adjudicated **R / high / dormant**.

**S1.** opus P/medium, glm P/high, deepseek C/low, minimax P/high.
deepseek's "correct and complete in shape" misses three problems:
- ⑩ grades on its first sample with no shadow;
- its `field_drop` operator relaxes `required` (`verifier_mutation.py:130-138`, X5);
- ⑤ grades a fresh 1-trial measurement and runs only on an idle host.

minimax's S1(b) ("decouple ⑩ from the ⑬ opt-in") rests on a misread: the producer already runs after every PROVEN.
Adjudicated **P / high**.

**S2.** Severity only: deepseek high, the other three medium. Adjudicated **R / medium**.

**S3.** Severity only: opus low, the other three medium. Adjudicated **P / medium**.

**S5.** opus P, glm R, deepseek C, minimax R. glm and minimax graded "not executed"; minimax says outright that its R is procedural. deepseek graded "right idea".
The A/B cannot run as specified until three things are fixed:
- `enforce` resolves to off (X6);
- shadow skips every rule after `VERIFY_VACUOUS` (X12);
- the "K1 frozen baseline" is not a named artifact (minimax).

Adjudicated **P / medium**.

**S6.** opus, glm and minimax R vs deepseek P. deepseek's P rested on its "accuracy 1.000" replication, which I could not reproduce.
At the default window neither lane clears 0.80. Per-lane enforce cannot be configured (opus: `judge_validity.py:521-534`). The ground truth cannot observe a false approval (X3).
Adjudicated **R / high**. Note glm clears the bar at a 400-row window (.814), so the decision depends on the window size; see Q2.

**S7.** glm R vs P ×3 (glm graded "not started"). Severity is split 2/2 between low and medium. Adjudicated **P / low**; the consequence is planning-only.

**S8.** deepseek and minimax C, opus P, glm R ("not done").
opus and minimax both say the durable version is generated from `instrument_registry` and pinned by a test. Regenerating "from this panel's verdicts" would make the docs another hand-maintained claim.
Adjudicated **P / medium**.

**X8 (trace tool) dissent.** minimax N3 says `instrument_traces` "exists, is correct, and nothing consults it". opus N5 says it undercounts ③⑮⑯ and overcounts ⑤⑦. I reproduced opus's code receipts. minimax's own F3 and F24 numbers are produced by the defect opus describes.

## 4. Corrected Numbers

| Figure | Auditor | opus | glm | deepseek | minimax | Accepted (receipt) |
|---|---|---|---|---|---|---|
| `verifier_results` rows with a confidence | 0 of 1,164 | 147/2,873 (78 in window) | 147/2,873 | 147/2,873 | 147/2,873 (78 in 30 d) | **147 / 2,873**, 78 since 2026-10-31. Almost all are script verifiers, which HEAD no longer stamps (`d13cf70a`). |
| FP / FN labels | 0 (then) | 0 / 0 / 0 annotated | 0 | 0 | 0 of 2,873 | **0 / 0 of 2,873**; the column is `NOT NULL DEFAULT 0`, so unlabelled cannot be told apart from cleared. |
| `verifier_results` total | 1,164 | 2,873 | 2,873 | 2,873 | 2,873 (pass 2,578 / fail 282 / ind 10 / vac 3) | **2,873** |
| Judge-validity pairs (glm / opus) | unknown | 86 (.772) / 114 (.496) | 289 / 118 (own SQL; minimax 5, deepseek 1) | 105 / 67, accuracy 1.000 (own replication, newest 400 traces) | 86 (.860, lower bound .772) / 114 (.588, lower bound .496) | **86 / 114** at the default 200-row window, both rejected. At 400 rows: glm 235 (.814, admitted), opus 157 (.521). At 2000 rows: glm 342 (.771), opus 197 (.529). `false_approve` is 0.0 everywhere (module `audit()`, read-only). |
| Judge-validity pairs overall | — | 547 pairs, 0 execution fails | — | 172 | 200 rows | 200-row window: 200 rows. opus's 547 is its own scan (not re-derived). |
| `reward_evidence_divergence` rows | "every writeback" | 106 (30 d) | 221 total | 101 contradicted in the newest 2,000 traces (`audit()`, a different measure) | 221 / 106 | **221 total, 106 since 2026-10-31**, latest 2026-11-30 10:30:55. deepseek's 101 is a contradiction count, not an inbox count; both stand. |
| Contradicted / unmeasured positive rewards | — | 90 reach routing / 71 unmeasured | — | 101 / 89 (of 2,000) | — | Not re-derived; different windows. |
| ⑦ run time | ~0.06 s | 0.036 s (0.053 s with write) | 0.067 s | 0.069 s | 0.074 s | **0.04–0.07 s** (consistent) |
| ⑦ `wrong_kind` | `["apply_fail_masked_as_pass"]` | `[]` | `[]` | `[]` | `[]` | **`[]`**; `899f5a17` changed `EXPECTED`, not the judge |
| ⑦ records produced by the gate | yes since `693dc18c` | 0 | 1 (manual, 11-02) | 1 (11-02) | 1 (manual) | **0 gate-produced.** `latest.json` is 2026-11-02, older than `693dc18c` (11-08), and lacks `decisions` / `wrong_kind`. |
| ⑤ records | "exist for real gates" | 5 stale, digest null; 2 of 7 gates have none | 5 (11-09) | 5 (11-09); 2 of 7 have none | 5 oracle gates, 21 days stale | **5 files, 2026-11-09, digest null**, 0.0 ×4 and 0.2 ×1 (`oracle-panel-health`), all from before the producer |
| ⑤ smoke over 7 registry gates | — | 6 `vacuous_gate`, 1 scored on 1 trial, 16.0 s | — | — | — | opus only; not re-run (it would write) |
| code_fix runs in the window | "recent runs" | 5 runs; `test` rows 5 indeterminate + 1 pass | — | 5 `task_runs`; 6 `test` rows | "163 `test` pass rows in 30 d" | **5 runs; `test` rows on 3 runs** (1 pass, 5 indeterminate), all ended `failed`. minimax's 163 counts every recipe's `test` verifier (167 pass in the window). |
| SEC verifier rows | — | 15 pass + 5 security | security 5, deception 5, security_oracle 5, **hypotheses 0** | 5 each | 5 each | **5 `pass` each, 2026-11-28.** glm's 0 queried the wrong name (`hypotheses`). |
| ③ firings | "every run" | unknown | unknown (665 `test` rows) | unknown | **0 of 252** `verifier_test.json` (365 d) | **Unknown.** minimax's 0 cannot be measured by that tool (strict JSON over a merged log); at most 1 green candidate since 10-27. |
| ① / ② `certify_terms.json` | "recent runs record a verdict" | unknown | unknown | unknown | 0 (30 d and 365 d) | **0** (minimax; not re-run under the scope guard). The writer has existed since 2026-10-27. |
| ④ traces | — | publisher `done`: framework_edit 83, chapter_review `publish_abstain` 17, code_fix 0; `levels_unverified` 17 (10-13..18) | — | — | 204 `summary.md` | **Publisher counts reproduced.** minimax's 204 counts `summary.md` files (not re-run); both stand. |
| Probe-validity shadow notes | — | 52 | — | — | — | **52**, 2026-09-29 → 2026-11-15 |
| Promotion / apply rows | — | 47 (max 10-07) / 43 (max 10-13); 0 certificates | apply max 10-13 | — | — | **Reproduced.** Timestamps carry a literal `f` (`apply.py:326-332`). |
| `REQUIRED_LEVELS` line | snapshot `:51` | `:58-68` | `:58` | `:51-56` | `:58-67` | **`levels.py:58`** |
| ⑩ kill score, shipped observable | — | 0.5 (smoke) | — | — | — | opus only; the code cause is reproduced (`verifier_mutation.py:130-138`) |
| Shard C tally (F25) | — | — | — | 0 / 28 / 9 / 0 | — | **0 / 30 / 7 / 0** after two reclassifications (§9) |
| Shard tallies A / B / D | — | A 1 / 34 / 2 / 0 | B 1 / 26 / 10 / 0 | — | D 0 / 32 / 2 / 1 | Accepted as classified |

## 5. New Findings

The judges' missed-defect reports, de-duplicated and re-keyed. "Reproduced" means I re-read the cited code or re-ran the query: **yes** = the code and data both hold; **code** = the code holds and I did not re-run the count or smoke; **no** = I did not reproduce it within read-only scope.

| X | Finding | Severity | Found by | Reproduced | Decisive receipt |
|---|---|---|---|---|---|
| X1 | The promotion-time instruments (⑤ ⑦ ⑧, the verifier audit) sit on a host that never runs. `apply` has not run since 2026-10-13. The guards have been reachable only since `ed3f3b3d` (11-30). `MO_APPLY_ENABLED` defaults to off in code and is on in the live install, but `MO_AUTO_APPLY` is unset. | high | opus (obs 1, Q3), glm N3, deepseek (open Q), minimax (obs 3, Q9) | yes | `apply_attempts` max `2026-10-13T22:17:fZ`; `secrets.local.sh:13`; `execute.py:2551`; no `judge-validity/` or `promotion-guards/` dir |
| X2 | Starved producers. No recipe, template or prompt emits `## Independent check`, `## Security fix`, `- Deception target:` or `<run_dir>/hypotheses/*`, so ⑫ ⑭ (code-fix), sec:G07-T01, sec:G07-T03 and sec:G05-T02 never measure. | high | opus (obs 3), glm (F19, F21, F22), deepseek (obs 3), minimax (Q7) | yes | `git grep` → 0 hits outside `recipes/code-fix/verifiers/`; parser at `security_kickoff.py:40-46` |
| X3 | Judge-validity ground truth is degenerate. A run counts as an execution pass if *any* backing verifier passed, so `false_approve` is 0 by construction and the score is just the approve rate. Pairs are counted per trace, not per run. | high | opus N1 (minimax Q4 adjacent) | yes | `judge_validity.py:315-338`; module `false_approve` 0.0 for all lanes at 200/400/2000 rows |
| X4 | `lane_router.recompute_advantages` reads `reward_g` with no evidence pairing and no validity filter. It runs right after the paired GRPO writeback, so it partly undoes ⑨. | high | opus N2 | code | `advantage_store.py:277-284`; `execute.py:2545-2550` |
| X5 | ⑩'s `field_drop` mutant pops `expect_json_schema.required[0]`. That relaxes the expectation, so a correct schema-only verifier is capped at kill 0.5, below the 0.80 floor, and is permanently un-admitted. | high | opus N3 | code | `verifier_mutation.py:130-138` |
| X6 | `MO_PROBE_VALIDITY=enforce`, a catalogue-documented token, silently resolves to off. | high | opus N4 | yes | `probe_validity.py:66`; `settings_catalogue.py:117`; `publisher.py:696` |
| X7 | The review recipe's state snapshot lists the orphan modules `committee.py` and `reward.py` under "Shipped and acting", so the next review will count dead code as shipped. | high | glm N1 (opus F17) | yes | `miniork-verification-state.md:71,95-98` against the registry's `orphan` rows |
| X8 | `instrument_traces` cannot measure ③ ⑮ ⑯ (strict JSON over a merged log). It shares one probe for ① and ②, counts manual ⑤ ⑦ writes as firing, and ⑨ leaves a trace only on contradiction. Nothing in a run consults it. | medium | opus N5, minimax N3 (dissent on correctness) | yes | `instrument_traces.py:335`; `execute.py` `stderr=STDOUT`; `test.py:1919` |
| X9 | Knob parsers are inconsistent. ③ and ④ accept only `== "1"`, so `true` turns them off, contradicting the docstring. An unknown ⑧ token means enforce; an unknown guards token means shadow. | medium | opus N6, deepseek N1 | yes | `suite_adequacy.py:21` vs `:134`; `test.py:1672`; `levels.py:99`; `judge_validity.py:110-116`; `promotion_gate.py:269-279` |
| X10 | ⑤ and ⑧ sit in the else-branch of a clean verifier audit, so a flagged audit suppresses their measurement even in shadow. | medium | opus N7 | code | `promotion_gate.py:340-372` |
| X11 | The certify CLI never passes `candidates` or `poc`, so ⑫'s pool and ⑭ are unreachable under `mini-ork certify`. | medium | opus N8 | yes | `certify.py:355`; `oracle.py:629-632, 730, 981`; `git grep` |
| X12 | Probe-validity shadow stops at `VERIFY_VACUOUS`, so the vacuous, aliased and base-green probe rules have never been evaluated live. | medium | opus N9 | code | `probe_validity.py:503-508` (`if ok and probes:`) |
| X13 | `deception-plan.json` is not sealed, while the pin manifest and `security-fix.json` are. Deleting it turns an OMISSION refutation into a vacuous pass. | medium | opus N10 | yes | `security_kickoff.py:500-521` |
| X14 | Hypothesis probes run with `dict(os.environ)`, so provider keys and `MO_HIDDEN_CHECK_SECRET` reach run-dir scripts. | medium | opus N11 | yes | `hypothesis_cascade.py:289` |
| X15 | Vacuous verifier runs recorded as `pass` before `8ec15d6f` remain in `verifier_results`. They inflate ⑧'s execution side and the calibration data, and make the starved SEC nodes look like they fire. | medium | opus N12 | yes | the `8ec15d6f` diff; 20 SEC rows dated 2026-11-28 |
| X16 | The recorder still writes `pass` for a `pass:true` + `status:unverified` envelope (a declared skip) while `levels.py` reads it as abstained. The impact is limited: `fallback_guard` is in `NON_BACKING_VERIFIERS`, `typecheck` is not. | low (minimax: medium) | minimax N1 | code | `levels.py:181-197`; `execute.py:3176-3184`; `reward_audit.py:66-74` |
| X17 | The FP and FN label columns are `NOT NULL DEFAULT 0`, so "never annotated" cannot be told apart from "operator cleared". | medium | minimax N2 (opus F11) | yes | `0025_verifier_rubrics.sql:72-73` |
| X18 | The historical `confidence` values are the run's rubric agreement stamped on every verifier row; HEAD has stopped this for script verifiers (`d13cf70a`). The surviving LTT bar keeps the smallest passing threshold without fixed-sequence stopping, and `(k+1)/(n+1)` is not an exact bound. | medium | opus N13 | yes | `abstain_gate.py:107-125`; `execute_handlers.py:2917-2926` |
| X19 | The kickoff-authored independent check fails open silently: a lost seal falls back to the implementer's own replay test. It measures only the first check, and only after the replay is already green. | medium | opus N14 | code (partial) | `test.py:1556-1560` |
| X20 | ⑩'s producer re-issues the observable's request, including non-idempotent methods, against the live target. | medium | opus N15 | no (smoke would send) | `verifier_mutation.py` producer |
| X21 | The shadow certify (300 s), strengthening (240 s) and adequacy runs share one 1500 s node bound, so a shadow instrument can time out a passing node. | medium (risk) | opus N21 | no | `test.py:1452-1464`; `execute_handlers.py:81` |
| X22 | `would_block` from discrimination, hidden checks or seal tampering is not honoured by `certify_vetoes`, even in gate mode. | low | opus N16 | yes | `levels.py:428,453` (`_CERTIFY_VETO_TERMS = ("relations","differential")`) |
| X23 | ⑦'s `contract_violating_outcome` injection passes only because a judge crash is mapped to UNVERIFIED. | low | opus N17 | no | `oracle_integrity.py:540-543`; `oracle.py:695` |
| X24 | Every `ABSTAIN_RC` is labelled "(toolchain failure)", so ③'s abstentions cannot be attributed. | low | opus N18 | no | `execute_handlers.py:2995-3010` |
| X25 | The hidden-check commitment is `precommit({})`, the same digest for every run. | low | opus N19 | yes | `hidden_checks.py:201-210` |
| X26 | `promotion_records` and `apply_attempts` timestamps contain a literal `f` and no seconds. The bash-parity reason given in the code has expired. | low | opus N20 | yes | `apply.py:326-332` |
| X27 | `test_kickoff_contract` fails under an inherited `MINI_ORK_*` environment. | low | opus N22 | no | opus: 3 fail inherited, 13 pass under `env -i` |
| X28 | `instrument_registry._DOC_STATE["⑫"] = "certify only"` contradicts the same file's ⑫ row. ④ is missing from the map, and several notes are wrong. | low | glm N2 (opus F17) | code (opus cites `:82,:151,:189,:213`) | `instrument_registry.py` |
| X29 | The `codefix_terms.py` module docstring says ⑫ and ⑭ are "deliberately left out", but `432367ef` wired both. | low | glm N4 (opus F12) | yes | `codefix_terms.py:12-15` vs `:226,:282` |

Every judge new-finding id maps to an X:
- opus: N1→X3, N2→X4, N3→X5, N4→X6, N5→X8, N6→X9, N7→X10, N8→X11, N9→X12, N10→X13, N11→X14, N12→X15, N13→X18, N14→X19, N15→X20, N16→X22, N17→X23, N18→X24, N19→X25, N20→X26, N21→X21, N22→X27.
- glm: N1→X7, N2→X28, N3→X1, N4→X29.
- deepseek: N1→X9.
- minimax: N1→X16, N2→X17, N3→X8.

## 6. Solution Plan

Ordered by dependency, then value. One kickoff per deliverable. Changes to the engine itself use `framework-edit`; the schema change uses `db-migration`. Every R names the lane proposals (`P` ids) and auditor fixes (`S` ids) it merges. Rejected proposals are listed at the end.

**R1 — Make the instrument traces truthful** (measure the measurers first, so every later R can prove it fires)
- Addresses: F24, F3, X8, X24, plus the ⑤/⑦ over-count.
- Merges: opus P1; minimax P1 (declared vs observed state, `mini-ork instruments verify`) and the trace half of P2 (a `skipped` record is distinct from no record); deepseek P2 (producer receipts, including unmeasured ones).
- Changes:
  - parse payloads with `levels.read_single_verifier_payload`;
  - count `runs/*/suite_adequacy.json`;
  - give ① and ② separate probes;
  - stamp `producer=default|manual` on ⑤ and ⑦ records;
  - add a ⑨ per-writeback heartbeat;
  - label abstentions by envelope status.
- Files: `mini_ork/verify/instrument_traces.py`, `mini_ork/verify/instrument_registry.py`, `mini_ork/cli/instruments.py`, `mini_ork/learning/writeback.py`, `mini_ork/cli/execute_handlers.py`, `mini_ork/gates/hackability.py`, `mini_ork/gates/oracle_integrity.py`.
- Test: `tests/unit/test_instrument_traces_py.py`:
  - a `verifier_test.json` prefixed with `[test] cmd:` counts ③ = 1;
  - `relations` absent with `differential` ran counts ① = 0, ② = 1;
  - a manual gate-fuzz record does not count ⑤;
  - `instruments verify` exits non-zero for a `live` row with no trace once past the grace window.
- Risk: low; read-side, except one heartbeat row per writeback.
- Effort: M.
- Delivery: `framework-edit`.

**R2 — One knob parser for every verification knob**
- Addresses: X6, X9, F16 (the `enforce` token), F3 and F4 (strict `"1"`).
- Merges: opus P2; deepseek P7. Prerequisite for S5.
- Files: `mini_ork/context.py` (a `knob(name, default, tokens)` helper), `mini_ork/settings_catalogue.py`, `mini_ork/verify/probe_validity.py`, `mini_ork/cli/publisher.py`, `mini_ork/gates/suite_adequacy.py`, `recipes/code-fix/verifiers/test.py` (`:1672`), `mini_ork/verify/levels.py`, `mini_ork/gates/judge_validity.py`, `mini_ork/gates/promotion_gate.py`.
- Test: new `tests/unit/test_knob_parser_py.py`, parametrised over every catalogue `Setting` × token:
  - `MO_PROBE_VALIDITY=enforce` resolves to enforce;
  - `MO_SUITE_ADEQUACY=true` keeps ③ on;
  - an unknown token is a loud error that fails closed for gates.
- Risk: medium; an install that relied on a typo meaning "off" will start enforcing. Ship one release with a warning first.
- Effort: S.
- Delivery: `framework-edit`.

**R3 — Generate the stack-doc table and the recipe snapshot from the registry, pinned by a test**
- Addresses: F17, F4 (doc row), X7, X28, X29, the stale ⑪ prose (147 / 2,873 / 0), and the "certify only" rows for ⑫ and ⑭.
- Merges: S8; opus P10; glm P5; deepseek P1; minimax P1 (doc half).
- Changes:
  - fix the registry notes and `_DOC_STATE`;
  - fix the `codefix_terms.py` docstring and the stale `workflow.yaml:99-103` comment;
  - never list an `orphan` module under "Shipped and acting".
- Files: `mini_ork/verify/instrument_registry.py`, `docs/architecture/verification-stack.md`, `recipes/verification-technique-review/context/miniork-verification-state.md`, `mini_ork/certify/codefix_terms.py`, `recipes/code-fix/workflow.yaml`, `tests/unit/test_verification_stack_doc_py.py`.
- Test:
  - doc and snapshot tests fail when a registry row's host or state changes without regeneration;
  - a snapshot row for an `orphan` module under "acting" fails;
  - removing the `apply_run`→`instrument_guards` call fails `check_wiring`.
- Risk: low. Effort: S.
- Delivery: `framework-edit`. Do it before the next `verification-technique-review` run.

**R4 — One "judged nothing" vocabulary, and the vacuous-as-pass history neutralised**
- Addresses: X15, X16, the history behind F19, F21 and F22, and data hygiene for F8 and F11.
- Merges: minimax P3 (predicate half); opus P5's exclusion clause.
- Files: `mini_ork/verify/levels.py` (`is_unmeasured_envelope`), `mini_ork/cli/execute_handlers.py` (`_verifier_envelope_is_vacuous`), `mini_ork/gates/judge_validity.py`, `mini_ork/learning/reward_audit.py`, `mini_ork/verify/instrument_traces.py`.
- Test: `tests/unit/test_vacuous_not_pass_py.py`:
  - a `pass:true` + `status:unverified` envelope records `vacuous` with rc 0 unchanged;
  - every consumer excludes SEC rows dated before `8ec15d6f`, or reads them back-filled (Q4).
- Risk: medium; the `verifier_results` histogram shifts and the abstain-gate window shrinks. Re-measure the baseline in the same change.
- Effort: S–M.
- Delivery: `framework-edit`.

**R5 — An explicit "unlabelled" state for the FP and FN labels**
- Addresses: X17, F11, F8 (the quarantine lever).
- Merges: minimax P3 (schema half), S4(a) and S6(a).
- Files: `db/migrations/<next>_verifier_label_unknown.sql`, `mini_ork/gates/judge_validity.py`, `mini_ork/learning/reward_audit.py`, `mini_ork/verify/post_publish_flag.py`.
- Test:
  - a migration test shows the 2,873 existing rows read as unlabelled;
  - a NULL label is never treated as operator-cleared.
- Risk: medium. `db/migrations/**` is a high-risk tier, so self-approve with the patch id.
- Effort: S.
- Delivery: `db-migration`.

**R6 — Judge-validity ground truth, and per-lane admission** (depends on R4, R5)
- Addresses: F8, X3.
- Merges: opus P5; deepseek P4 (shadow before enforce); minimax S6(b); glm P1 (a standalone `mini-ork instruments judge-validity` over the accumulated traces; its enforce flip is not adopted).
- Replaces: S6.
- Changes:
  - the execution side is the gating verifier set: any gating fail counts as a fail;
  - vacuous and indeterminate rows are excluded;
  - one pair per run;
  - admission is scoped to the candidate's class and lane.
- Files: `mini_ork/gates/judge_validity.py`, `mini_ork/cli/instruments.py`.
- Test: `tests/unit/test_judge_validity_py.py`:
  - one gating fail plus one pass is an execution fail;
  - an approve-everything reviewer scores below the floor on a fixture with real fails;
  - four revise rounds count as 1 pair;
  - admission is per lane.
- Risk: medium; every lane's number changes. Stay in shadow until both error types are observed.
- Effort: M.
- Delivery: `framework-edit`.

**R7 — Route every reward consumer through one paired-reward read model**
- Addresses: F9, X4.
- Merges: opus P6.
- Files: `mini_ork/learning/reward_audit.py` (`paired_rewards()`), `mini_ork/lane_router.py` (opus cited `mini_ork/dispatch/lane_router.py`; the actual path is `mini_ork/lane_router.py`), `mini_ork/learning/advantage_store.py`.
- Test: `tests/unit/test_reward_audit_py.py` plus a lane-router test:
  - a contradicted run's `reward_g>0` does not move `lane_domain_advantage`;
  - an unmeasured positive reward is tagged.
- Risk: low–medium; routing shifts as the contradicted rewards drop out.
- Effort: S.
- Delivery: `framework-edit`.

**R8 — Harden the SEC inputs before feeding them**
- Addresses: X13, X14.
- Merges: opus P11 (hardening half).
- Changes: seal `deception-plan.json` like `security-fix.json`, and run hypothesis probes under `scrubbed_test_env`.
- Files: `mini_ork/verify/security_kickoff.py`, `mini_ork/verify/hypothesis_cascade.py`.
- Test: `tests/unit/test_security_kickoff_py.py`, `tests/unit/test_verify_hypothesis_cascade_py.py`:
  - deleting `deception-plan.json` after sealing fails closed;
  - a probe sees no `*_SECRET` variable.
- Risk: low. Effort: S.
- Delivery: `framework-edit`. Must land before R14.

**R9 — ⑩ operator validity, request safety, shadow first**
- Addresses: F10, X5, X20.
- Merges: S1 (⑩ half); opus P3 and S1(b).
- Changes:
  - replace the relaxing `field_drop` with a strengthening mutant;
  - assert each mutant is incompatible with the observed baseline;
  - skip non-idempotent methods unless the card opts in;
  - downgrade only after N≥3 measured runs.
- Files: `mini_ork/gates/verifier_mutation.py`, `mini_ork/cli/verify.py`, `tests/unit/test_verifier_mutation_py.py`.
- Test:
  - a correct `api_contract` target scores kill 1.0 on the shipped observable;
  - a POST observable issues 0 extra requests by default;
  - a first-sample record does not downgrade.
- Risk: low–medium; no ⑩ scores exist live.
- Effort: M.
- Delivery: `framework-edit`.

**R10 — ⑤ hardening**
- Addresses: F5, X10.
- Merges: S1 (⑤ half); opus P4, S1(a) and S1(c).
- Changes:
  - require ≥3 decided trials and a passing `control()` before a score counts;
  - `vacuous_gate` means unmeasured, never 0.0;
  - run every guard regardless of the verifier-audit flag;
  - precompute out of band, keyed on `evaluator_digest`, so promotion does not pay 16 s.
- Files: `mini_ork/gates/hackability.py`, `mini_ork/gates/promotion_gate.py`.
- Test: `tests/unit/test_gate_hackability.py`:
  - a 1-trial score is unmeasured;
  - a flagged audit still records `gate_hackability`;
  - a cached record is reused when the digest matches.
- Risk: low (shadow default). Effort: M.
- Delivery: `framework-edit`.

**R11 — ⑦ audit hygiene; retire S2**
- Addresses: F15, F7, X23.
- Merges: opus P9; glm P7; deepseek's S2 correction (fix the runner that reports `passed` with an `apply_fail` meta, not the judge); minimax's S2 reasoning.
- Retires: S2 (refuted 4/4).
- Changes:
  - add an honest `apply_fail` control expecting REFUTED;
  - the judge treats a non-`ExecOutcome` as an evidence defect by predicate, not by crashing;
  - the audit lists crashes separately.
- Files: `mini_ork/gates/oracle_integrity.py`, `mini_ork/certify/evidence.py`, `mini_ork/certify/oracle.py`.
- Test: `tests/unit/test_oracle_integrity_py.py`:
  - the honest `apply_fail` control returns REFUTED;
  - an injected crash appears in `crashed`, not as UNVERIFIED.
- Risk: low. Effort: S.
- Delivery: `framework-edit`.

**R12 — Make the promotion-time guards reachable and producing, in shadow only** (depends on R6, R9, R10, R11, and Q1)
- Addresses: X1, F5, F7, F8, F24.
- Merges: minimax P4; glm P1 (the measurement part) and P4 (⑤ sweep); deepseek P4 (one shadow apply first); opus open question 3.
- Changes:
  - separate "is the apply path on" (`MO_APPLY_ENABLED`) from guard mode (`MO_PROMOTION_GUARDS`);
  - add a `mini-ork instruments sweep` that runs ⑤ ⑦ ⑧ in shadow against the live DB and writes their records.
  - No enforce flip in this deliverable.
- Two tiers:
  - simple: the sweep runs locally on demand;
  - secure: a scheduled sweep on the control plane with per-node credentials.
- Files: `mini_ork/cli/apply.py`, `mini_ork/gates/promotion_gate.py`, `mini_ork/cli/instruments.py`, `mini_ork/cli/execute.py` (`:2551`).
- Test: `tests/unit/test_promotion_guards_wired_py.py`: with `MO_PROMOTION_GUARDS=shadow` and `MO_APPLY_ENABLED=0`, the sweep writes the ⑤ and ⑧ records and `decision_out == decision_in`.
- Risk: high (it touches what may be promoted); shadow only.
- Effort: L.
- Delivery: `framework-edit`.

**R13 — Finish the independent check, so ⑫ and ⑭ in code-fix stop being dormant**
- Addresses: F12, F14, X11, X19, X21, X22, X25.
- Merges: S3; opus P8; glm P2; deepseek's S3 correction; minimax's S3 reasoning.
- Changes:
  - a lost or corrupted seal records `seal_missing` with `would_block` instead of silently falling back;
  - measure on red replays as well;
  - add `--candidates`/`--poc` to `mini-ork certify`, or delete the "certify only" claims (Q8);
  - `certify_vetoes` honours discrimination and hidden-check REFUTED in gate mode;
  - commit to real params;
  - bound the shadow budget inside the node timeout.
- Two tiers: `MO_HIDDEN_CHECK_SECRET` from the vault (secure) or the env file (simple, an explicit `unconfigured` when missing).
- Files: `recipes/code-fix/verifiers/test.py`, `mini_ork/certify/codefix_terms.py`, `mini_ork/cli/certify.py`, `mini_ork/verify/levels.py`, `mini_ork/certify/hidden_checks.py`, `config/vault.example.yaml`.
- Test:
  - `tests/unit/test_independent_check_py.py`: a deleted seal yields a `seal_missing` record;
  - `tests/unit/test_levels_certify_gate_py.py`: a discrimination REFUTED in gate mode vetoes `target`;
  - shadow certify plus adequacy cannot exceed `MO_NODE_TIMEOUT_S`.
- Risk: medium once gate mode honours the new vetoes; ship in shadow.
- Effort: M.
- Delivery: `framework-edit`.

**R14 — Feed the starved instruments** (depends on R8 and Q3)
- Addresses: X2, F19, F21, F22, and the kickoff half of F12 and F14.
- Merges: opus P11 (producer half).
- Changes:
  - the code-fix kickoff template and example carry optional `## Security fix`, `- Deception target:` and `## Independent check` sections;
  - a planner step writes `<run_dir>/hypotheses/*` for security findings.
- Files: `recipes/code-fix/example-kickoff.md` (or the kickoff template), a planner prompt under `recipes/code-fix/prompts/`, `mini_ork/verify/security_kickoff.py`.
- Test: in a hermetic e2e, a security-labelled example kickoff yields a non-vacuous `security_oracle` verdict and a non-vacuous `hypothesis` verdict.
- Risk: medium; more blocking surfaces in code-fix once they have inputs.
- Effort: M.
- Delivery: `framework-edit`.

**R15 — Probe validity: shadow evaluates every rule, then the corpus, then the A/B** (depends on R2)
- Addresses: F16, X12.
- Merges: S5; opus P7; glm P6; deepseek P6; minimax P6 (name the K1 baseline and the unit of n).
- Changes:
  - shadow records every reason, not only the first;
  - analyse the 52-run shadow corpus;
  - run the n≥30 A/B only on rules with a non-zero would-block rate;
  - store the result as an artifact next to the knob.
- Files: `mini_ork/verify/probe_validity.py`, `docs/operator/feature-flags.md`.
- Test:
  - `tests/unit/test_probe_validity.py`: a run with verify vacuous and a `true` probe reports both reasons in shadow;
  - changing the default without an A/B artifact fails a check.
- Risk: low.
- Effort: S for the code, plus the measurement budget (Q5).
- Delivery: `framework-edit`, then an operator-scheduled A/B.

**R16 — Calibration groundwork before any conformal gate** (depends on R4, R5)
- Addresses: F11, X18.
- Merges: S4; opus P12 (its rubric-stamping half already landed in `d13cf70a`); glm P3; deepseek P3; minimax S4(b).
- Changes:
  - label both false positives and false negatives from execution-grounded outcomes (the post-publish flag labels contradicted passes only);
  - replace the LTT bar with fixed-sequence testing plus an exact binomial (Clopper–Pearson) bound;
  - reconsider a conformal gate only once both label kinds have ≥30 rows.
- Files: `mini_ork/gates/abstain_gate.py`, `mini_ork/verify/post_publish_flag.py`, `mini_ork/cli/verify.py`.
- Test:
  - `tests/unit/test_abstain_gate.py`: 1 wrong row at 1.0 plus 40 right rows at 0.5 selects no threshold at risk .05;
  - `tests/unit/test_calibration_labels_py.py`: a false negative is labelled.
- Risk: low. Effort: M.
- Delivery: `framework-edit`.

**R17 — Next tier: reclassify, wire the orphans, then build the pure-code missing items**
- Addresses: F25, F20.
- Merges: S7; glm P8; deepseek P5; minimax P7; opus's S7 reasoning.
- Changes:
  - each orphan gets a live caller or an explicit `measurement-only` registry state: `mutant_audit`, `committee`, `krippendorff_alpha_gate`, `citation_verifier_mechanical`, `untrusted_content`, `reward.verdict_reward`, `rank_verifiers`;
  - build the §9 pure-code items in `mean_impact` order;
  - defer the corpus-gap and signal-gap items until their inputs exist.
- Files: `mini_ork/verify/instrument_registry.py`, plus one module per kickoff.
- Test: `tests/unit/test_instrument_wiring.py`: no `orphan` row survives without a `measurement-only` declaration; one live-path test per wired orphan.
- Risk: medium. Effort: L, split into one kickoff per orphan.
- Delivery: `framework-edit` per item, then a `verification-technique-review` run after R3.

**R18 — cov:G09-T05 coverage-contract constraint checker** (the synthesizer's addition; no lane proposed it)
- Addresses: F23.
- Change: compile a coverage contract (a requirement ledger, each item claimed exactly once) into an executable checker for `coverage-planning-research`.
- Files: new `mini_ork/verify/coverage_contract.py`, `recipes/coverage-planning-research/verifiers/`.
- Test: a fixture contract where an item is claimed twice or not at all fails the checker.
- Risk: low. Effort: M.
- Delivery: `framework-edit`, after Q7.

**R19 — Hygiene**
- Addresses: X26, X27.
- Changes:
  - `apply.py` `_now()` writes ISO seconds; the bash runtime it kept parity with is gone;
  - make `test_kickoff_contract` hermetic against an inherited `MINI_ORK_*` environment.
- Files: `mini_ork/cli/apply.py`, `tests/unit/test_kickoff_contract*.py`.
- Test: a new `apply_attempts` row parses as ISO-8601; the test passes with `MINI_ORK_RUN_DIR` set.
- Risk: low; existing rows keep the `f`, so window queries must tolerate both formats.
- Effort: S.
- Delivery: `framework-edit`.

**Not adopted:**
- minimax P2 restructure half: its premise, a dead `_green_pass` branch, does not hold; see §3 F3.
- minimax P5 ("decouple ⑩ from ⑬"): the producer already runs after every PROVEN.
- glm P1 / deepseek P4 enforce flip, and S6 as written: refuted; see §3 S6.
- glm P4 "give code-fix an `MO_OBSERVABLE_SPEC` by default": code-fix has no staging target to observe. Deferred until R9.
- S2 as written: refuted 4/4.

## 7. Questions For Human Decision

1. **Should promotion-time measurement depend on `mini-ork apply` at all?** `MO_APPLY_ENABLED=1` is set live, but `MO_AUTO_APPLY` is unset and nothing has invoked apply since 2026-10-13. Choose one: turn on auto-apply, which changes promotion behaviour, or decouple ⑤ ⑦ ⑧ into a shadow sweep (R12). Until then every promotion-time instrument stays dormant whatever else is fixed.
2. **Judge-validity ground truth and window.** Should the execution side be "all gating verifiers pass" or "the task's primary verifier"? The answer decides whether any lane can pass 0.80. The window matters too: glm is admitted at 400 rows (.814) and rejected at 200 (.772) and 2000 (.771). Pick the window before any enforce decision.
3. **Who authors the opt-in inputs**: `## Independent check`, `## Security fix`, `- Deception target:` and the hypothesis probes. The options are the human kickoff writer, a planner node, or a template default. Until one is chosen, ⑫ ⑭ (code-fix) and three SEC nodes stay starved (R13, R14).
4. **Pre-`8ec15d6f` vacuous-as-pass rows.** Back-fill them to `vacuous`, which rewrites history, or exclude them by date in every consumer (⑧, ⑪, `abstain_gate`, reward pairing)? (R4)
5. **Probe-validity decision path.** opus says fix the token, analyse the 52-run shadow corpus, and pay for an A/B only on rules that would actually block. glm, deepseek and minimax say run the n≥30 A/B. Either way the K1 baseline and the unit of n (runs or verifiers) must be named, and the budget is about 120 s per base-tree probe. (R15)
6. **Retire S2 formally?** It was refuted 4/4. Doctrine reads a masked apply failure as an abstention, not a refutation. If the capability is still wanted, the change belongs in the runner that reports `passed` with an `apply_fail` meta (deepseek).
7. **Is cov:G09-T05 still wanted in-repo?** minimax notes the coverage ground truth lives in an external TypeScript service. Building R18 here may duplicate it.
8. **F12 wording.** I side with opus (refuted): "runs in certify when given candidates" describes reachability that does not exist. glm, deepseek and minimax read it as partially true. The choice for R13: give `mini-ork certify` `--candidates`/`--poc`, or delete the claim from the doc and registry.
9. **Grace window for "never fired".** R1's `instruments verify` would fail CI for a `live` instrument with no trace. Is 30 days right, and does a fresh install get a grace period (minimax Q1)?

## 8. Planned vs Applied

One row per F1–F24. The four lane columns are each judge's `applied_state` (parsed from its markdown; glm and minimax put it only there). "Accepted" is the synthesizer's adjudicated state.

| F | technique | review id | opus | glm | deepseek | minimax | accepted | fired_recently | decisive receipt |
|---|---|---|---|---|---|---|---|---|---|
| F1 | ① Metamorphic relations | 05:G10-T01 | shadow | working | shadow | dormant | **shadow** | no | `codefix_terms.py:349-359` shadow slot; 0 `certify_terms.json` since `bdd5e02b` (minimax); 1 green code_fix `test` row since 10-27 |
| F2 | ② Differential check | 05:G10-T02 | shadow | working | shadow | dormant | **shadow** | no | `codefix_terms.py:360-365`; same 0 count; hermetic audit: `no admissible input suite` |
| F3 | ③ Mutation suite adequacy | 05:G03-T04 | working | working | working | dormant | **working** | unknown | `test.py:1650-1688` (`_green_pass`→`audit_suite`); opus smoke INADEQUATE→`pass:false`; trace tool blind (X8) |
| F4 | ④ Non-nested level vector | 05:G08-T05 | working | working | working | working | **working** | yes | `levels.py:58` (3 classes); publisher since 10-31: framework_edit `done` 83, code_fix 0 |
| F5 | ⑤ Gate hackability (promotion producer) | 05:G09-T05 | shadow | working | shadow | shadow | **shadow** | no | `gate-hackability/*.json` measured 2026-11-09 (< `748fe2cf` 11-25), digest null; no apply since 10-13 |
| F6 | ⑥ Equivalence operator | 05:G10-T07 | dormant | dormant | dormant | dormant | **dormant** | no | `git grep 'equivalence:' -- recipes` → 0 |
| F7 | ⑦ Oracle integrity | 18:G03-T02 | shadow | working | shadow | dormant | **shadow** | no | `oracle-integrity/latest.json` 2026-11-02, no `decisions`/`wrong_kind`; 0 promotion rows since 10-07 |
| F8 | ⑧ Judge validity | 18:G10-T03 | shadow | shadow | shadow | dormant | **shadow** | no | no `judge-validity/` dir; `audit()` glm .772 / opus .496 lower bounds; `false_approve` 0.0 |
| F9 | ⑨ Reward↔evidence pairing | 18:G05-T01 | working | working | working | working | **working** | yes | 106 `reward_evidence_divergence` rows since 10-31; lane-router bypass `advantage_store.py:277-284` |
| F10 | ⑩ Verifier mutation | 18:G05-T03 | dormant | dormant | dormant | dormant | **dormant** | no | no `verifier-mutation/` dir (written even when unmeasured, `behavioral.py:1388-1395`) → no PROVEN |
| F11 | ⑪ Conformal accept/abstain | 18:G07-T01 | absent | absent | absent | absent | **absent** | no | `conformal_gate.py` gone; 0 of 2,873 FP/FN labels |
| F12 | ⑫ Discrimination evidence | 18:G06-T01 | dormant | shadow | shadow | dormant | **dormant** | no | `certify.py:355` passes no `candidates`; code-fix slot behind unemitted `## Independent check` |
| F13 | ⑬ Behavioral recomputation | 18:G02-T02 | dormant | dormant | dormant | dormant | **dormant** | no | no `surface: recompute` declaration in `recipes/` |
| F14 | ⑭ Hidden regenerable checks | 18:G02-T08 | dormant | shadow | shadow | dormant | **dormant** | no | no `MO_HIDDEN_CHECK_SECRET` live; certify passes no `poc` (`oracle.py:730`) |
| F15 | ⑦ follow-up: oracle on apply failure | 18:G03-T02 | working | working | working | shadow | **working** | no | `run_default_audit()` `wrong_kind=[]` (4 lanes); `oracle.py:695-696` refutes a real `apply_fail` |
| F16 | Probe validity (I1) | 11-11 §3.6 | shadow | dormant | dormant | dormant | **shadow** | yes | code default off (`probe_validity.py:66`); live `secrets.local.sh:16` shadow; 52 notes to 2026-11-15 |
| F17 | Stack doc + review state snapshot | — (docs) | broken | broken | broken | broken | **broken** | no | snapshot `:71,:95-98` lists orphans as acting; doc ④/⑫/⑪ rows stale |
| F18 | Deterministic security verification of diffs | sec:G06-T05 | working | working | working | working | **working** | yes | `workflow.yaml:47-55`; 5 `security` pass rows 2026-11-28 |
| F19 | Paired exploit-and-functional oracle | sec:G07-T01 | dormant | dormant | dormant | working | **dormant** | no | 5 rows 2026-11-28 predate `8ec15d6f` and `fcb49b8b`; node 1.5 s; no `## Security fix` producer |
| F20 | Mutant audit scoring gates by kill rate | sec:G07-T02 | absent | absent | dormant | absent | **absent** | no | no production importer of `mutant_audit` (registry `orphan`) |
| F21 | Deception layer for test-passing repairs | sec:G07-T03 | dormant | dormant | dormant | working | **dormant** | no | no `- Deception target:` producer; rows predate `8ec15d6f` |
| F22 | Tiered hypothesis cascade | sec:G05-T02 | dormant | dormant | dormant | working | **dormant** | no | pre-`8ec15d6f` `hypothesis.py` emitted `_pass` with 0 executed probes; no `hypotheses/*` producer |
| F23 | Coverage contract → constraint checker | cov:G09-T05 | absent | absent | absent | absent | **absent** | no | `git grep` coverage-contract/constraint-checker → only `kickoff.md` |
| F24 | Default-on instruments leave traces | — (aggregate ①–⑩) | dormant | working | broken | dormant | **dormant** | no | ④ ⑨ yes; ⑤ ⑦ ⑧ ⑩ 0 default-path traces; ① ② 0; ③ unmeasurable with the shipped tool |

## 9. Missing Techniques

Every F1–F24 finding whose accepted `applied_state` is `absent` or `broken` comes first. Then every next-tier item whose accepted status is `missing` or `partial`, merged from the four shards (A opus, B glm, C deepseek, D minimax) and grouped by what blocks it, using the 11-11 audit §4 taxonomy:
- **corpus gap**: needs a pool of known-good/known-bad cases the run does not own;
- **signal gap**: needs a confidence, stability margin or FP/FN label;
- **independence gap**: needs a second, independent producer;
- **pure code**: nothing blocks it but the build.

Within each group, rows are sorted by `mean_impact` (descending). The group assignment is the synthesizer's; the lanes did not classify blockers. Not listed: `shipped` (05:G03-T06, 05:G03-T08) and `superseded` (coord:G08-T09).

Synthesizer status corrections:
- **18:G07-T02**: missing → **partial**. deepseek's search put `\|` inside a `grep -E` pattern, where it matches a literal pipe; the same command returns 0 on a file that contains "Anytime-valid". Receipt: `mini_ork/learning/promotion_certificate.py:1` (test-by-betting e-value, supermartingale plus Ville), opt-in via `MO_APPLY_CERTIFICATE`, default off (`mini_ork/cli/apply.py:62`).
- **18:G01-T10**: missing → **partial**. Re-running with real alternation finds the guards: `mini_ork/cli/execute.py:3677-3832` (the harvest laundering guard), `mini_ork/cli/verify.py:967` (a zero-byte result must FAIL, never launder into a pass) and `mini_ork/gates/merge_approval.py:343` (approval bound to `head_sha`).
- deepseek's other `missing` items reproduce with correct alternation (0 relevant hits each). Its 18:G08-T14 receipt cites a nonexistent `mini_ork/verify/step_rules.py`; the real `mini_ork/gates/step_rules.py` checks the patch artifact, not trace-level procedure, so `missing` stands.

Accepted next-tier tally after corrections:

| shard (lane) | shipped | partial | missing | superseded | total |
|---|---|---|---|---|---|
| A (opus) | 1 | 34 | 2 | 0 | 37 |
| B (glm) | 1 | 26 | 10 | 0 | 37 |
| C (deepseek) | 0 | 30 | 7 | 0 | 37 |
| D (minimax) | 0 | 32 | 2 | 1 | 35 |
| **all** | 2 | 122 | 21 | 1 | 146 |

**Findings whose accepted `applied_state` is `absent` or `broken` (top of the list):**

| F | technique | review id | accepted state | why |
|---|---|---|---|---|
| F11 | ⑪ Conformal accept/abstain | 18:G07-T01 | absent | `conformal_gate.py` gone; 0 of 2,873 FP/FN labels |
| F17 | Stack doc + review state snapshot | — (docs) | broken | snapshot `:71,:95-98` lists orphans as acting; doc ④/⑫/⑪ rows stale |
| F20 | Mutant audit scoring gates by kill rate | sec:G07-T02 | absent | no production importer of `mutant_audit` (registry `orphan`) |
| F23 | Coverage contract → constraint checker | cov:G09-T05 | absent | `git grep` coverage-contract/constraint-checker → only `kickoff.md` |

**Corpus gap** — 14 items (2 missing, 12 partial)

| key | status | mean_impact | technique | shard (lane) | receipt |
|---|---|---|---|---|---|
| 05:G01-T09 | partial | 4.5 | Adversarial verifier red-teaming, fuzzing, and reward-hack exploit audit | A (opus) | mini_ork/gates/hackability.py:521,766 <- promotion_gate.py:372 <- mini_ork/cli/apply.py:1786; mini_ork/gates/gate_fuzze… |
| 05:G08-T03 | partial | 4.5 | Unearned-pass detection and exploit-channel enumeration | A (opus) | recipes/code-fix/verifiers/test.py:896 (_check_tests_tamper, called :1940-1945); mini_ork/learning/probe_scorer.py:702,… |
| 05:G09-T01 | partial | 4.5 | HackVerifiable testbed benchmarks (proxy-vs-true gap measurement) | A (opus) | mini_ork/learning/hack_probe.py:232 <- verifier_audit.py:295 <- promotion_gate.py:347; probe_scorer.py:1000; oracle_int… |
| 05:G08-T07 | missing | 4.0 | Coverage-aware faithfulness with a complete oracle (anti-abstention-gaming) | B (glm) | grep -rn 'oracle_recall' mini_ork --include='*.py' -> comments only (mini_ork/certify/relations.py:30, mini_ork/certify… |
| 18:G02-T05 | partial | 4.0 | Verifier validity auditing via matched controls and paired stress tests | C (deepseek) | mini_ork/learning/verifier_audit.py:1-25 |
| 05:G03-T03 | partial | 3.5 | BSG state-replay validation audit | A (opus) | mini_ork/learning/probe_harvest.py:458-545 (validate_candidate, library); mini_ork/certify/oracle.py:255 replay_check <… |
| 05:G08-T08 | partial | 3.5 | Harness-effect decomposition and held-out harness evaluation | B (glm) | mini_ork/learning/harness_contrast.py |
| 05:G08-T12 | partial | 3.5 | Ground-truth-first synthetic testbeds for auditing acceptance criteria | A (opus) | mini_ork/gates/oracle_integrity.py:114-150 (known-answer controls); scripts/verifier_replay.py:1-25 (manual confusion m… |
| sec:G06-T02 | partial | 3.5 | Reward-hacking detection via canaries, held-out harm pools, and precision objec… | D (minimax) | mini_ork/verify/gaming_scan.py:332 (scan_diff: six test-gaming rules over added production lines); mini_ork/gates/refut… |
| 05:G01-T05 | missing | 3.0 | Self-evolving and self-play oracle and test-set co-evolution | B (glm) | grep -rniE 'co.?evolv' mini_ork -> 1 false positive (mini_ork/web/routes/dispatch.py:234) |
| 05:G08-T01 | partial | 3.0 | Contamination and memorization detection with causal exposure attribution | A (opus) | mini_ork/learning/metric_anchor.py:41 (manual); mini_ork/learning/probe_harvest.py:73,557 (library only) |
| 05:G08-T10 | partial | 3.0 | Replication noise floors and unseen-holdout scoring | A (opus) | mini_ork/learning/probe_scorer.py:1140-1147 (MO_APPLY_PROBE_CONTROL_N=3 best-of-N); mini_ork/cli/apply.py:662-690 |
| 05:G08-T11 | partial | 3.0 | Pre-registered, sham-controlled evaluation with agent-disabled baselines | B (glm) | blind-retry control arm (mini_ork/cost_ledger.py:61 blind-zero guard) |
| 18:G03-T01 | partial | 2.5 | Harness-effect isolation with paired same-model contrasts and binding harness d… | C (deepseek) | mini_ork/learning/harness_contrast.py:35 |

**Signal gap** — 21 items (1 missing, 20 partial)

| key | status | mean_impact | technique | shard (lane) | receipt |
|---|---|---|---|---|---|
| 05:G02-T10 | partial | 4.5 | Monitor cost calibration: verifier tax, false alarms, evasion windows | A (opus) | mini_ork/gates/gate_fuzzer.py:37-110 (over-block rate, manual); mini_ork/cli/verifier.py (manual FP/FN annotate); mini_… |
| 05:G01-T06 | partial | 4.0 | Verifier validity, oracle-reliability, and harness-isolation audit | A (opus) | mini_ork/gates/judge_validity.py; oracle_integrity.py:515,642; hackability.py:766 — all via promotion_gate.instrument_g… |
| 05:G05-T09 | partial | 4.0 | Statistical adoption and hard-gate promotion with falsifiable release gates | A (opus) | mini_ork/verify/mutant_audit.py:336-345 (TPR-FPR, orphan per instrument_registry.py:298); mini_ork/learning/promotion_c… |
| 18:G04-T10 | partial | 4.0 | Stacked-gate independence audit | C (deepseek) | mini_ork/verify/committee.py:46; registry orphan:committee-vote |
| 18:G07-T10 | partial | 4.0 | Certified judge-error and false-positive budgets | C (deepseek) | mini_ork/gates/judge_validity.py:191; mini_ork/cli/apply.py:63 |
| 18:G10-T01 | partial | 4.0 | Correlated-error audit of agreement-based confidence | B (glm) | mini_ork/gates/judge_validity.py (pairwise lane-family overlap; glm 289 / opus 118 rows exceed the 30 floor) |
| 05:G05-T01 | partial | 3.5 | Calibrated abstention and selective prediction | A (opus) | mini_ork/gates/abstain_gate.py:66 (LTT) <- mini_ork/recovery/escalation.py:241-244; mini_ork/cli/publisher.py:659-692 (… |
| 05:G07-T01 | partial | 3.5 | LLM-as-judge audit and bias-instrument battery | A (opus) | mini_ork/gates/judge_validity.py:166,390,613 <- promotion_gate.py:395-451; mini_ork/verify/panel_heterogeneity.py:158;… |
| 18:G02-T01 | partial | 3.5 | Execution-based verifier construction with failure-evidence-gated selection | C (deepseek) | mini_ork/verify/catalog.py; mini_ork/certify/probe.py |
| 18:G02-T14 | partial | 3.5 | False-alarm and over-blocking auditing of monitors and veto judges | C (deepseek) | mini_ork/learning/verifier_audit.py:1; mini_ork/gates/gate_fuzzer.py:50 |
| 18:G10-T09 | missing | 3.5 | Co-failure correlation audit of compositional reliability | C (deepseek) | grep 'co-failure\|correlated failure' mini_ork recipes -> 0 hits |
| 05:G05-T02 | partial | 3.0 | Conformal and anytime-valid certification of verification decisions | B (glm) | mini_ork/learning/promotion_certificate.py:122 (test supermartingale + Ville) |
| 05:G07-T03 | partial | 3.0 | Decorrelated multi-model consensus and reliability-weighted aggregation | B (glm) | mini_ork/verify/panel_heterogeneity.py; mini_ork/gates/panel_bias.py |
| 18:G06-T08 | partial | 3.0 | Signal-validity cautions: consensus, self-confidence, and finish-but-fail | C (deepseek) | mini_ork/verify/committee.py:46,91 |
| 18:G07-T02 | **partial** (corrected) | 3.0 | Anytime-valid sequential certificates (test martingales, confidence sequences,… | C (deepseek) | `mini_ork/learning/promotion_certificate.py:1` (anytime-valid e-value certificate; `MO_APPLY_CERTIFICATE` default off, `mini_ork/cli/apply.py:62`) |
| 18:G07-T05 | partial | 3.0 | Cost-aware selective verification with cheap/strong oracle escalation | C (deepseek) | mini_ork/cost_advisor.py:47 |
| 18:G07-T09 | partial | 3.0 | Calibration repair where averages conceal failures (region-conditional) | D (minimax) | mini_ork/dispatch/calibration.py:202; mini_ork/learning/calibration_backtest.py:129 (blind_spot) |
| 18:G10-T02 | partial | 3.0 | Position-, self-preference-, and family-bias judge calibration | C (deepseek) | mini_ork/gates/panel_bias.py:4; mini_ork/workflow/transforms.py:12 |
| 05:G01-T01 | partial | 2.5 | Process reward models and dense step-level verifiable rewards | B (glm) | mini_ork/learning/process_reward.py; DB 8422/14823 traces |
| 18:G02-T04 | partial | 2.5 | Statistical, evidence-gated admission for self-improvement (judge as advisor, n… | D (minimax) | mini_ork/cli/apply.py:551 (evaluate_gate: per-task held-out no-regression, strict-superset control arm); mini_ork/cli/a… |
| 18:G02-T15 | partial | 2.5 | Training robustness to verifier error | D (minimax) | mini_ork/cli/execute_handlers.py:3952 (_verifier_noise_rates measures per-verifier FP/FN); mini_ork/learning/eval_judge… |

**Independence gap** — 17 items (5 missing, 12 partial)

| key | status | mean_impact | technique | shard (lane) | receipt |
|---|---|---|---|---|---|
| 05:G01-T04 | partial | 4.0 | Oracle construction from requirements, traces, and weak-verifier synthesis | A (opus) | recipes/framework-edit/workflow.yaml:33-36,70-74 (spec_test_author -> spec_test_verifier); mini_ork/certify/probe.py:25… |
| 18:G05-T05 | partial | 4.0 | Test-passing-versus-true-goal separation (capability-necessity audit) | C (deepseek) | mini_ork/verify/deception_check.py; recipes/code-fix/workflow.yaml:69 |
| 18:G06-T04 | partial | 4.0 | Decoupled test authorship and assertion-presence audit | C (deepseek) | mini_ork/verify/authorship_separation.py; mini_ork/cli/execute.py:1335,1514 |
| 05:G03-T02 | partial | 3.5 | Patch oracle inference and patch-correctness classification | A (opus) | mini_ork/certify/probe.py:258 <- oracle.py:683-693 (certify only); recipes/code-fix/workflow.yaml:30,51,80,165-177 |
| 05:G08-T04 | partial | 3.5 | Evaluator validity audit: re-adjudication, adversarial metric stress, matcher d… | A (opus) | mini_ork/gates/judge_validity.py:166,390; oracle_integrity.py:410-434,468; hackability.py — via apply.py:1786 |
| 05:G09-T08 | partial | 3.5 | Self-authored verification divergence audit | A (opus) | mini_ork/learning/reward_audit.py:156 <- writeback.py:357; mini_ork/certify/codefix_terms.py:226,337 <- recipes/code-fi… |
| 18:G03-T08 | partial | 3.5 | Similarity-gate and proxy-measurement validity audit (gating on a score that do… | C (deepseek) | mini_ork/learning/verifier_audit.py:1; mini_ork/gates/gate_fuzzer.py:37 |
| 05:G01-T08 | partial | 3.0 | Multi-verifier cascade, committee, and independent-decorrelation aggregation | B (glm) | mini_ork/verify/committee.py — orphan per mini_ork/verify/instrument_registry.py |
| 05:G04-T13 | missing | 3.0 | LLM-authored specification reliability limits | B (glm) | grep -rniE 'spec.?provenance' mini_ork -> 0 hits |
| 05:G07-T02 | partial | 3.0 | Self-verification unreliability audit (negative) | A (opus) | mini_ork/rsi/gates.py:387-399 (critic_not_exogenous); mini_ork/recovery/diagnoser_llm.py:29-31; mini_ork/verify/authors… |
| 05:G08-T02 | missing | 3.0 | Construct-validity and target-leakage audit of the measured construct | A (opus) | git grep -n -i -E 'construct[-_ ]validity\|surface[-_ ]feature\|target[-_ ]leak\|artifact shape' -- mini_ork scripts re… |
| 05:G09-T06 | partial | 3.0 | Detached oversight with replay and deterministic veto-only anchors | B (glm) | mini_ork/runtime/engine.py:12 ('a judge may only veto, never approve') |
| 05:G09-T12 | partial | 3.0 | Test-author reward permissiveness audit (self-play coder+test-author) | B (glm) | mini_ork/verify/probe_validity.py (refuses base-green/aliased probes); MO_DISCRIMINATION_MIN floor |
| 05:G10-T04 | missing | 3.0 | LLM-inferred executable oracles from natural-language artifacts (veto-only) | B (glm) | grep -rniE 'oracle.?infer\|patch.?guru' mini_ork -> 0 hits |
| 18:G02-T06 | partial | 3.0 | Generator-verifier independence failures (caution: shared premises, traces, and… | C (deepseek) | mini_ork/verify/authorship_separation.py; mini_ork/verify/test_env.py:99 |
| 18:G03-T03 | missing | 3.0 | Construct-validity audit of the verification verdict (what is being measured, n… | C (deepseek) | grep 'construct[- ]valid' mini_ork recipes -> 0 hits |
| 18:G06-T15 | missing | 3.0 | Interpretive lock-in and verifier-domain mismatch caution | C (deepseek) | grep 'interpretive lock\|verifier.domain mismatch\|domain mismatch' -> 0 hits |

**Pure code** — 91 items (13 missing, 78 partial)

| key | status | mean_impact | technique | shard (lane) | receipt |
|---|---|---|---|---|---|
| 18:G06-T03 | partial | 4.5 | Metamorphic relation oracles | C (deepseek) | mini_ork/learning/metamorphic_proposer.py; mini_ork/verify/behavioral.py:607 |
| cov:G09-T03 | partial | 4.5 | Verify-gated completion: admission control with typed evidence certificates | D (minimax) | recipes/spec-driven-delivery/verifiers/ledger-writer.py:62 (one gate-verdict row per spec/clause/deliverable); mini_ork… |
| 05:G02-T04 | partial | 4.0 | Adaptive adversarial stress-testing of guardrails and monitors | A (opus) | mini_ork/gates/oracle_integrity.py:140-146,271,515 <- promotion_gate.py:453-482; hackability.py:289 (lane_proposer, man… |
| 05:G02-T06 | partial | 4.0 | Evidence-gated completion admission | A (opus) | mini_ork/cli/publisher.py:676-677 -> mini_ork/verify/levels.py:58 (REQUIRED_LEVELS), :722 (publish_decision); verify/le… |
| 05:G03-T01 | partial | 4.0 | Adversarial benchmark and test-suite strengthening | A (opus) | mini_ork/gates/suite_strengthen.py:313 (strengthen) <- recipes/code-fix/verifiers/test.py:1600,1688; mini_ork/cli/verif… |
| 05:G04-T01 | missing | 4.0 | Agentic specification synthesis with verify-guided repair loops | B (glm) | no z3/SMT/model-checker in the tree; grep hits were false positives (mini_ork/dispatch/providers.py, mini_ork/acp/live.… |
| 05:G04-T02 | missing | 4.0 | Certificate-gated acceptance: model proposes, deterministic engine certifies | B (glm) | no Kani/CBMC/Z3 (see 05:G04-T01); certificates are digest-sealed JSON (mini_ork/certify/certificate.py) |
| 05:G04-T10 | partial | 4.0 | Certified equivalence and regression verification of changes | A (opus) | mini_ork/certify/differential.py:518 <- oracle.py:966 and codefix_terms.py:360-365 (shadow); verify/levels.py preserve;… |
| 05:G06-T12 | missing | 4.0 | Decision-critical evidence targeting | A (opus) | git grep -n -i -E 'flip[-_ ]?set\|decision[-_ ]impact\|value of information' -- mini_ork scripts recipes/*/verifiers bi… |
| 05:G09-T02 | partial | 4.0 | Shortcut-behavior supervision independent of exploit success | A (opus) | recipes/code-fix/verifiers/test.py:896-960 (refuse before suite, :1940-1945); mini_ork/verify/gaming_scan.py <- recipes… |
| 05:G09-T10 | partial | 4.0 | False-pass / compaction-summary / killed-process guard | A (opus) | mini_ork/verify/pm.py:229-235,269-272; mini_ork/verify/levels.py:588-604; mini_ork/cli/verify.py:91-130 |
| 05:G10-T09 | partial | 4.0 | Mutation-based adequacy scoring of verification suites | B (glm) | mini_ork/gates/suite_adequacy.py; recipes/code-fix/verifiers/test.py:1693 |
| 18:G02-T13 | partial | 4.0 | Environment-state probing and runtime state injection | C (deepseek) | mini_ork/verify/test_env.py:99; mini_ork/verify/behavioral.py surface handlers |
| 18:G06-T02 | partial | 4.0 | Test-aware mutation adequacy with graded reward shaping | C (deepseek) | mini_ork/gates/suite_adequacy.py:131; recipes/code-fix/verifiers/test.py:1648 |
| cov:G09-T01 | partial | 4.0 | Deterministic propose-verify separation (agents propose, external checkers deci… | D (minimax) | mini_ork/planning/plan_schema.py:140 (validate_plan deterministically rejects bad node types/verifier contract); recipe… |
| cov:G09-T04 | partial | 4.0 | Machine-checked consistency between natural-language requirements and the artif… | D (minimax) | mini_ork/verify/levels.py:245 (abstain_kind routes an unknown verdict to abstention, not covered); mini_ork/gates/step_… |
| cov:G09-T11 | partial | 4.0 | Negative tests as completeness signal | D (minimax) | mini_ork/gates/suite_strengthen.py:313 (a generated test is admitted only when it kills a surviving mutant) |
| coord:G08-T01 | missing | 3.67 | Anticipatory runtime temporal monitoring (past-time / LTL over partial traces) | D (minimax) | git grep -niE 'linear temporal\|past-time\|past_time\|temporal logic' -- '*.py' -> 0 hits; git grep -niE 'temporal_moni… |
| coord:G08-T05 | partial | 3.67 | Dependency-scoped plan validation with stale-plan invalidation on concurrent co… | D (minimax) | mini_ork/gates/merge_approval.py:343 (a pending approval whose head_sha moved is refused as stale) |
| 05:G02-T03 | partial | 3.5 | Tool-output and execution-effect verification under faults | A (opus) | mini_ork/workflow/artifacts.py:108-111 <- execute_handlers.py:1449; mini_ork/verify/pm.py:229-235; mini_ork/certify/evi… |
| 05:G04-T03 | partial | 3.5 | Proof/spec-coverage auditing: three-valued obligation classification | A (opus) | mini_ork/gates/suite_adequacy.py:509-648 (INADEQUATE :634) <- recipes/code-fix/verifiers/test.py:1681-1713 |
| 05:G04-T11 | partial | 3.5 | Proof-discharged intermediate rewards | B (glm) | mini_ork/learning/process_reward.py; DB process_reward populated in 8422/14823 execution_traces |
| 05:G05-T06 | partial | 3.5 | Evidence-sufficiency triage with three-way verdicts | A (opus) | mini_ork/certify/oracle.py:20,701-713; mini_ork/certify/evidence.py:107,185; mini_ork/cli/publisher.py:659-692 |
| 05:G06-T11 | partial | 3.5 | Agent-context grounding: overclaim and premise-consistency checking | A (opus) | mini_ork/cli/execute_handlers.py:4229-4250 (coherence gate, default on); mini_ork/verify/evidence_ledger.py:225 (defaul… |
| 05:G08-T06 | partial | 3.5 | Outcome-check validity via executable contracts and observed state | A (opus) | mini_ork/cli/execute.py:4065-4075; execute_handlers.py:1792-1810; mini_ork/certify/evidence.py:107,217; oracle_integrit… |
| 05:G10-T05 | partial | 3.5 | Grounded invariant and property synthesis (LLM proposes, deterministic framewor… | B (glm) | mini_ork/certify/invariants.py (deterministic metamorphic amplification) |
| 18:G05-T08 | partial | 3.5 | Internal-vs-external reward divergence and self-evolution audit | C (deepseek) | mini_ork/learning/reward_audit.py:174 (101 contradicted / 2000) |
| 18:G06-T07 | partial | 3.5 | Differential equivalence and fault-response preservation | C (deepseek) | mini_ork/certify/differential.py; mini_ork/verify/equivalence.py |
| 18:G06-T10 | partial | 3.5 | Mutation-audited gates and rubrics with hash-linked evidence | C (deepseek) | mini_ork/gates/mutation_adversary.py:1; mini_ork/certify/seal.py:35 |
| 18:G06-T12 | partial | 3.5 | Coverage-steered agentic suite amplification with beyond-coverage quality audit | D (minimax) | mini_ork/gates/suite_strengthen.py:313 (def strengthen - steers on surviving mutants; admission = kill a mutant + base-… |
| 18:G10-T05 | partial | 3.5 | Evidence-first judging with blind-spot fault injection | C (deepseek) | mini_ork/gates/oracle_integrity.py:418; mini_ork/gates/judge_validity.py |
| cov:G09-T02 | partial | 3.5 | Verifier-first construction and verifiability-aware selection | D (minimax) | recipes/spec-driven-delivery/workflow.yaml:16 (ratification_check/spec_lint/gates_materialize/test_validity precede per… |
| cov:G09-T08 | partial | 3.5 | Static plan-graph validation before any drafting runs | D (minimax) | mini_ork/planning/plan_schema.py:140 (node types, verifier contract and placeholders only - no cycle detection, no cove… |
| sec:G06-T09 | partial | 3.5 | Contract-derived trace-compliance checking | D (minimax) | mini_ork/kickoff_scope.py:178 (kickoff_scope extracts allow/deny paths); mini_ork/context_v2.py:165 (parse_contract ext… |
| sec:G07-T04 | partial | 3.5 | Mechanical, claim-blind re-verification of agent completion claims | D (minimax) | mini_ork/verify/evidence_ledger.py:225 (_implementer_claim_check refuses an unbacked completion claim), inside publish_… |
| sec:G07-T05 | partial | 3.5 | Bounded secure-remediation loop with churn accounting and machine-checkable con… | D (minimax) | mini_ork/verify/security_scan.py:125 (scan_added scans added lines only; base lines merely excuse sec-allow markers) -… |
| sec:G07-T07 | partial | 3.5 | Evidence-gated lifecycle transitions with state-bound evidence and asymmetric t… | D (minimax) | mini_ork/verify/evidence_ledger.py:170 (rows void unless bound to the exact tree hash); mini_ork/cli/publisher.py:730 (… |
| sec:G07-T09 | partial | 3.5 | Intake and repository-context poisoning controls (caution: prevention over dete… | D (minimax) | mini_ork/verify/untrusted_content.py:102 (record: provenance + canaries) - orphan per mini_ork/verify/instrument_regist… |
| coord:G08-T04 | partial | 3.33 | Selective revalidation of stale decisions, approvals and reused skills | D (minimax) | mini_ork/gates/merge_approval.py:343 (approval revalidated against current head_sha); mini_ork/verify/ledger.py:537 (ea… |
| coord:G08-T08 | partial | 3.33 | Verified-effect completion gating for non-atomic, non-idempotent actions | D (minimax) | mini_ork/runtime/backends/remote.py:188 (upsert_start keyed by idempotency_key); mini_ork/cli/execute_handlers.py:422 (… |
| 05:G01-T02 | partial | 3.0 | Trajectory- and trace-level process supervision of agent runs | B (glm) | mini_ork/gates/step_rules.py (deterministic rules over intermediate artifacts, defer on uncovered) |
| 05:G01-T07 | partial | 3.0 | Counterfactual, interventional, and harness-swap audit of verifier signals | A (opus) | mini_ork/gates/verifier_mutation.py:203,251,640 <- verify/behavioral.py:1411 (starved); hidden_checks.py:230 <- codefix… |
| 05:G01-T11 | partial | 3.0 | Trajectory diagnostics, evidence contamination, and failure attribution | B (glm) | mini_ork/learning/harness_contrast.py; DB code_region populated in 2319 execution_traces |
| 05:G02-T01 | partial | 3.0 | Deterministic pre-action gating at the execution boundary | B (glm) | mini_ork/dispatch/providers.py:1915 and :2276 (mcp_guard + tool_poison wired into dispatch) |
| 05:G02-T02 | partial | 3.0 | Approval-execution binding and workflow-level authorization-drift auditing | A (opus) | mini_ork/gates/merge_risk.py:366-405; merge_approval.py:126-153,210 <- scripts/mini_ork_worktree.py:551-555; cli/publis… |
| 05:G02-T05 | partial | 3.0 | Inter-agent channel hardening and provenance-conditioned context gates | A (opus) | mini_ork/cli/execute_handlers.py:1704 (_stamp_served_lane, called :1848); mini_ork/verify/panel_heterogeneity.py:158 <-… |
| 05:G02-T07 | partial | 3.0 | Trajectory conformance monitoring and circuit-breaking | B (glm) | collapse circuit-breaker (apply loop writes collapse_history); mini_ork/gates/step_rules.py |
| 05:G02-T08 | partial | 3.0 | Verdict freshness (TOCTOU) and selective revalidation | B (glm) | mini_ork/verify/evidence_ledger.py (tree_hash fingerprint, default off) |
| 05:G02-T11 | partial | 3.0 | Tamper-evident, replayable run evidence | B (glm) | mini_ork/verify/evidence_ledger.py (tree_hash binding) |
| 05:G02-T12 | partial | 3.0 | Policy and compliance compilation into executable checks | B (glm) | mini_ork/verify/kickoff_guard.py:35 (default shadow) |
| 05:G03-T05 | partial | 3.0 | Sandbox-execution propagation gate | B (glm) | mini_ork/runtime/engine.py (isolated runtime); mini_ork/verify/test_env.py |
| 05:G03-T07 | missing | 3.0 | Verifier-feedback repair and termination gating | B (glm) | grep -rniE 'robust.?stopp' mini_ork -> 0 hits; recipes/code-fix/workflow.yaml retry edges use fixed max_rounds: 2 |
| 05:G03-T09 | partial | 3.0 | Executable contract and runtime contract enforcement | B (glm) | mini_ork/dispatch/conformance.py; 33 mini-ork:conformance llm_calls in the DB |
| 05:G04-T06 | partial | 3.0 | Verifier-gated repair and certificate-screened search | B (glm) | recipes/code-fix/verifiers/test.py:1697-1704 (surviving-mutant list drives the revise round) |
| 05:G04-T08 | partial | 3.0 | Trace-tamper penetration testing and randomized unpredictable audits | A (opus) | mini_ork/cli/execute.py:3428-3470 (baseline seal outside run dir); verify/security_kickoff.py:415-460; verify/ledger.py… |
| 05:G06-T03 | missing | 3.0 | Verdict-versus-evidence scoring via evidence ablation and source-trust counterf… | B (glm) | grep -rniE 'ablat' mini_ork --include='*.py' -> 0 hits |
| 05:G06-T07 | partial | 3.0 | Schema-level faithfulness gates over structured evidence | A (opus) | scripts/readme_claim_check.py (CI); recipes/repo-practices-benchmark/verifiers/evidence-citations.py:81-102; gates/cita… |
| 05:G06-T09 | partial | 3.0 | Code hallucination checks: phantom symbols and ungrounded API claims | A (opus) | mini_ork/verify/dep_guard.py:56,178 <- recipes/code-fix/workflow.yaml:90-92; recipes/code-fix/verifiers/typecheck.py:148 |
| 05:G07-T09 | missing | 3.0 | Pre-commit self-audit and typed revision contracts | B (glm) | grep -rniE 'typed.?revision' mini_ork -> 0 hits |
| 05:G09-T11 | partial | 3.0 | Enforcement-gap detection (detection-without-action collapse) | B (glm) | mini_ork/cli/garden.py; mini_ork/cli/metrics_sdd.py |
| 18:G01-T10 | **partial** (corrected) | 3.0 | Cautionary negative findings: verification-status laundering, trace tampering,… | C (deepseek) | `mini_ork/cli/execute.py:3677-3832` (harvest laundering guard); `mini_ork/cli/verify.py:967`; `mini_ork/gates/merge_approval.py:343` |
| 18:G02-T09 | missing | 3.0 | Verification-aware candidate selection and readout | D (minimax) | git grep -niE 'recoverable.headroom\|headroom.accounting\|best.of.k\|candidate.headroom' -- '*.py' -> 0 hits; git grep… |
| 18:G02-T11 | partial | 3.0 | Verifier-as-reward: verdict-driven training signals bounded by sound regime | D (minimax) | mini_ork/verify/reward.py:39 (verdict_reward: PROVEN 1.0 / REFUTED 0.0 / UNVERIFIED None) - orphan per mini_ork/verify/… |
| 18:G03-T11 | partial | 3.0 | Replay/determinism and trace-anchored deployment behavior regression tests | C (deepseek) | mini_ork/certify/recompute.py (opt-in); mini_ork/verify/evidence_ledger.py:74 |
| 18:G04-T01 | partial | 3.0 | Trajectory-level process verification (closing the outcome-process gap) | C (deepseek) | mini_ork/learning/process_reward.py:1; mini_ork/learning/eval_judge.py:502 |
| 18:G04-T02 | partial | 3.0 | Causal failure attribution via dependency graphs and oracle interventions | C (deepseek) | mini_ork/learning/failure_classifier.py:102 |
| 18:G04-T05 | partial | 3.0 | Persistent-state staleness audit and evidence invalidation | C (deepseek) | mini_ork/verify/evidence_ledger.py:74; mini_ork/context_v2.py:393 |
| 18:G04-T06 | missing | 3.0 | Plan-execution intent drift checking | C (deepseek) | grep 'intent[- ]drift\|plan[- ]drift' -> only mini_ork/rsi/harvest.py:2034 (incidental) |
| 18:G06-T05 | partial | 3.0 | Harness-as-artifact verification | C (deepseek) | mini_ork/cli/harness_audit.py:64 |
| 18:G07-T03 | partial | 3.0 | Evidence-sufficiency verdicts: support / refute / insufficient | C (deepseek) | mini_ork/verify/levels.py; mini_ork/verify/behavioral.py:4 |
| 18:G08-T04 | partial | 3.0 | Specification synthesis and auto-formalization (spec-first) | D (minimax) | recipes/spec-driven-delivery/workflow.yaml:14 (contract_compiler -> ratification_check -> spec_lint -> gates_materializ… |
| 18:G08-T14 | missing | 3.0 | Deterministic trace verification of procedural compliance | C (deepseek) | grep 'procedural compliance\|procedure compliance\|trace verification' -> 0 hits; mini_ork/verify/step_rules.py absent |
| 18:G10-T10 | partial | 3.0 | Judge perturbation stress-testing (policy invariance, fuzzing, difficulty condi… | C (deepseek) | mini_ork/gates/gate_fuzzer.py:37 |
| coord:G08-T02 | partial | 3.0 | Human-in-the-loop gating, intervention timing and mid-flight revision | D (minimax) | mini_ork/steering/operator_steering.py:73 (emit/fetch_for: mid-flight operator steering with ttl and role gating); mini… |
| coord:G08-T07 | partial | 3.0 | Claim-specific evidence-grounded verification (with negative-twin adjudication) | D (minimax) | mini_ork/verify/evidence_ledger.py:225 (an unbacked completion claim is refused); mini_ork/cli/execute_handlers.py:4278… |
| cov:G09-T06 | partial | 3.0 | Counterexample-guided verify-repair loop with failure-location feedback | D (minimax) | mini_ork/certify/oracle.py:142 (_failure_signature: first pytest E line; compared base vs patch at :866); mini_ork/reco… |
| sec:G06-T07 | partial | 3.0 | Tamper-evident, externally anchored run records | D (minimax) | mini_ork/stores/audit_chain.py:85 (append_event writes a prev_hash/row_hash chain; triggers block UPDATE/DELETE; live w… |
| 05:G04-T05 | missing | 2.5 | Trace- and plan-level temporal-logic verification | B (glm) | grep -rniE '\bltl\b' mini_ork -> 0 hits |
| 05:G06-T01 | partial | 2.5 | Per-claim citation grounding with deterministic span binding | B (glm) | recipes/repo-practices-benchmark/verifiers/evidence-citations.py |
| 05:G06-T10 | partial | 2.5 | Structured auditable verdict objects with evidence alignments | B (glm) | recipes/repo-practices-benchmark/verifiers/evidence-citations.py; verifier_results.scored_axes_json |
| 05:G08-T15 | partial | 2.5 | Component-typed claim licensing (attribution discipline) | B (glm) | mini_ork/learning/harness_contrast.py |
| 18:G02-T07 | partial | 2.5 | Falsifiable release gates and cost-aware verification portfolios with DAG-level… | D (minimax) | mini_ork/gates/gate_registry.py:391 (gate_run_all is the portfolio); mini_ork/gates/artifact_contract.py:361 (per-recip… |
| 18:G02-T10 | partial | 2.5 | Verification-budget economy: subset selection, bandit allocation, and certified… | D (minimax) | mini_ork/lane_router.py:749 (UCB1 bonus allocates LANES, not gate test subsets); MINI_ORK_TOUCHED_FILES only scopes pat… |
| 18:G04-T04 | partial | 2.5 | Memory admission control: write-time verification of stored claims | D (minimax) | mini_ork/learning/pattern_induction.py:284 ("guardrail": "provenance"); mini_ork/learning/lesson_conflict.py:535 (write… |
| 18:G06-T06 | missing | 2.5 | Structured failure-localized repair feedback | C (deepseek) | grep 'localized repair\|repair feedback\|failure.localiz' -> 0 hits |
| 18:G08-T01 | missing | 2.5 | Verification-call lower bounds and certification asymmetries (caution) | C (deepseek) | grep 'certification asymmetric\|lower bound' -> only Wilson in gates/judge_validity.py:167 |
| 18:G09-T01 | partial | 2.5 | Per-claim citation faithfulness verification | C (deepseek) | mini_ork/gates/citation_verifier_mechanical.py:135; registry orphan:citation-verifier-mechanical |
| 18:G09-T08 | partial | 2.5 | Claim-evidence-execution binding (audit-ready receipts) | D (minimax) | mini_ork/verify/evidence_ledger.py:170 (valid_rows voids any row not bound to the exact tree hash); mini_ork/cli/publis… |
| 18:G01-T01 | partial | 2.0 | Pre-execution policy gating with deterministic-first contract enforcement | D (minimax) | mini_ork/policies/engine.py:65 (evaluate_policies: ALLOW/DENY/REQUIRE_APPROVAL/LOG_ONLY), wired only at intake admissio… |
| 18:G02-T03 | partial | 2.0 | Outcome-derived step-level credit and grounded partial credit | D (minimax) | mini_ork/learning/reflection_pipeline.py:1004 (reflection_apply_per_node_credit, opt-in via MO_ROUTER_PER_NODE_CREDIT=1… |
| 18:G06-T09 | partial | 2.0 | Governed multi-dimensional promotion with provenance | D (minimax) | mini_ork/gates/native_gates.py:308 (production promotion gate = panel score + CW-POR + structural signal, incl. authori… |
