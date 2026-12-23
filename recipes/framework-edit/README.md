# framework-edit

Makes one change to mini-ork itself and leaves a diff for a person to review. It does
not apply the diff to your checkout and does not commit it.

```bash
mini-ork run framework-edit kickoff.md
```

## How it works

```text
planner -> code_impact_lens, prior_art_lens ------------> implementer
        -> spec_test_author -> spec_test_preflight ----->

implementer -> static_check_verifier, test_verifier,
               kickoff_contract_verifier, spec_test_verifier
            -> reviewer -> publisher
```

A failed check, or a reviewer who asks for changes, sends its findings back to the
implementer for up to two rounds. If the check still fails after that, `rollback` runs.

[`workflow.yaml`](workflow.yaml) holds the exact nodes, edges and model lanes; which model
a lane runs on is set in `config/agents.yaml`.

## What has to pass

| Check | What it does |
|---|---|
| `static_check_verifier` | Static checks on the changed files |
| `test_verifier` | Applies the diff to a copy of the repo and runs tests there |
| `kickoff_contract_verifier` | Runs what the kickoff itself declared: its required artifacts and its measurement command. A kickoff that declares neither passes unchanged |
| `spec_test_verifier` | Runs the blind spec tests against the change, and fails when one of them was edited or removed after their author finished |
| `reviewer` | A model reads the diff and the check results. It can block the change, but it cannot turn a failed check into a pass |

The blind spec tests are written from the kickoff alone, by another model lane than the
implementer's, before the implementer starts. `spec_test_preflight` first runs them on the
unchanged code and sends them back to their author once if a test is broken in itself.

## What you get

In the run folder (`${MINI_ORK_RUN_DIR}`):

- `framework-edit.diff`: the proposed change
- `verdict.json`: `files_changed`, `tests_pass`, `static_pass` and `pass`

Read the diff, then apply it yourself. When a run fails, the diff, the verdict, the lens
reports and the logs stay in the run folder, and the isolated worktree is discarded.

`mini-ork rsi-cycle` uses this recipe as one step and can merge its result; see
[docs/operator/rsi-cycle.md](../../docs/operator/rsi-cycle.md).

## Compared with other recipes

- [`code-fix`](../code-fix/README.md) fixes a bug in any repository and commits the result
  when its checks pass.
- [`recursive-self-improve`](../recursive-self-improve/README.md) looks for the next thing
  to improve by itself and repeats.
