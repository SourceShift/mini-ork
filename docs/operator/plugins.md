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
- any **symlink** — the provided entry itself, a directory or a file inside it,
  whether it points inside or outside the pack. The error names the symlink's
  pack-relative path (for example
  `recipes/x/leak is a symlink; packs may not contain symlinks`);
- a recipe dir without `workflow.yaml`, a skill dir without `SKILL.md`, or a
  verifier entry that is not a file.

A malformed manifest exits **2** and installs nothing.

## Discover

```bash
mini-ork plugin search [TERM] [--json] [--refresh]
mini-ork plugin info <name> [--json]
```

`search` lists every pack the merged index knows about: the local
`<home>/config/plugin-index.yaml` first, then each remote index in
`<home>/config/plugins.yaml` in declared order. The text output has one header
row and one row per pack, in the printed order `NAME`, `VERSION`, `PIN`,
`SOURCE`, `DESCRIPTION`:

```
NAME                         VERSION      PIN       SOURCE                                   DESCRIPTION
```

`PIN` is `pinned` when a full-sha `ref` **and** a `sha256` are both set, and
`unpinned` otherwise. A `TERM` filters the listing, case-insensitively, on the
name, the description and the tags. A pack already in
`<home>/plugins.lock.json` is marked with its installed version. `--json`
emits a list of objects with the same fields, unmodified. Text output escapes
control characters and line breaks in every displayed field, so a third-party
index cannot inject an ANSI sequence or forge an extra line; JSON encoding
already escapes them, so `--json` stays raw.

`info <name>` prints the winning entry and the index it came from. An unknown
name exits **2**, as does a malformed entry.

`--refresh` re-fetches the remote indexes instead of using a cache younger than
one hour. Without a cache and without a reachable server, `--refresh` exits
non-zero with a one-line error; a normal listing falls back to the cache (see
"Shared indexes").

## Shared indexes

A team or community index is a YAML file with the same `packs:` mapping as the
local index, served over HTTPS. Declare it in `<home>/config/plugins.yaml`:

The public index is `packs/index.yaml` in the mini-ork repository, served raw
from GitHub; every pack it lists lives under `packs/<name>/` there and is
reached through the entry's `path`:

```yaml
indexes:
  - url: https://raw.githubusercontent.com/SourceShift/mini-ork/main/packs/index.yaml
```

Then `mini-ork plugin search` lists it and `mini-ork plugin install mini-ork-skills`
installs the first pack (the mini-ork and wizard skills). Adding a pack is a pull
request against `packs/`: a directory with a `mini-ork-pack.yaml` and one index
entry; `mini-ork plugin pack` prints the digest the entry needs.

```yaml
indexes:
  - url: https://example.com/mini-ork-index.yaml
    sha256: "<hex digest of the fetched bytes>"
```

- **Fetching.** HTTPS only; plaintext `http` is accepted for loopback hosts
  (`127.0.0.1`, `::1`, `localhost`) and refused everywhere else. Redirects are
  not followed, the body is capped at 1 MiB and the timeout is 15 s.
- **Pinning per tier.** In the **simple** tier `sha256` is optional; when it is
  given, a mismatch refuses that index. In the **secure** tier every remote
  index must pin `sha256`, and a missing pin or a mismatch is a config error.
  The pin is the SHA-256 of the fetched index *bytes*, not a pack digest. A
  secure install still requires the entry's full-sha `ref` and checks the pack's
  own `sha256`, exactly as before.
- **Caching.** Fetched bytes are cached at
  `<home>/cache/plugin-index/<sha256(url)>.yaml` (mode **0600**, written
  atomically) with a sibling `.meta.json` recording `fetched_at`. A cache
  younger than one hour is used without a network round-trip unless
  `--refresh` is given. A failed fetch falls back to the cache and prints a
  notice with the cache's age on stderr.
- **Precedence.** The local `plugin-index.yaml` is read first, then remote
  indexes in declared order; the first definition of a name wins. The simple
  tier reports a later duplicate as `shadowed by <index>`; the secure tier makes
  a duplicate name across indexes a config error. A *malformed* entry still
  claims its name: a later index cannot fill the gap, so `info`/`install` for
  that name exit **2** with the malformed entry's error instead of silently
  resolving the later definition (which could be a different git source).

## Publish a pack

Turn recipes, skills and verifiers already in your home into a distributable
pack:

```bash
mini-ork plugin pack ./my-pack \
  --name my-pack --version 1.2.3 \
  --description "What this pack adds" \
  --recipe my-recipe --skill my-skill --verifier ./checks/extra.py
```

- **Sources.** Recipes are copied from `<home>/recipes/<id>` (a directory with
  `workflow.yaml`), skills from `<home>/config/skills/<name>` (a directory with
  `SKILL.md`), and verifiers from the paths given. The pack's `provides` lists
  exactly those items.
