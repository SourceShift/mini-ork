# Example 01 — Hello World: check your install for free

The smallest kickoff mini-ork ships: add one line to a changelog. Run it with
`MINI_ORK_DRY_RUN=1` to see the whole recipe walked without a model call or any spend.

> **Do not use this kickoff for a real run.** `code-fix` publishes only when a test fails
> on the old code and passes on the new code. A changelog edit has no such test, so a real
> run spends money and then refuses to publish. For a first real run, pick a small bug in a
> repository with a test suite; the [main README](../../README.md#your-first-verified-workflow) shows how.

## Prerequisites

| Requirement | Check |
|---|---|
| mini-ork installed | `mini-ork version` |
| A git repository | any one works; the dry run edits no source file |
| Python 3.11+ | `python3 --version` |

No provider key is needed for a dry run.

## Command

```bash
# From the root of any git repository. <mini-ork> is ~/.local/share/mini-ork for the
# installer, or your clone.
cp <mini-ork>/examples/01-hello-world/kickoff.md ./kickoff.md
MINI_ORK_DRY_RUN=1 mini-ork run code-fix ./kickoff.md
```

It takes a few seconds and costs nothing.

## What happens

1. The kickoff is classified as `code_fix`.
2. A run profile and a placeholder plan are written under `.mini-ork/runs/<run_id>/`.
3. Every node of the recipe is listed with the model lane it would use. None is started.
4. The run ends with `"verdict": "dry-run"` and exit code 0.

[expected-output.md](expected-output.md) shows the output of a real dry run.

`profile_status=needs_answers` is expected here. The kickoff has no `## Verification
commands` section, and mini-ork does not take a command under another heading as the proof
that a change worked.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `mini-ork: command not found` | Run the installer again, or open a new shell so `PATH` is reloaded |
| `no recipe found: code-fix` | `MINI_ORK_ROOT` points at something that is not a mini-ork checkout; unset it |
| Anything else | `mini-ork doctor` checks the setup and ends with the next command to run |
