# Learning Loop Lifecycle

How mini-ork records what happened on a run and uses it to route the **next**
run better — the full write → store → read cycle, the five learning signals,
and how to prove the loop is closed.

> **Status (2026-11-02):** Closed and **default-ON** for real runs. The proof is
> `tests/unit/test_learning_loop_closure_py.py`, which runs on a freshly
> migrated database — including the cold-start path — and makes no model call:
>
> ```bash
> python3 -m pytest -q tests/unit/test_learning_loop_closure_py.py
> ```

---

## 1. The one-paragraph version

Every node mini-ork dispatches writes an `execution_traces` row stamped with the
**lane it actually ran on** (`agent_version_id`) and a heuristic quality score
(`process_reward`). At end-of-run, two writers turn those traces into *policy*:
**GRPO** computes each lane's relative advantage per task class, and the
**conductor writeback** marks each topology decision success/failure. On the
*next* run, the dispatcher's routing seam (`learning_governed`, default-ON) reads
those tables and, when there is enough evidence, swaps a node onto the lane the
data says wins. When evidence is thin, it silently falls back to the recipe's
configured lane — so learning is a strict improvement, never a regression.

```mermaid
flowchart LR
    subgraph RUN_N["Run N (write half)"]
        D[_dispatch_node] -->|routes lane| T[execution_traces row<br/>agent_version_id + status]
        T --> PRM[PRM scorer<br/>process_reward 0..1]
    end
    PRM --> EOR[end-of-run writers]
    EOR --> GRPO[(agent_performance_memory<br/>relative_advantage)]
    EOR --> COND[(conductor_decisions<br/>outcome + realized_score)]
    RHO[reflect / conductor] --> WIN[(prompt_win_rates<br/>wins/losses/ties)]
    subgraph RUN_N1["Run N+1 (read half)"]
        R[_mo_policy_route_lane<br/>learning_governed] -->|AND-gate| GRPO
        R -->|AND-gate| WIN
        R -->|chosen lane| D2[_dispatch_node]
    end
    GRPO -.feeds.-> R
    WIN -.feeds.-> R
```

The critical join: the lane GRPO scores (`agent_version_id`) is the **same**
lane the router chose. Before this was stamped, GRPO keyed on a column the
router never wrote, so the loop was physically open even though every function
existed.

---

## 2. The five learning signals

| Signal | Table | Writer | When | What it captures |
|---|---|---|---|---|
| **PRM** (Process Reward) | `execution_traces.process_reward` | `mini_ork/learning/process_reward.py::score_trace` | inline, per node | heuristic 0–1 quality of one node's work |
| **GRPO** (Group Relative Policy Opt.) | `agent_performance_memory.relative_advantage` | `mo_learning_write_grpo_advantages` (`mini_ork/cli/execute.py`) | end-of-run | which lane beats its peers on a task class |
| **RHO** (prompt win rates) | `prompt_win_rates` | `mini_ork/learning/rho_aggregator.py::aggregate_win_rates` (native and called by the Python reflect entrypoint) | reflect / conductor | which prompt version wins per task class |
| **Conductor writeback** | `conductor_decisions.outcome` / `realized_score` | `mo_learning_update_conductor_outcomes` (`mini_ork/cli/execute.py`) | end-of-run | did the chosen topology/recipe pay off |
| **Grounded rejections** | `grounded_rejections` | _table ready; prod writer = open task #9_ | review/oracle gates | refuted claims + evidence (anti-reward) |

A sixth, longer-horizon loop — **self-improve / gradient** (`gradient_records`,
4597 live rows) — is produced by `mini_ork/learning/reflection_pipeline.py`,
`mini_ork/learning/gradient_extractor.py`, and the scheduler's carry-over
builder. It proposes
prompt/role/recipe *changes* rather than per-run lane routing, and is documented
separately in `docs/RECURSIVE-SELF-IMPROVE.md`.

---

## 3. Write half — how a trace becomes a learning signal

### 3.1 Lane routing + stamping (`_dispatch_node`, `mini_ork/cli/execute.py`)

```bash
local dispatch_lane="${node_model_lane:-$node_type}"          # recipe default
dispatch_lane="$(_mo_policy_route_lane "$node_type" "$dispatch_lane")"  # may override
```

`dispatch_lane` (the lane that *actually* runs) is then passed as the 11th
positional arg to the trace-payload writer in `_trace_write_node_rich`
(`:1079`) and persisted as `agent_version_id` (`:1037`, `:1069`). **This is the
join key** between the write half and the read half.

