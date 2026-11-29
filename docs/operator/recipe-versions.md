# Recipe versions: diff and roll back a published recipe

Every commit of a generated recipe keeps the previous tree. That makes the
question "what changed, and can I put it back?" answerable without a separate
version store — the history is already on disk under the mini-ork home
(`$MINI_ORK_HOME`, normally `<project>/.mini-ork`).

## The life cycle on disk

```
<home>/recipe-drafts/<id>/                 generated, not yet published
<home>/recipes/<id>/                        current  — the one a run uses
<home>/recipe-backups/<id>-<UTC-ts>/        previous — saved by each commit
```

1. **Draft.** `mini-ork recipes new "<description>"` renders a spec into
   `recipe-drafts/<id>/`. It carries an extra `draft.json` sidecar; nothing is
   published yet. Re-drafting replaces the draft dir.
2. **Published (current).** `recipes new --commit` promotes the draft into
   `recipes/<id>/` atomically. If a recipe already lived there, it is renamed
   aside to `recipe-backups/<id>-<YYYYMMDDTHHMMSSZ>/` first, so a crash mid-way
   never leaves you without a working recipe.
3. **Backup.** Old copies accumulate in `recipe-backups/`. They are **never
   pruned automatically** — not by commit, not by rollback, and no command
   deletes them. Every commit and every rollback adds one. A recipe edited
   weekly for a year with a few `prompts/`, `verifiers/` and YAML files per
   tree is small, but it is unbounded: check the directory's disk use
   (`du -sh <home>/recipe-backups`) if you commit frequently, and remove
   directories you no longer need by hand. Only `current` is ever read by a
   run.

Each tree is identified by `tree_sha256`: the SHA-256 over the sorted
`relpath\0sha256(file)\n` lines of every file in it. `__pycache__` is skipped;
`recipe.spec.json` is included. Two versions with the same hash are
byte-identical.

## Commands

All four accept `--json`. Exit codes: `0` ok, `1` a failed rollback/check or an
unknown version, `2` usage error or an unsafe recipe id.

```bash
# Current plus every backup, newest first, with a content hash.
mini-ork recipes versions <id> [--json]

# Unified diff between two versions (a is "before", b defaults to current).
mini-ork recipes diff <id> <a> [<b>] [--json]

# Restore a backup (default: newest); save current as a new backup first.
mini-ork recipes rollback <id> [--to <version>] [--yes] [--json]

# For every draft: new, changed or same relative to what is published.
mini-ork recipes drafts [--json]
```

A recipe id must be a single directory name. `../x`, `a/b`, `..` and the empty
string are rejected with exit 2 — a lookup must not read or replace a directory
outside the recipe tree.

### `diff` and binary files

`diff` renders every text file present in either version with
`a/<version>/<path>` and `b/<version>/<path>` headers. A file that is binary
(contains a NUL byte or is not valid UTF-8) and differs is reported on one line
as `binary differs: <path> (a/<a> vs b/<b>)` instead of raising.

### `rollback` is reversible and checked

Rollback never deletes the state you had before it ran, and an `ok: false`
result always means the published tree is unchanged:

1. The requested backup is copied to a staging directory beside the published
   tree and run through the same structural gate as `mini-ork recipes check`,
   **before anything published is touched**. If the candidate fails — a corrupt
   `workflow.yaml`, a dangling `prompt_ref`, or a check that raises — the result
   is `ok: false` with the findings and the published recipe is left exactly as
   it was.
2. Only when the check passes is the current published tree renamed to a fresh
   backup (`<id>-<UTC-ts>`, disambiguated with `-2`, `-3`, … if a backup with
   that second already exists), and the staged candidate renamed into place.
   Those are two back-to-back renames, so a concurrent run never finds a
   half-copied tree.
3. If the result cannot be recorded in the audit log, the swap is undone and the
   saved current tree is put back — a rollback that is not audited is not
   published.

A rollback to `current` is a no-op error. Every rollback that resolves to an
existing backup is appended to the audit log.

### The audit log

```
<home>/audit/recipe-versions.jsonl      mode 0600
```

One JSON object per line:

```json
{"at": "...", "recipe": "<id>", "restored": "<version>",
 "backup_of_previous": "<version>", "ok": true}
```

The file is created `0600` on first write and re-asserted `0600` on every
append. It records *that* a rollback happened and which trees were involved — it
does not store file contents, so the backups remain the source of truth.

## Two tiers

The tier is read from `<home>/config/recipe-builder.yaml` (`tier: simple` or
`tier: secure`); a missing file is the simple tier. The same commands work in
both; only the confirmation rule differs.

**Simple tier (default, laptop).** No config, no server, no credentials.
Rollback proceeds with `--yes`, or interactively on a TTY where `y`/`yes` or the
typed recipe id confirms. Without either it exits 1 without touching anything —
it never silently discards a recipe.

```bash
mini-ork recipes rollback my-recipe --yes
```

**Secure tier (shared or hostile deployment).** `--yes` is **refused with exit
2 before any work is done**: a non-interactive flag must not be able to rewrite
a published recipe. A rollback requires an interactive terminal and the operator
typing the recipe id exactly.

```yaml
tier: secure
```

```bash
mini-ork recipes rollback my-recipe      # prompts: type the recipe id
```

On a non-TTY (CI, a pipe) a secure rollback exits 1 before reading the tree.
Both tiers fail closed: a missing or invalid `tier` value is an error, never a
silent downgrade to simple.
