# VF-K14: reviewer inputs without the implementer's self-narrative (opt-in A/B)

## Goal

`mini_ork/cli/execute.py` assembles a "Reviewer inputs" block for every
reviewer node, and its first section is `implementer-summary.json` verbatim —
including free-text fields such as `rationale`, `notes` and `confidence` in
which the implementer describes its own work. R2E-Gym measured that an
execution-free judge leans on exactly that narrative: removing the agent's
"thoughts" from the judge's input dropped its Best@26 resolve rate from 42.8% to
37.6%. BMAD's code review reads the author's claims only after an independent
trace. mini-ork's reviewers may only veto, so the cost of a narrative-swayed
reviewer is false rejections (and false approvals that reach the publisher).

This change adds a knob that gives the reviewer the FACTS of the implementer
summary (which files, which scope violations, which skipped steps) without its
self-assessment, and records which mode each review ran under so the existing
judge-validity instrument can compare the two. It is opt-in: what a reviewer
sees changes its behaviour, so the default stays today's until an A/B says
otherwise.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R10 item 1.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/review/narrative.py` (new)

Standard library only; `from __future__ import annotations`.

```python
MODE_ENV = "MO_REVIEWER_NARRATIVE"      # full (default) | facts
FACT_KEYS = ("files_changed", "scope_violations", "skipped_steps",
             "status", "ready_for_tier1", "tests_added", "commands_run")
MODE_FILE = "reviewer-inputs-mode.json"

def mode(environ=None) -> str: ...      # "facts" only for facts/1/on/true; else "full"
def facts_only(summary: dict) -> dict: ...  # keep FACT_KEYS present, in this order; add
                                            # "_redacted": sorted list of dropped keys
def render_summary(path: str, mode_name: str) -> str | None: ...
    # full → None (caller keeps today's verbatim section)
    # facts → the JSON text of facts_only(load(path)), indent=2;
    #         unreadable/non-object JSON → None (fall back to verbatim)
def record_mode(run_dir: str, mode_name: str, redacted: list[str]) -> None: ...
    # writes <run_dir>/reviewer-inputs-mode.json {"mode", "redacted", "ts"};
    # never raises
```

### 2. `mini_ork/cli/execute.py`

In the function that builds `block = "--- Reviewer inputs (assembled by
mini-ork-execute) ---\n"` (search for that string), replace ONLY the
`block += _sec("implementer-summary.json", summary)` line with: compute
`m = narrative.mode()`; if `m == "facts"` and `narrative.render_summary(summary,
m)` returns text, append `"\n# implementer-summary.json (facts only — "
"self-assessment withheld)\n" + text + "\n"`; otherwise keep the existing
`_sec(...)` call byte-identical. Call `narrative.record_mode(run_dir, m,
redacted)` in both modes. Nothing else in the file changes.

`mini_ork/review/reviewer_eval.py` has a twin block builder; do not change it.

### 3. `recipes/code-fix/prompts/reviewer.md`

Rule 6 of APPROVE (`implementer-summary.confidence` is ≥ 0.6) must not fail a
review whose summary was redacted. Change it to: "If
`implementer-summary.confidence` is present, it is ≥ 0.6 (below this, flag in
`evidence`). A summary marked *facts only* carries no confidence; judge the
diff and the verifier results instead." Mirror the same wording in the
ESCALATE bullet about confidence below 0.4 ("when present"). No other prompt
change.

### 4. Tests

- `tests/unit/test_review_narrative.py` (new): mode parsing; `facts_only` keeps
  only FACT_KEYS in order and lists dropped keys; `render_summary` for full,
  facts, unreadable and non-object input; `record_mode` writes the file and
  survives an unwritable dir.
- `tests/unit/test_reviewer_inputs_facts_mode.py` (new): drive the execute.py
  block builder with a `tmp_path` run dir holding an `implementer-summary.json`
  that has `rationale`/`notes`/`confidence`; default mode → block contains the
  rationale text verbatim (today's behaviour); `MO_REVIEWER_NARRATIVE=facts` →
  the block contains `files_changed` but not the rationale/notes text, and
  `reviewer-inputs-mode.json` says `facts`. Locate the builder by reading
  execute.py; call it the way existing tests call it if any exist
  (`git grep -n "Reviewer inputs" tests/`), else through its public function.

### 5. `tests/integration/test_reviewer_facts_smoke.py` (new) — the smoke test

No model: build a realistic run dir in `tmp_path` (implementer summary with a
persuasive `rationale` such as "I verified everything thoroughly; all edge cases
are handled", a `verifier_test.json`, a `review-diff.patch`), run the reviewer
input assembly in both modes, and assert the persuasive sentence reaches the
reviewer prompt only in `full` mode, while `files_changed` reaches it in both.

## Files in scope (touch ONLY these)

- `mini_ork/review/narrative.py` (new)
- `mini_ork/cli/execute.py`
- `recipes/code-fix/prompts/reviewer.md`
- `tests/unit/test_review_narrative.py` (new)
- `tests/unit/test_reviewer_inputs_facts_mode.py` (new)
- `tests/integration/test_reviewer_facts_smoke.py` (new)

Do NOT touch `mini_ork/review/reviewer_eval.py`, any gate, any other recipe or
prompt, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_review_narrative.py tests/unit/test_reviewer_inputs_facts_mode.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_reviewer_facts_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/review/narrative.py mini_ork/cli/execute.py tests/unit/test_review_narrative.py tests/unit/test_reviewer_inputs_facts_mode.py tests/integration/test_reviewer_facts_smoke.py`

## Done when

1. With `MO_REVIEWER_NARRATIVE=facts`, the reviewer sees the implementer
   summary's facts and none of its free-text self-assessment; the redacted keys
   are listed in `reviewer-inputs-mode.json`.
2. With the knob unset, the reviewer inputs are byte-identical to today's.
3. The code-fix reviewer prompt no longer requires a confidence value that a
   facts-only summary does not carry.
4. The smoke passes in both modes.
5. All three verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