**Reading the attribution back — `mini-ork why <run> <node>`.** The write half
above is not the only place a lane decision is recorded, and no one store
answers "which model produced this artifact, and why":

| Store | Answers |
|---|---|
| `<run_dir>/.lane-<node>.json` | which lane the node *asked for* and which one *served* it (written by the dispatcher from `selected_model`) |
| `execution_traces` | the routing reason: `route_source` (`policy` / `learned` / `pinned` / `fallback` / `trace_governed`), `route_explore`, `route_score`, `route_margin`, `predicted_error` |
| `llm_calls` | the chain actually walked — every lane tried, its status, tokens, cost and session id |
| `<run_dir>/learned/<node>.json` | the memory ids injected into this node's prompt (`arm`, `attempt`, `sources`) |
| `lesson_injections` | every lesson offered to a node — shown or withheld — with its arm |
| `lesson_outcome_exposures` | the same join, folded into one row per `(run, node, lesson, arm)` with the node's first-attempt outcome |

`mini-ork why` joins all four, read-only, and prints `not recorded` for a store
that has no row for the node rather than leaving the field out. `--json` emits
the same card for a script. Route `source=pinned` is called out in words,
because a recipe pin beats the router and no learning signal is attributable to
it.

### 3.2 PRM scoring (`mini_ork/learning/process_reward.py`)

Immediately after the trace lands, the trace writer calls
`score_trace` (gated on `MO_PRM_SCORE`, **default 1**). The
heuristic, additive, capped at 1.0:

| Signal | Points |
|---|---|
| `status = success` | +0.40 |
| `tool_calls` non-empty (agent did work) | +0.20 |
| `files_written` or `files_read` non-empty | +0.10 |
| `reviewer_verdict` ∈ {APPROVE, pass, success, ok} | +0.15 |
| `duration_ms` ∈ [1000, 600000] (not too fast/slow) | +0.10 |
| `cost_usd > 0` (real LLM call, not a stub) | +0.05 |

> This is a v1 heuristic. The full PRM literature uses a *learned* reward model;
> the heuristic covers the obvious cases (no files touched, no tool calls,
> vacuous status) and is the score GRPO consumes.

### 3.3 End-of-run writeback (`mini_ork/cli/execute.py`)

```bash
if [ "${MO_LEARNING_WRITEBACK:-1}" = "1" ]; then   # default ON
  mo_learning_update_conductor_outcomes >/dev/null
  mo_learning_write_grpo_advantages   >/dev/null
fi
```

**GRPO** (`:252`) groups every stamped trace by `(node_type, task_class)`,
computes the group mean/std of the reward, then for each `agent_version_id`
writes the mean z-score advantage:

```
relative_advantage = mean over the lane's traces of  (reward - group_mean) / group_std
```

A lane that consistently scores above its task-class peers gets
`relative_advantage > 0`; that is the exact predicate the router gates on.
Rows upsert on `(agent_version_id, task_class)`.

**Conductor writeback** (`:218`) resolves every `conductor_decisions` row whose
`outcome` is still `pending` and whose epic has reached `done` / `escalated`:
`done → success / realized_score=1.0`, else `failure / 0.0`.

---

## 4. Read half — how the next run uses the signal

### 4.1 The routing seam (`policy_route_lane`, `mini_ork/dispatch/routing.py`)

```python
policy = os.environ.get("MO_ROUTING_POLICY") or "learning_governed"   # default ON
```

Policies: `workflow_default` (use recipe lane verbatim), `frontier_only`,
`cheap_only`, `static_hybrid` (cheap implementer / frontier reviewer),
`trace_governed` (escalate after a prefix failure), and **`learning_governed`**
(the default).

### 4.2 `learning_governed` (`lane_router._pick_lane`)

It walks the **narrowest slice with enough evidence** and falls back to the
dispatcher's static lane:

```mermaid
flowchart TD
    A[node + task_class + objective_domain] --> R{region slice<br/>runs >= MO_LEARNING_MIN_SAMPLES}
    R -- yes --> W[rank candidates<br/>relative_advantage, UCB]
    R -- no --> D{domain slice<br/>runs >= min_samples}
    D -- yes --> W
    D -- no --> G{global slice<br/>runs >= min_samples}
    G -- yes --> W
    G -- no --> F[return the recipe's configured lane]
    W --> S[return the winning lane + margin]
```

