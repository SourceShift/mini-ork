# Plugin packs

A **pack** is a directory or git repository carrying recipes, verifier scripts
and skills, plus a manifest that says what it provides. `mini-ork plugin`
installs a pack where mini-ork already looks, pins every file by SHA-256, and
lets you verify or remove it later from that lock alone.

Packs are for *content*. They are not Python entry-point plugins (see
[Difference from Python entry-point plugins](#difference-from-python-entry-point-plugins)).

## Pack layout

```
my-pack/
  mini-ork-pack.yaml        # the manifest (required, at the pack root)
  recipes/
    my-recipe/
      workflow.yaml         # every recipe dir needs this
      task_class.yaml
      artifact_contract.yaml
      prompts/…
      verifiers/check.py
  verifiers/
    extra_check.py
  skills/
    my-skill/
      SKILL.md              # every skill dir needs this
```

### Manifest

```yaml
name: my-pack              # ^[a-z][a-z0-9-]{1,47}$
version: "1.2.3"
description: What this pack adds.
provides:
  recipes:   [recipes/my-recipe]          # dirs with workflow.yaml
  verifiers: [verifiers/extra_check.py]   # files
  skills:    [skills/my-skill]            # dirs with SKILL.md
```

The validator rejects, before anything is copied:

- unknown top-level keys, or unknown keys under `provides`;
- a name that does not match `^[a-z][a-z0-9-]{1,47}$`;
- an **absolute** path;
- any path containing a `..` segment;
- a symlink (manifest entry or nested file) that resolves **outside** the pack
  root;
- a recipe dir without `workflow.yaml`, a skill dir without `SKILL.md`, or a
  verifier entry that is not a file.

A malformed manifest exits **2** and installs nothing.

## Install

```bash
mini-ork plugin install ./my-pack --yes
mini-ork plugin install https://example.com/my-pack.git --ref <sha> --yes
mini-ork plugin install my-pack          # looked up in <home>/config/plugin-index.yaml
```

Where content lands (all paths under `MINI_ORK_HOME`):

| Kind | Installed to |
|---|---|
| recipes | `<home>/recipes/<recipe dir name>/` |
| verifiers | `<home>/verifiers/<file name>` |
| skills | `<home>/config/skills/<skill dir name>/` |

`<home>/config/skills` is the directory
`mini_ork.dispatch.skill_registry.skill_source_dirs` lists for a home, and
`<home>/recipes` is the project root `mini_ork.recipes_catalog` scans, so an
installed pack is picked up with no extra wiring.

### Sources

- **Local directory** — used as-is; no commit is recorded.
- **Git URL** (`https://…`, `git@…`) — cloned with `git clone --depth 1` into a
  temp dir under the home; `--ref` selects a tag, branch or sha (a sha is
  fetched when it is not the cloned tip). The **resolved commit** is recorded
  in the lock, not the requested ref.
- **Index name** — a bare name is looked up in
  `<home>/config/plugin-index.yaml` (`{packs: {<name>: {git, ref, sha256?}}}`).
  `config/plugin-index.example.yaml` ships an empty map and documents the
  `sha256` formula.

### Review before install

Install always prints a read-only review first: pack name, version, source and
commit; the recipes and their `verifier_ref`s; and each verifier's first 40
lines. Risky commands (the same deny patterns as the recipe builder's
`risky_checks`, imported from `mini_ork.recipe_builder` — never copied) are
listed per file. **No pack code is executed** during review or install.

### Confirmation tiers

Tier comes from `<home>/config/plugins.yaml` (`tier: simple|secure`). A missing
file means `simple`. Copy `config/plugins.example.yaml` to opt in. An
unreadable file, or a tier other than `simple`/`secure`, is a config error
(exit 2) — never a silent downgrade.

**Simple** (laptop tier, no server or account):

- `--yes` confirms, or a TTY `y`;
- risky commands are printed as warnings and the install proceeds.

**Secure** (shared or hostile deployments):

- `--yes` is refused (exit 2);
- a git source must pin `--ref` to a **full 40-hex commit sha** (exit 2
  otherwise);
- an index entry carrying `sha256` must match the pack's canonical digest
  (exit 1 on mismatch);
- the typed pack **name** confirms;
- any risky command in a verifier **blocks** the install (exit 1).

The canonical digest used by `sha256` is the SHA-256 of sorted
`<posix-relative-path>\0<sha256-of-file>\n` lines over every provided file. The
same formula is documented in `config/plugin-index.example.yaml`.

### Ownership, `--replace` and `--allow-shadow`

- An existing target that this pack's lock entry does **not** list is
  **foreign**: the install is refused (exit 1). `--replace` moves the old
  content to `<home>/plugin-backups/<name>-<UTC ts>/` and proceeds.
- A recipe id that shadows an engine recipe (`mini_ork.recipes_catalog`) needs
  `--allow-shadow`; without it the install is refused.
- Backups are kept after a successful `--replace` and restored on rollback.

### Atomicity and rollback

Everything is staged into a temp dir under the home, then moved into place.
Each installed recipe is then run through the same check as
`mini-ork recipes check` (`mini_ork.cli.recipes.check_recipe`). On any error the
whole install is rolled back: placed files are deleted and anything replaced is
restored from `plugin-backups/`. Exit code **1**.

## Lock file

`<home>/plugins.lock.json`, mode **0600**, written atomically (write to a temp
file, then `os.replace`):

```json
{
  "my-pack": {
    "version": "1.2.3",
    "source": "./my-pack",
    "commit": "<sha or null>",
    "installed_at": "2026-11-29T12:00:00Z",
    "files": {
      "recipes/my-recipe/workflow.yaml": "<sha256>",
      "verifiers/extra_check.py": "<sha256>"
    }
  }
}
```

Every installed file is keyed by its POSIX path relative to the home, with the
SHA-256 of its bytes.

## list, verify, remove

```bash
mini-ork plugin list [--json]
mini-ork plugin verify [<name>] [--json]
mini-ork plugin remove <name>
```

- `list` reads the lock and prints each pack's version, file count and source.
- `verify` re-hashes every locked file; exit **0** clean, **1** on drift or a
  missing file, naming the offending path.
- `remove <name>` deletes exactly the locked files whose hash still matches. A
  **modified** file is kept and reported (exit 1), and the lock entry is
  removed either way. Empty directories are pruned, except the roots
  (`recipes/`, `verifiers/`, `config/skills/`).

## Difference from Python entry-point plugins

`mini_ork/plugins.py` discovers Python **entry points** — importable callables
that extend behaviour from installed packages. Packs do not run Python at all:
they are declarative content (recipes, verifier scripts, skills) copied into the
directories the runtime already reads, with an integrity lock. Use a pack to
share a recipe or skill; use an entry-point plugin to ship new Python behaviour.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | blocked install, lock drift, or a failed recipe check |
| 2 | usage error or invalid configuration |
