# VF-K13: acceptance criteria as a dependency graph, plus plan↔AC coverage

## Goal

mini-ork treats a kickoff's acceptance criteria (AC1, AC2, …; see
`mini_ork/kickoff_lint.py`, `_AC_ID_RE`) as a flat list, and the evidence ledger
records one verdict per `ac_id`. Two measured problems with that:

- DevAI (Agent-as-a-Judge) counts a requirement as met only when its
  prerequisites are met too. That drops the best agents' scores from about 44% to
  about 29%: a criterion "satisfied" on top of a broken prerequisite is not
  satisfied.
- Spec Kit's `/analyze` flags requirements with no task and tasks with no
  requirement. mini-ork's plan (`plan.json`: `decomposition[]` and
  `verifier_contract.checks[]`, each `{id, description}`) is never checked
  against the kickoff's ACs, so an AC nobody planned for, or a plan step nobody
  asked for, goes unnoticed until review.

This slice adds a deterministic module for both: parse ACs and their declared
prerequisites from a kickoff, derive each AC's effective status from
evidence-ledger rows (own verdict AND every prerequisite), and check plan↔AC
coverage. It is a library plus CLI; wiring it into the publisher and the planner
is out of scope (the SDD roadmap owns those call sites).

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R8.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/ac_graph.py` (new)

Standard library only; `from __future__ import annotations`. No model.

**Kickoff syntax** (documented in the module docstring):

- An AC is a list item or line in the Acceptance / Done-when section (reuse the
  section-finding approach of `kickoff_lint._section_body` and the heading
  synonyms in `kickoff_lint`; import them, do not copy) whose text starts with
  an AC id matching `kickoff_lint._AC_ID_RE` (normalise to `AC<n>`).
- Prerequisites are declared on that line as `(after AC1, AC3)` or
  `(depends on AC1)` or `[after: AC1]`, case-insensitive; ids are normalised the
  same way.

```python
PROVEN, REFUTED, UNVERIFIED = "PROVEN", "REFUTED", "UNVERIFIED"

@dataclass(frozen=True)
class AC:
    id: str                 # "AC1"
    text: str
    after: tuple[str, ...]  # normalised prerequisite ids