The evidence is `agent_performance_memory.relative_advantage` — the GRPO write
— per `(lane, task_class)` and optionally per `(objective_domain, code_region)`.
`prompt_win_rates` is **not** read on this path: RHO feeds the reflector and the
learning dashboard, not the router. (An earlier revision of this doc claimed a
`prompt_win_rates` precondition; no query ever implemented it, so the claim was
deleted rather than the routing decision changed.)

With no row at or above the sample floor — a **cold or vacuous** learning store
— the configured lane comes back unchanged. That is what makes default-ON safe:
learning can only *add* an override once it has earned the evidence; it never
subtracts one.

### 4.3 Per-lesson node outcomes (`mini_ork/learning/lesson_outcomes.py`)

Everything above asks *which lane* did well. This asks the narrower question the
injection path otherwise leaves unanswered: **did this lesson help the node that
was given it?**

The two halves already existed and were never joined. `_learned_block`
(`mini_ork/cli/execute.py`) builds the lesson block once per run and hands it to
every researcher / implementer / reviewer node, and `lesson_injections`
(migration 0062) records run, node, attempt, kind, id and arm for each one.
`node_attempts` records how every node actually fared. Nothing read the two
together, so a lesson's support count measured how often it was *selected*, not
whether it worked.

`mini-ork metrics lessons` resolves that join into a fact table and reports one
number per lesson and arm.

| Table | What it is |
|---|---|
| `lesson_injections` (0062) | the write-side ledger — one row per lesson *offered* to a node, `held_out=1` when it was withheld instead of shown |
| `lesson_outcome_exposures` (0092) | the read-side fact table — one row per `(run, node, lesson, arm)`, carrying `result_1`, `clean`, `retried`, `failed`, `attempts` |
| `lesson_run_design` (0095) | one row per run whose arms were randomized: whether it was a no-lesson run, and the rate in force |
| `lesson_outcome_runs` (0092) | the resolution marker, so a finished run is folded exactly once and an all-withheld or no-attempt run cannot wedge the window |

**The outcome variable is not "did the node succeed".** Raw node success sits at
97.8%, and first-attempt success is *more* saturated at 98.9% — a headline over
either is noise. The variable is **clean first attempt**: attempt 1 succeeded
*and* no attempt 2 was needed. `retried` and `failed` are carried alongside.

Four contrasts come out, and only the clean arm is allowed to change anything:

| Contrast | Reads as | What gates on it |
|---|---|---|
| lessons vs none — runs given lessons minus runs given none | same floors and test as the clean arm | nothing; it is the "do lessons help at all" number |
| clean arm — delivered minus held-out on primary nodes, one observation per run | `measured` only with ≥ 30 runs and ≥ 20 non-clean runs in **both** arms, plus an exact two-sided Fisher p < 0.05 | the rerank effect (`MO_LESSON_EFFECT_RERANK`) |
| population gap — same `(node_type, task_class)` stratum, direct-standardized to the treated weights | `measured_correlational` | nothing |
| run-level publish rate per lesson | labelled "not attribution" | nothing |

A within-run paired test was considered and dropped: the block is built **once
per run**, so every node of an injected type in a run is treated, and there is no
untreated same-run comparator to pair against. Reporting that as a sign test
would have been a statistic with no design behind it.

**The arm is drawn per (run, lesson), since migration 0095.** It used to hash the
lesson alone, so a lesson was withheld from every run or from none, and "shown
minus hidden" for one lesson never had both sides. Now each lesson is hidden in
about 10% of runs, and about 5% of runs get no lessons at all
(`MO_LESSON_NONE_RATE`). All nodes of a run take the same side, planner included:
a lesson shown to one node reaches the next through the plan or the diff. Only
runs with a `lesson_run_design` row count towards a contrast; older rows stay in
the ledger but compare two time periods, not two arms. Finished runs are graded
at the start of every `reflect` pass, so no one has to run the command.

At a 10% rate a lesson needs roughly 300 runs in which it was on offer before
its hidden side reaches 30, so most lessons will read `insufficient_held_out`
for a long time. That is the honest answer, not a fault.

**What is measured, and what is not.**

- Injection is graded on researcher / implementer / reviewer only. **Verifier is
  excluded by design** — it receives zero lessons and holds 98 of 125 failures
  plus 20.8% of retries, so the node type with nearly all the variance is
  structurally unmeasurable. Closing that is a delivery change, not a
  measurement one.
- Researcher is 52% of exposures and 0.39% retried. It stays in the table marked
  `saturated` rather than being hidden, because hiding it would make the
  denominator look healthier than it is.
