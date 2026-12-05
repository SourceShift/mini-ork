# VF-K8: a declared verification section that yields no command must not start a run

## Goal

Observed 2026-12-05 on seven framework-edit launches: each kickoff had a
`## Verification commands` section whose items were NUMBERED
(``1. `python3 -m pytest …` ``). `mini_ork/cli/main.py::gen_profile`'s
`_section_commands` only reads `-`/`*` bullets and fenced lines (its
`_bullet_only` regex is `^\s*[-*]\s+(.+?)\s*$`), so every command was dropped and
`verification_command` came back `[]`. `gen_profile` then asked "What command
should prove this run succeeded?" — but
`mini_ork/gates/profile_gate.py::normalize_kickoff_complete` saw that the kickoff
DECLARES a verification heading (`declares_verification_command`) and readied the
profile anyway, deferring the question. Seven runs started with an empty test
gate and nothing said so.

Two fixes, both deterministic:

1. Numbered items (`1.`, `2)`) in the verification section are commands, exactly
   like `-` bullets.
2. A profile whose kickoff declares a verification section but whose
   `verification_command` is empty is never normalized to `ready`. It stays
   `needs_answers`, and its question names the actual problem.

Source: `docs/research/2026-12-05-verification-oss-comparison.md` programme,
incident during its implementation.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/cli/main.py` — `_section_commands`

Inside `gen_profile`, `_section_commands` calls `_bullet_only([line])` for lines
outside fences. Make the verification section ALSO accept numbered list items:
a line matching `^\s*\d+[.)]\s+(.+?)\s*$` contributes its captured text, exactly
as a `-` bullet does (the existing backtick stripping and de-duplication below
apply unchanged). Do not change `_bullet_only` itself: it also feeds other
sections. Implement this as a small local helper used only by
`_section_commands`.

### 2. `mini_ork/gates/profile_gate.py` — `normalize_kickoff_complete`

After reading the profile and confirming `status == "needs_answers"`, check
`profile.get("verification_command")`. When it is not a non-empty list:

- do NOT change `profile_status`, `confidence`, or `deferred_questions`;
- replace the generic question `"What command should prove this run
  succeeded?"` in `human_questions` (if present; append otherwise) with:
  `"The kickoff's verification section yields no runnable command — write each
  command as a '-' bullet or inside a fenced block under '## Verification
  commands'."`;
- write the profile back and return `"needs_answers"`.

When `verification_command` is a non-empty list, behaviour is unchanged.

### 3. Tests

- `tests/unit/test_profile_verification_commands.py`: add
  `test_numbered_items_are_commands` (a section with `1. \`a\``, `2) \`b\`` and a
  `- \`c\`` bullet yields `["a", "b", "c"]` in order) and
  `test_numbered_items_outside_verification_section_are_not_commands` (numbered
  items under `## Done when` never reach `verification_command`). Use the file's
  existing `_drive_gen_profile` helper.
- `tests/unit/test_profile_gate_kickoff_complete.py`: add
  `test_declared_section_with_no_command_stays_needs_answers` (profile
  `needs_answers` + empty `verification_command` → stays `needs_answers`, the
  specific question is present, `deferred_questions` unchanged) and
  `test_declared_section_with_commands_still_readies` (non-empty list → `ready`
  exactly as before). Do not edit existing tests.

### 4. Smoke — `tests/integration/test_profile_numbered_verify_smoke.py` (new)

End to end through the real CLI profile path, no model: write a kickoff into
`tmp_path` whose `## Verification commands` uses numbered items, run
`gen_profile` the way `_drive_gen_profile` does, then run
`normalize_kickoff_complete` on the produced profile; assert the commands are
present and the status is `ready`. Repeat with a section that contains only
prose (no bullet, number or fence): assert `verification_command == []` and the
status stays `needs_answers` with the new question.

## Files in scope (touch ONLY these)

- `mini_ork/cli/main.py`
- `mini_ork/gates/profile_gate.py`
- `tests/unit/test_profile_verification_commands.py`
- `tests/unit/test_profile_gate_kickoff_complete.py`
- `tests/integration/test_profile_numbered_verify_smoke.py` (new)

Do NOT touch `mini_ork/cli/plan.py`, `mini_ork/kickoff_lint.py`, any recipe, or
any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_profile_verification_commands.py tests/unit/test_profile_gate_kickoff_complete.py tests/unit/test_profile_command_hints.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_profile_numbered_verify_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/cli/main.py mini_ork/gates/profile_gate.py tests/unit/test_profile_verification_commands.py tests/unit/test_profile_gate_kickoff_complete.py tests/integration/test_profile_numbered_verify_smoke.py`

## Done when

1. Numbered items in a verification section are extracted as commands, in
   document order, alongside `-` bullets and fenced lines.
2. Numbered items in any other section never become commands.
3. A profile with a declared verification section but no extracted command
   stays `needs_answers` with a question that names the formatting problem; it
   is never normalized to `ready`.
4. A profile with extracted commands is readied exactly as before.
5. All three verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
