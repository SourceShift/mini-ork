# VF-K13b: AC-graph plan coverage reads real code-fix plan steps

## Goal

`mini_ork/verify/ac_graph.py::plan_coverage` reads plan steps as `{id,
description}` (the framework-edit shape). A real `code-fix` plan
(`.mini-ork/runs/run-vf-e2e-20261205223514/plan.json`) shapes its
`decomposition` steps as `{"step": 1, "node_type": "implementer", "action":
"…"}`. On that plan the coverage check cannot see AC ids mentioned in `action`,
and reports `unanchored_steps: ["", "", ""]` — empty ids. Make the step reader
accept both shapes.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

In `mini_ork/verify/ac_graph.py`, factor step reading into a pure helper
`_step_fields(step, index) -> tuple[str, str]` returning `(step_id, text)`:

- `step_id`: the first non-empty of `step.get("id")`, `step.get("step")`
  (stringified), else `f"step-{index + 1}"` — never an empty string;
- `text`: the non-empty values of `description`, `action`, `title`, `name`,
  joined with a newline (so an AC id mentioned in any of them counts).

Use it for `decomposition[]` and for `verifier_contract.checks[]` in
`plan_coverage`. A step that is not a dict is skipped. Nothing else changes.

## Tests

`tests/unit/test_verify_ac_graph.py`: ADD tests — a code-fix-shaped plan
(`{"step": 1, "action": "… AC1 …"}`) counts AC1 as covered and reports step id
`"1"`; a step with neither `id` nor `step` gets `"step-<n>"`; text from `title`
counts; a non-dict step is skipped. Do not change existing tests.

`tests/integration/test_ac_graph_smoke.py`: ADD one case running the CLI against
a code-fix-shaped `plan.json` (steps with `step`/`action`, one mentioning AC1
and AC2) and assert no empty id appears in `unanchored_steps` and both ACs are
covered.

## Files in scope (touch ONLY these)

- `mini_ork/verify/ac_graph.py`
- `tests/unit/test_verify_ac_graph.py`
- `tests/integration/test_ac_graph_smoke.py`

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_ac_graph.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_ac_graph_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/ac_graph.py tests/unit/test_verify_ac_graph.py tests/integration/test_ac_graph_smoke.py`

## Done when

1. Plan coverage reads code-fix (`step`/`action`) and framework-edit
   (`id`/`description`) step shapes.
2. No step id is ever empty in the report.
3. All three verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