- `c:<n>` context_v2 ids are stored `stable=0` and excluded from every rate: the
  index is a position in a kickoff, so two runs' `c:0` are different constraints.
- Cost is not an outcome — `cost_usd` is NULL for three quarters of
  researcher/implementer/reviewer attempts.

**Measured on the live store after the first resolve (2026-11-10, under the old
per-lesson arm):** 20,152
exposure rows across 488 runs and 546 lessons, plus 7,158 rows excluded as
positional `c:<n>` ids. **15 held-out rows on 4 lessons**, 12 of which survive
as distinct attempt-1 exposures. That is the whole control arm, which is why
every clean-arm contrast prints `insufficient_held_out` with `value=None`
and `p=None`, and why every `effect` is `0.0`: there is a number the design
could produce, and the arm has not yet earned the right to print it. The
correlational population gaps land between −0.002 and −0.007 across the top
lessons — a well-used pattern does not move node success, and a large number
here would mean the stratification is wrong rather than that the lesson is
magic.

**The arm was partly an artefact, and the diagnostic says which part.** Of the
two `pattern:` lessons carrying held rows, neither is reachable under the current
`sha1("kind:id")` bucket at any allowed rate, so those flags came from a second
writer (the run-level `context_v2` arm stamping an arbitrary lesson). In the
other direction, `theme:th-1e42cc51c68c` sits squarely in the arm yet has 641
injections, all `held_out=0` — but every one of them predates the holdout
shipping on 2026-11-08, so that is history, not a missing sink. `arm_diagnostic`
separates the two by comparing each lesson's injections against the timestamp of
the first held row, and only a lesson injected *since* the arm existed with no
withheld row is reported as a channel that supplies no sink.

The holdout now covers the v2 node block too: `t:` / `f:` / `p:` items are
withheld per lesson inside a `v2` run and recorded through the existing
`held_out=1` path. Kickoff constraints (`c:`) are never withheld — withholding a
constraint changes the task, not the guidance — and the pack on disk keeps every
id, so `acknowledgements()` still validates a cited one. `MO_LESSON_HOLDOUT_RATE=0`
turns both tiers off at once.

Until a lesson actually clears the gate, `effect` is exactly `0.0` and selection
is byte-for-byte what it was: `_exploration(0, 0) = sqrt(ln 1 / 1) = 0`, so an
unmeasured ledger adds nothing to the score. The term reorders lesson selection;
it never prunes, retires, or rewrites a lesson.

### 4.4 Attempt move kinds (`node_attempts.move_kind`, migration 0093)

`node_attempts` could already say *that* a node ran again; it could not say
*why*. Redoing work the infrastructure ate, taking reviewer feedback, and
deliberately trying a different idea were one indistinguishable row, so a cost
review could not separate convergence spend from waste spend from the spend
that is supposed to buy a better idea.

`move_kind` labels the attempt. It is resolved once, in
`mini_ork.stores.checkpoints._insert_node_attempt` — the single INSERT both
writers go through — so the success path (`write_checkpoint`) and the
every-end path (`append_node_attempt`) cannot disagree.

| Kind | How it is decided | What it means |
|---|---|---|
| `initial` | `attempt_no <= 1` | the node's first attempt in this run |
| `recover` | `MO_RECOVER_OF` set, declared by `_cp` | a resuming process re-executing interrupted work, first attempts included |
| `retry` | previous attempt's class is `provider_limit` / `infra_interrupt` / `input_required` / `retry_exhausted`, or initiator `retry-policy` | re-ran with no new information |
| `revise` | everything else with `attempt_no > 1` | came back because the work measured short |
| `explore` | **declared only**, never inferred | a dispatcher chose a different idea |

`explore` has no inference path on purpose. The ledger cannot tell a new idea
from a better patch, so only the code that dispatched the attempt may claim it —
a caller passes `move_kind=MOVE_EXPLORE` to `append_node_attempt` /
`write_checkpoint`. Nothing does yet; until something does the column reports
`0`, which means "nobody claimed one", not "none was possible".

Two details that are easy to get wrong:

- The classifier reads the **previous** row's `failure_class`, not the attempt's
  own. The class of the attempt now ending explains the move that comes *after*
  it, so using it here would shift the whole ledger by one attempt.
- The column is written only when it exists (`PRAGMA table_info` probe). An
  un-migrated `state.db` must keep recording attempts exactly as before: the
  INSERT is shared with `write_checkpoint`, and a column-count error there would
  cost every checkpoint, not one label.