```

- `parse_acs(kickoff_text) -> list[AC]` (document order, duplicate ids keep the
  first and are reported by `lint_graph`).
- `lint_graph(acs) -> list[dict]` — findings `{"rule", "ac", "detail"}`:
  `unknown-prerequisite`, `self-dependency`, `cycle` (name the cycle's ids in
  order), `duplicate-id`.
- `effective_status(acs, ledger_rows) -> dict[str, dict]` — for each AC:
  `own` = from ledger rows whose `ac_id` normalises to it: `REFUTED` if any row's
  `verdict` is a failure (`fail`/`failed`/`refuted`/`false`, case-insensitive),
  else `PROVEN` if at least one row is a pass (`pass`/`passed`/`proven`/`true`),
  else `UNVERIFIED` (no rows, or only other values). `effective` = `REFUTED` if
  own is REFUTED; else `UNVERIFIED` if own is not PROVEN or any prerequisite's
  effective status is not PROVEN (record which in `blocked_by`); else `PROVEN`.
  Cycles make every AC on the cycle `UNVERIFIED` with reason `cycle`. Output per
  AC: `{"own", "effective", "blocked_by": [...], "rows": n}`.
- `plan_coverage(acs, plan: dict) -> dict` — collect the AC ids mentioned
  (normalised, via `_AC_ID_RE`) in each `decomposition[].description` and
  `verifier_contract.checks[].description`. Return
  `{"uncovered_acs": [AC ids no decomposition step mentions], "unchecked_acs":
  [AC ids no verifier check mentions], "unanchored_steps": [decomposition step
  ids that mention no AC], "covered": <bool: no uncovered and no unchecked>}`.
  When the kickoff declares no ACs, return `{"covered": null, "reason": "no
  ACs declared"}` — never `true`.

**Priorities** (BMAD's priority-weighted gate): an AC line may carry `[P0]`,
`[P1]` or `[P2]` anywhere on the line; default `P1`. `AC` gains `priority:
str`. `priority_decision(acs, status) -> dict` returns
`{"decision": "pass" | "debt" | "fail" | "unverified", "debt": [...],
"failing": [...]}`: any effective `REFUTED` → `fail`; any `P0` or `P1` not
effective `PROVEN` → `unverified`; otherwise any `P2` not `PROVEN` → `debt`
(listed, never silent); else `pass`. The CLI output gains `"priority": {...}`
when a ledger is given, and `debt` alone exits `0` (it is recorded, not hidden).

**CLI** — `python -m mini_ork.verify.ac_graph --kickoff K [--ledger
evidence-ledger.jsonl] [--plan plan.json] [--json]` prints `{"acs": [...],
"lint": [...], "status": {...}|null, "coverage": {...}|null}`. Exit `0` when lint
is clean and (if given) every AC is effective PROVEN and coverage is true; `1`
when any lint finding, any effective REFUTED, or coverage false; `3` when the
only shortfall is UNVERIFIED / null coverage; `2` usage error.

### 2. `tests/unit/test_verify_ac_graph.py` (new)

`parse_acs` on all three prerequisite spellings, `AC-2`/`ac 2` normalisation,
ACs outside the acceptance section ignored; `lint_graph` for each rule including
a 3-cycle; `effective_status` (prerequisite REFUTED → dependent UNVERIFIED with
`blocked_by`; own REFUTED stays REFUTED even when prerequisites pass; chain of
three; no rows → UNVERIFIED); `plan_coverage` on a plan dict shaped like real
`plan.json` (`decomposition` and `verifier_contract.checks` lists of `{id,
description}`), including the no-ACs case returning `covered: null`; CLI exit
codes.

### 3. `tests/integration/test_ac_graph_smoke.py` (new) — the smoke test

Real files, no model: write a kickoff with `## Acceptance criteria` items `AC1`,
`AC2 (after AC1)`, `AC3 (depends on AC2)`; an `evidence-ledger.jsonl` written
with the REAL `mini_ork.verify.evidence_ledger.append_row` (AC1 fail, AC2 pass,
AC3 pass); a `plan.json` whose decomposition mentions AC1 and AC2 only and whose
verifier checks mention all three. Run the CLI as a subprocess with `--json`:
assert AC1 REFUTED, AC2 and AC3 effective UNVERIFIED with `blocked_by`, coverage
lists AC3 as uncovered, exit 1. Then rewrite the AC1 row as a pass and add a
decomposition step mentioning AC3: exit 0, all PROVEN, coverage true.

## Files in scope (touch ONLY these)

- `mini_ork/verify/ac_graph.py` (new)
- `tests/unit/test_verify_ac_graph.py` (new)
- `tests/integration/test_ac_graph_smoke.py` (new)

Do NOT touch `mini_ork/kickoff_lint.py` (import from it only),
`mini_ork/verify/evidence_ledger.py`, the planner, the publisher, any recipe, or
any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_ac_graph.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_ac_graph_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/ac_graph.py tests/unit/test_verify_ac_graph.py tests/integration/test_ac_graph_smoke.py`
- `python3 -m mini_ork.verify.ac_graph --help`

## Done when

1. ACs and their declared prerequisites are parsed from the kickoff's acceptance
   section, and unknown, self, cyclic and duplicate references are reported.
2. An AC is effective PROVEN only when its own evidence-ledger rows prove it AND
   every prerequisite is effective PROVEN; a failed prerequisite leaves its
   dependants UNVERIFIED with `blocked_by`, never PROVEN.
3. Plan coverage lists ACs no plan step or verifier check names, and plan steps
   that name no AC; a kickoff without ACs is never reported as covered.
4. The smoke passes on ledger rows written by the real `append_row`.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
