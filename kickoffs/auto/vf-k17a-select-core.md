# VF-K17a: execution-first selection among candidate patches (the ranking core)

## Goal

Every high-scoring open-source coding agent uses its verifier to CHOOSE among
several candidate patches; mini-ork verifies one. Agentless resolved 77 → 96 of
300 SWE-bench Lite issues by filtering and voting over a candidate pool;
CodeMonkeys went from 45.8% (random pick) to 57.4% by running selection-time
tests on every finalist; R2E-Gym's hybrid (execution decides, a learned score
only pre-filters and breaks ties) scored 51.0% vs 43.7% with tests alone.

This slice builds the pure ranking core and a loader that reads candidate
evidence from run directories. Fanning the implementer out into several
candidates inside `code-fix` is the next slice. The rules that make this fit
mini-ork:

- execution evidence ranks first; a model score is only a late tie-break;
- a candidate with any REFUTED level is dropped, never ranked;
- selection never lowers the publish bar: the winner is publishable only if
  every required level is PROVEN, exactly as the publisher demands today.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R1.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/select.py` (new)

Standard library only; `from __future__ import annotations`. No model.

```python
SCHEMA = "mini-ork.select/v1"
PATCH_FILES = ("framework-edit.diff", "candidate.diff", "review-diff.patch")
```

**`@dataclass(frozen=True) class Candidate`**: `id: str`, `levels: dict[str,
str]`, `levels_required: tuple[str, ...]`, `independent: str | None` (one of
`"pass"`, `"fail"`, `"unmeasured"`, or `None` when absent), `regressions: int |
None`, `model_score: float | None`, `patch_lines: int | None`.

**`load_candidate(run_dir: str, *, cid: str | None = None) -> Candidate`**:

- levels: `run-verdict.json` if present else `verdict.json` → `levels` (dict)
  and `levels_required` (list; may be empty).
- `verifier_test.json` may contain log lines BEFORE the JSON object (observed in
  real runs: `[test] cmd: …` lines, then one JSON line). Parse it by taking the
  LAST line that parses as a JSON object; it is not used for ranking in this
  slice except as a fallback below, but the parser (`read_tolerant_json(path)`)
  is part of the module and is tested.
- independent: `certify_terms.json` → `discrimination` slot: `verdict ==
  "REFUTED"` → `"fail"`; `verdict is None and "state" not in slot and reason ==
  "check fails on base and passes on the patch"` → `"pass"`; a slot with
  `state` (unmeasured/disabled/…) → `"unmeasured"`; absent → `None`.
- regressions: `regressions.json` → `len(new_failures)` when present, else
  `None`.
- model_score: `model-score.json` → `score` (float) when present, else `None`.
- patch_lines: count of `+`/`-` lines (excluding `+++`/`---` headers) in the
  first existing `PATCH_FILES` entry, else `None`.
- `cid` defaults to the directory's basename. Missing files never raise; an
  unreadable verdict yields `levels == {}`.

**`required_levels(c) -> tuple[str, ...]`** — `c.levels_required` when
non-empty, else every level whose value is not `"n/a"`.

**`discrimination_votes(matrix: dict[str, dict[str, str]], ids) -> dict[str,
int]`** — `matrix[test_id][candidate_id] = "passed" | "failed" | other`. A test
DISCRIMINATES when, among `ids`, at least one candidate passed and at least one
failed. Each candidate's vote count = number of discriminating tests it passed.
Statuses other than passed/failed make that test non-discriminating for that
candidate (it neither passes nor fails).

**`rank(candidates, *, matrix=None) -> dict`**:

1. `dropped` = candidates with any level value `"REFUTED"` (reason names the
   level). They are never ranked.
2. Sort the rest by this key, best first:
   1. number of `required_levels` that are `"PROVEN"` (more is better);
   2. independent check: `"pass"` > `None`/`"unmeasured"` > `"fail"`;
   3. regressions: fewer is better; `None` ranks after every known count;
   4. discrimination votes (when `matrix` is given): more is better;
   5. `model_score`: higher is better; `None` after every known score;
   6. `patch_lines`: smaller is better; `None` last;
   7. `id` ascending (determinism).
3. `winner` = first ranked candidate or `None`. `decision` = `"publish"` when
   the winner has every required level `"PROVEN"` and at least one required
   level; `"withhold"` when a winner exists otherwise; `"none"` when everything
   was dropped.
4. Return `{"schema", "decision", "winner", "ranked": [{"id", "key": [...],
   "why": "<one line naming the first key component that separated it from the
   next candidate, or 'tie broken by id'>"}], "dropped": [{"id", "reason"}],
   "discriminating_tests": <int>, "distinguishability": <discriminating /
   total tests, or None without a matrix>}`.

**CLI** — `python -m mini_ork.verify.select --candidate DIR [--candidate DIR
…] [--matrix FILE] [--out FILE]` prints the result. Exit `0` for `publish`,
`3` for `withhold`, `1` for `none`, `2` usage error.

### 2. `tests/unit/test_verify_select.py` (new)

Pure tests with hand-built `Candidate`s: REFUTED dropped; each key component
decides when all earlier ones tie (one test per component); `None` ordering for
regressions, model score and patch lines; a model score can never beat a
candidate with more PROVEN levels; `decision` publish/withhold/none; empty
`levels_required` falls back to non-`n/a` levels; `discrimination_votes` and
`distinguishability` including non-passed/failed statuses; determinism (shuffle
input → same output); `read_tolerant_json` on a file with leading log lines and
on garbage; `load_candidate` on a `tmp_path` dir with each file present/absent.

### 3. `tests/integration/test_select_smoke.py` (new) — the smoke test

Three realistic candidate run dirs in `tmp_path`, written in the formats real
runs produce: `run-verdict.json` with a level vector, a `verifier_test.json`
starting with `[test] cmd: …` log lines, a `certify_terms.json` with a
`discrimination` slot, a `framework-edit.diff`. Candidate A: all required
PROVEN, independent pass, small diff. Candidate B: same levels, independent
pass, bigger diff, higher `model-score.json`. Candidate C: `preserve` REFUTED.
Plus a `matrix.json` where one test separates A from B. Run the CLI as a
subprocess; assert exit 0, winner A (execution and discrimination outrank B's
model score), C in `dropped`. Then make A's `target` UNVERIFIED and rerun:
winner B, still `publish`. Then make every candidate REFUTED: exit 1,
`decision == "none"`.

## Files in scope (touch ONLY these)

- `mini_ork/verify/select.py` (new)
- `tests/unit/test_verify_select.py` (new)
- `tests/integration/test_select_smoke.py` (new)

Do NOT touch `recipes/code-fix/`, `mini_ork/certify/discrimination.py`,
`mini_ork/verify/levels.py`, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_select.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_select_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/select.py tests/unit/test_verify_select.py tests/integration/test_select_smoke.py`
- `python3 -m mini_ork.verify.select --help`

## Done when

1. Candidates with any REFUTED level are dropped with a reason; the rest are
   ranked by PROVEN required levels, then the independent check, then relative
   regressions, then discrimination votes, then model score, then diff size,
   then id.
2. A model score never outranks better execution evidence.
3. The winner is publishable only when all its required levels are PROVEN;
   otherwise the decision is `withhold`.
4. Real-format run directories (including a `verifier_test.json` with leading
   log lines) load correctly, and the smoke picks the right winner.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