`mini-ork metrics explore` reports attempts, successes, success rate, share of
attempts and share of cost per `(task class, move kind)`, plus a headline. It
prints `unclassified` for pre-0093 rows rather than dropping them, so a mostly
NULL table reads as "not measured yet" instead of as a small revise share.

---

## 5. Defaults: why "always" is true now

The loop benefits **every** real run with no opt-in, because three gates default
ON in `mini_ork/cli/execute.py`:

| Env var | Default | Effect | Opt-out |
|---|---|---|---|
| `MO_PRM_SCORE` | `1` | score every trace | `MO_PRM_SCORE=0` |
| `MO_ROUTING_POLICY` | `learning_governed` | read learnings to route | `MO_ROUTING_POLICY=workflow_default` |
| `MO_LEARNING_WRITEBACK` | `1` | GRPO + conductor writeback | `MO_LEARNING_WRITEBACK=0` |
| `MO_LEARNING_MIN_SAMPLES` | `3` | evidence floor before override | raise/lower as needed |
| `MO_ROUTE_REGION` | `1` | an unpinned implementer's route consults the region slice first (region = most common top-level dir of `run_profile.json` scope) | `MO_ROUTE_REGION=0` |

---

## 6. Validation

One repeatable check, read-only, no dispatch and no model call:

```bash
python3 -m pytest -q tests/unit/test_learning_loop_closure_py.py
```

It proves **two** evidence classes — neither alone is sufficient:

- `[CODE]` — the source lines that make the policy, PRM scoring and writeback
  fire by default, so "on" is not an opt-in the operator forgot to set.
- `[LIVE]` — the columns and tables the loop needs, asserted on a **freshly
  migrated** database. Cold start is the tested path: the loop must be closed
  on a project that has never run anything, which is the state a new user is
  in.
- Behaviour, where a grep would be weak: PRM separates success from failure,
  the GRPO writer is a no-op (not a crash) on an empty store, and an unset
  `MO_ROUTING_POLICY` really does select `learning_governed`.

A loop is "closed always" only when every class is green: otherwise you have
machinery that could learn but is switched off, or switched on against a DB
that cannot store the outcome.

---

## 7. Live state & known horizons (2026-06-23)

| Table | Rows | Note |
|---|---:|---|
| `execution_traces` | 1295 | all carry `process_reward` (backfilled) |
| `prompt_win_rates` | 64 | RHO populated |
| `agent_performance_memory` | 1 | GRPO; **grows going forward** |
| `conductor_decisions` | 9 | all `pending` (epic not yet `done`) |
| `gradient_records` | 4597 | self-improve loop, very active |
| `grounded_rejections` | 0 | table ready; prod writer is open work |

Two honest caveats:

1. **Stamping benefits future runs only.** Historical traces predate
   `agent_version_id` stamping and have no recoverable lane, so they cannot be
   re-attributed. GRPO's `agent_performance_memory` therefore populates as new
   real runs land — that is why it currently holds a single row.
2. **Grounded rejections** has a live table and passes the smoke proof, but the
   production writer that emits rows from the review/oracle gates is still open
   (tracked as the "wire grounded rejection into 5 oracle gates" task). Until
   then it is an anti-reward channel that is wired but not yet fed by real runs.

---

## 8. File map

| Concern | Location |
|---|---|
| Routing seam + policies | `mini_ork/dispatch/routing.py` (`policy_route_lane`) |
| Learning-governed gate | `mini_ork/lane_router.py` (`_pick_lane`) |
| Lane stamping onto trace | `mini_ork/cli/execute.py` (`extra["agent_version_id"] = lane`) |
| PRM scorer | `mini_ork/learning/process_reward.py` (`score_trace`) |
| GRPO writer | `mini_ork/learning/writeback.py` (`write_grpo_advantages`) |
| Conductor writeback | `mini_ork/learning/writeback.py` (`learning_update_conductor_outcomes`) |
| RHO aggregator | `mini_ork/learning/rho_aggregator.py` (feeds the reflector, not the router) |
| End-of-run writeback callsite | `mini_ork/cli/execute.py` |
| Closure proof | `tests/unit/test_learning_loop_closure_py.py` |
| Schema | `db/migrations/0039_learning_column_repairs.sql`, `0040_grounded_rejections.sql` |
| Self-improve / gradient loop | `docs/RECURSIVE-SELF-IMPROVE.md` |