- **Refusals.** A symlink anywhere in an item, a non-empty `OUT_DIR`, an
  unknown item or an invalid `--name` is refused, and no manifest is written.
- **Output.** It prints the pack's `canonical_digest` and a ready-to-paste index
  entry (`git`, `ref`, `sha256`, plus description/version). It also runs the
  risky-command scan and prints any hit as a warning, so you can see what a
  secure-tier installer would block.

Publishing is a pull request: push the pack directory to a git repository, then
open a pull request against the index repository adding your entry under
`packs:`. Fill in `git` with the repository URL and `ref` with the commit you
tested (the secure tier requires a full 40-hex sha). The `sha256` is the digest
`plugin pack` printed, which is also what `canonical_digest` recomputes at
install time.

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

### Where verifiers land

A pack's **top-level** `verifiers/` files install to
`<home>/verifiers/<file name>`. `mini-ork plugin verify` only re-hashes the
locked files there; it does not run them. `mini-ork verify <artifact-path>` is
what actually runs them: a recipe-less global verifier is resolved from
`<home>/verifiers` (or the engine root's `verifiers/`).

Recipe execution resolves a node's `verifier_ref`
**relative to the recipe directory**, so a pack should ship a recipe's verifiers
inside that recipe (for example `recipes/<name>/verifiers/check.py`) and
reference it by that relative path. A `verifier_ref` can also reach a top-level
install with `..` or an absolute path, but doing so couples the recipe to the
install layout; keeping the verifier in the recipe is more portable. The review
prints one `note:` line per top-level verifier saying the same; install
behaviour itself is unchanged.

### Sources

- **Local directory** — used as-is; no commit is recorded.
- **Git URL** (`https://…`, `git@…`) — cloned with `git clone --depth 1` into a
  temp dir under the home; `--ref` selects a tag, branch or sha (a sha is
  fetched when it is not the cloned tip). The **resolved commit** is recorded
  in the lock, not the requested ref.
- **Index name** — a bare name is looked up in
  `<home>/config/plugin-index.yaml` (`{packs: {<name>: {git, ref, sha256?, path?}}}`).
  `config/plugin-index.example.yaml` ships an empty map and documents the
  `sha256` formula.
- **Subdirectory of a source** — `--path packs/<name>` (or `path:` on an index
  entry) names the directory inside a git or local source that holds the
  manifest, so one repository can publish many packs. The path is relative to
  the source root and may not contain `..`; a path that is not a directory of
  the source, or holds no manifest, exits **2** naming the path. The lock
  records it (`"path"`) and the source as `<url>#<path>`.

### Review before install

Install always prints a read-only review first: pack name, version, source,
commit and tier; the recipes and their `verifier_ref`s; and each verifier's
first 40 lines. Risky commands (the same deny patterns as the recipe builder's
`risky_checks`, imported from `mini_ork.recipe_builder` — never copied) are
listed per file in one of three forms, so the warning refers to a real source:

- `file:line: <the line>` — a hit on one line;
- `file: spec check: <command>` — a risky `check:` string in a
  `recipe.spec.json`, which has no source line, so the command itself is shown;
- `file: <pattern> (spans lines; …)` — a pattern only the whole-file pass
  found, because no single line contains it.

**No pack code is executed** during review or install.

Markdown files (`.md`) under a provided recipe or skill are split into code
(fenced, indented and inline spans) and prose. A fence indented with tabs, or
spaces and tabs counted as tab stops of four, is a code fence like any other.

In the **secure** tier, markdown **code** blocks on every deny pattern — a
fenced, indented or inline command split across lines is caught by a
whole-file pass too — while **prose** blocks only on a *compound* pattern, one
that is a command in itself: `rm -rf /`, `rm -rf ~`, `chmod 777`, `base64 -d`,
`base64 --decode`, `| sh`, `| bash`, `/dev/tcp`, and the
`download-and-execute` rule. That rule is a single line carrying both a network
fetch (`curl`, `wget`, `fetch`, `Invoke-WebRequest`, `iwr`) and an execution
indicator — a pipe into an interpreter (optionally through `sudo`), `iex` /
`Invoke-Expression`, `eval`, `source <(`, `bash <(`, `sh -c "$(`, or a
fetch-to-file followed by `&&` / `;` and an interpreter or `chmod +x`. So
`curl … | sudo bash`, `wget -O x … && bash x`, `eval "$(curl …)"` and
`source <(curl …)` all block in the secure tier, while prose that only mentions
a fetch word or only mentions an interpreter stays clean. A prose mention of a
**single-word** pattern (`curl`, `wget`, `nc`, `ncat`, `ssh`, `scp`, `rsync`,
`sudo`, `eval`) is an advisory `note:` line, so a SKILL.md that says "this
skill never needs sudo or ssh" installs. The whole file is still scanned as one
string, so a compound pattern split by a soft line break (`rm -rf` / `/`,
`chmod` / `777`) blocks.

In the **simple** tier risky code warns and every prose mention is an advisory
`note:` line; a code command split across fenced lines is still a warning.

### Confirmation tiers

Tier comes from `<home>/config/plugins.yaml` (`tier: simple|secure`). A missing
file means `simple`. Copy `config/plugins.example.yaml` to opt in. An
unreadable file, or a tier other than `simple`/`secure`, is a config error
(exit 2) — never a silent downgrade.

**Simple** (laptop tier, no server or account):

- `--yes` confirms, or a TTY `y`;
- risky code is printed as warnings and the install proceeds; risky prose in a
  markdown file is an advisory `note:` and never blocks.

**Secure** (shared or hostile deployments):

- `--yes` is refused (exit 2);
- a git source must pin `--ref` to a **full 40-hex commit sha** (exit 2
  otherwise);
- an index entry carrying `sha256` must match the pack's canonical digest
  (exit 1 on mismatch);
- the typed pack **name** confirms;
- any risky command **blocks** the install (exit 1), except a bare-word
  mention in markdown prose (see "Review before install"). The scan covers:
  - every verifier — a top-level `verifiers/` file and every file a recipe's
    `verifier_ref` resolves to inside the recipe directory;
  - every skill script — a file under a provided skill whose name ends in
    `.py`, `.sh` or `.bash`, or which carries an executable bit;
  - every recipe script — a file under a provided recipe whose name ends in
    `.py`, `.sh` or `.bash`, or which carries an executable bit;
  - every `check:` string in a recipe's `recipe.spec.json`;
  - every markdown file (`.md`) under a provided recipe or skill: code blocks
    on every pattern, **prose** only on a compound pattern.

The canonical digest used by `sha256` is the SHA-256 of sorted
`<posix-relative-path>\0<sha256-of-file>\n` lines over exactly the files the
manifest **provides** — not every file in the pack (`mini-ork-pack.yaml` itself
is not part of it). Reproduce it from the docs snippet below, which is also
mirrored in `config/plugin-index.example.yaml`:

<!-- digest-snippet begin -->
```python
import hashlib
from pathlib import Path

import yaml

root = Path(globals().get("pack_dir", "path/to/pack"))
manifest_path = root / "mini-ork-pack.yaml"
provides = (
    (yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {})
    .get("provides")
    or {}
)
files = set()
for kind in ("recipes", "verifiers", "skills"):
    for entry in provides.get(kind) or []:
        base = root / entry
        if base.is_file():
            files.add(base)
        elif base.is_dir():
            files.update(p for p in base.rglob("*") if p.is_file())
lines = sorted(
    (p.relative_to(root).as_posix(), hashlib.sha256(p.read_bytes()).hexdigest())
    for p in files
)
h = hashlib.sha256()
for rel, digest in lines:
    h.update(f"{rel}\0{digest}\n".encode("utf-8"))
print(h.hexdigest())
```
<!-- digest-snippet end -->

### Ownership, `--replace` and `--allow-shadow`

- An existing target that this pack's lock entry does **not** list is
  **foreign**: the install is refused (exit 1). `--replace` moves the old
  content to `<home>/plugin-backups/<name>-<UTC ts>/` and proceeds.
- A recipe id that shadows an engine recipe (`mini_ork.recipes_catalog`) needs
  `--allow-shadow`; without it the install is refused.
- Backups are kept after a successful `--replace` and restored on rollback.

### Atomicity and rollback

Everything is staged into a temp dir under the home, then moved into place one
file at a time — only the files the validator accepted, never a copied tree, so
a symlink cannot be smuggled in by the copy step. Each installed recipe is then
run through the same check as `mini-ork recipes check`
(`mini_ork.cli.recipes.check_recipe`). On any error the whole install is rolled
back: placed files are deleted and anything replaced is restored from
`plugin-backups/`. Exit code **1**.

### Upgrades

Installing a newer version of an already-installed pack reconciles the two file
lists:

- a file the previous version installed that the new version no longer provides
  is **removed** if its current SHA-256 still matches the lock;
- the same file is **kept and reported** when it has been edited locally, so a
  user's changes are never silently destroyed;
- the new lock entry lists only the new version's files.

## Lock file

`<home>/plugins.lock.json`, mode **0600**, written atomically (write to a temp
file, then `os.replace`). `install` and `remove` hold an exclusive
`fcntl.flock` on `<home>/plugins.lock.json.lock` for the whole
read-modify-write, so concurrent commands serialize instead of losing an entry.
On a platform without `fcntl` the write is still atomic but not cross-process
serialized.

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
