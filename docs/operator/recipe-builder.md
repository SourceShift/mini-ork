# Recipe builder — describe a workflow, get a graded recipe draft

`mini-ork recipes new` turns a plain-language description into a validated,
graded recipe draft. It is the terminal/CI counterpart of the IDE's `/recipe
new`; both ride on the same `mini_ork.recipe_author` core (`guide`,
`validate_spec`, `draft`, `commit_draft`), so a recipe drafted in one place is
the same kind of recipe the other produces.

```
mini-ork recipes new "<description>" [--from-file F] [--answers FILE]
                     [--lane LANE] [--commit] [--yes] [--test] [--json]
```

## The flow

1. **Describe.** Pass a description as an argument or as a UTF-8 text file
   (`--from-file`). Exactly one of the two, never both.
2. **Ask (optional).** A model turns the description into a spec. When the
   input, the steps, or "what proves success" are ambiguous it may return 1–3
   short questions instead. On a TTY those are asked interactively; headless
   runs stop with exit code 3 and the questions (see below).
3. **Validate and repair.** The spec is checked with
   `recipe_author.validate_spec`. Errors are fed back to the model as a repair
   prompt for up to two rounds; an unrepaired spec ends `invalid`.
   A reply that is not one JSON object with exactly one of `questions` / `spec`
   gets the same treatment: the builder quotes back the start of the bad reply
   (at most 2,000 characters) under a marked heading and asks the model to
   return valid JSON. This reply repair draws from the same `max_repair_rounds`
   budget, so a model cannot spend unbounded calls alternating between
   unparseable and invalid output. If the budget is exhausted the recipe ends
   `invalid` with the parse error in its findings; the builder never aborts the
   run with a parse exception.
4. **Draft and grade.** A valid spec is rendered to `<home>/recipe-drafts/<id>/`
   and graded. Nothing is written into `<home>/recipes/` yet.
5. **Review.** Every verifier step's `check` command is printed verbatim,
   along with the draft id, grade, files written, warnings, risky checks and
   model cost. A generated verifier runs that command with `shell=True` later,
   so this is the moment to read it.
6. **Commit (optional).** `--commit` promotes the draft into the recipe tree,
   subject to the tier rules below. `--test` (only with `--commit`) then runs
   the committed recipe's `examples/basic/kickoff.md` with
   `MINI_ORK_DRY_RUN=1`.

## Two tiers, one config file

The tier is read from `<home>/config/recipe-builder.yaml`, key `tier`. With no
file the **simple** tier is used. Copy
[`config/recipe-builder.example.yaml`](../../config/recipe-builder.example.yaml)
to get a documented starting point. An unknown `tier` value is a hard error
(exit 2) — it fails closed rather than silently picking a tier.

| | simple (default) | secure |
|---|---|---|
| `--commit --yes` | commits | **refused**, exit 2 |
| interactive typed recipe id | commits | commits |
| non-interactive `--commit` | blocked (exit 1) unless `--yes` | blocked, exit 1 |
| risky verifier check | warning only | **blocks the commit**, exit 1 |

The secure-tier refusals do not depend on the draft, so they happen **before
any model call** — a secure `--commit --yes` (`secure tier commits need a
typed confirmation; drop --yes`, exit 2) and a non-interactive secure
`--commit` (`secure tier commits need an interactive terminal`, exit 1) are
both decided from the flags and the tier alone, and no cent is spent on a
draft that can never be committed. An invalid `tier` value is likewise
reported (exit 2) before drafting. The post-draft checks below still run for
an interactive secure commit: risky verifier checks block it, then typing the
recipe id confirms it.

The secure tier exists because a generated verifier's `check` runs with
`shell=True` in a later run. Typing the recipe id is the operator's
confirmation that they read the command the tool printed. The secure tier never
auto-commits, whatever the flags, and refuses a command matching a deny pattern
(`curl`, `wget`, `nc`, `ncat`, `ssh`, `scp`, `rsync`, `sudo`, `eval`,
`rm -rf /`, `rm -rf ~`, `chmod 777`, `base64 -d`, `base64 --decode`, `| sh`,
`| bash`, `/dev/tcp`). `pytest`, `ruff`, `grep`, `test -f` and `python -m ...`
are not risky.

## Headless use and exit code 3

CI and SSH sessions have no TTY, so questions cannot be answered interactively.
Run once, read the questions, and re-run with an answers file:

```console
$ mini-ork recipes new "audit a SQL migration"
More information is needed before a recipe can be drafted:
  - Which file should the audit read?
  - What proves the audit succeeded?
Re-run with --answers FILE (a JSON object of question -> answer).
$ echo '{"Which file should the audit read?": "db/migrations/0042.sql"}' > answers.json
$ mini-ork recipes new "audit a SQL migration" --answers answers.json --json
```

`--json` prints one object. For a draft it has the keys `status`, `draft_id`,
`grade`, `files`, `checks`, `risky`, `warnings`, `cost_usd`, `model_calls`; for
the questions state it is exactly `{"status": "needs_answers", "questions":
[...]}`.

## Exit codes

| code | meaning |
|---|---|
| 0 | drafted, and committed / tested when asked |
| 1 | `invalid` (including an unrepaired non-JSON reply), or the commit was blocked by the tier rules |
| 2 | usage error, or a `ValueError` (bad lane / tier config), or a secure-tier `--commit --yes` refusal |
| 3 | `needs_answers` — re-run with `--answers FILE` |
| 4 | `dispatch_failed` — the model lane could not be reached |

## Lanes and the IDE

The lane defaults to the `planner` lane in the effective `agents.yaml`. With no
planner lane configured and no `--lane`, the builder fails closed (exit 2): it
never guesses a lane, because a guessed lane spends money on the wrong model.

The IDE's `/recipe new` (in `mini_ork/acp/agent.py`) and the `draft_recipe` MCP
tool call the same `mini_ork.recipe_author` functions. This CLI adds the
prompt/parse/repair loop and the tier-gated commit around that shared core; it
does not fork or replace it.
