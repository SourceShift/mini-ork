# providers use / roles: pick which lane does a role, from one command

## Goal

The IDE's first-run tour (mini-ork-ui `src/welcome.rs`, step "Choose your
agents") shows which coding agents are installed, but nothing can set which one
writes the code. The roles that decide it (`implementer`, `worker`, …) live
under `lanes:` in the team template `<home>/config/agents.yaml`, merged with the
per-user overlay (`$MINI_ORK_AGENTS`, else `<home>/config/agents.local.yaml`) by
`mini_ork/dispatch/agents_config.py` (`personal_path`, `merge`,
`effective_path`). Today the only way to change a role is to hand-edit YAML.

Add two verbs to `mini-ork providers` so an IDE button can set a role and the
tour can show the current mapping. This slice is the CLI plus tests; the IDE
wiring is done separately in mini-ork-ui.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/cli/providers.py`

Both verbs accept `--home <dir>` (the IDE appends it to every command) and
otherwise resolve the home the way the rest of this module does
(`MINI_ORK_HOME`, else `.mini-ork`). Reuse `agents_config` for paths, loading
and merging; do not write a second YAML merge.

**`mini-ork providers roles [--json] [--home H]`**

- Prints the effective `lanes:` map: the template merged with the overlay.
- Text: one `<role>  <lane>` line per role, sorted by role.
- JSON: `{"ok": true, "lanes": {<role>: <lane>, …}, "overlay": "<path>" | null}`.
- Exit 0; a malformed overlay is exit 2 with the loader's message on stderr.

**`mini-ork providers use <lane> [--role ROLE …] [--home H] [--json]`**

- Roles default to `implementer` and `worker` when no `--role` is given;
  `--role` may repeat.
- `<lane>` must resolve through the provider registry
  (`mini_ork.dispatch.providers.resolve_provider`, the same lookup `status`
  relies on). An unknown lane exits 2 with `unknown lane '<lane>'` on stderr and
  writes nothing.
- Target file: `$MINI_ORK_AGENTS` when set (it must already exist, exactly as
  `agents_config.personal_path` requires), else
  `<home>/config/agents.local.yaml`, created with its parent directory when
  missing.
- Load the existing overlay (missing or empty → `{}`), set
  `lanes.<role> = <lane>` for each role, keep every other key and role, and
  write it back with `yaml.safe_dump(…, sort_keys=False)`. Write atomically: a
  temp file in the same directory, then `os.replace`. A new file is mode 0644;
  an existing file keeps its mode.
- Never modify the team template `agents.yaml`.
- After writing, compare model families with `agents_config.lane_families`:
  when the effective `reviewer` lane is in the same family as `<lane>`, print
  `note: reviewer <reviewer-lane> is in the same model family (<family>) as
  <lane>` to stderr. The exit code stays 0.
- Text output: `<roles joined by ", "> → <lane> (<overlay path>)`.
  JSON output: `{"ok": true, "lane": "<lane>", "roles": [...], "path":
  "<overlay path>", "same_family_reviewer": true|false}`.
- Add both verbs to `_USAGE`.

### 2. `tests/unit/test_providers_use.py` (new)

Hermetic: a `tmp_path` home with its own `config/agents.yaml` template
(`lanes: {implementer: sonnet, worker: sonnet, reviewer: opus}`), `MINI_ORK_HOME`
and `MINI_ORK_AGENTS` set or cleared with `monkeypatch`, lanes taken from the
repository's committed `config/providers.yaml` (`codex`, `sonnet`, `opus`).
Call `providers.main([...])` and read stdout/stderr with `capsys`.

1. `use codex` writes `implementer` and `worker` = `codex` into
   `agents.local.yaml` and keeps an existing unrelated overlay key.
2. `use opus --role planner --role spec_reviewer` sets only those two roles.
3. `use no-such-lane` exits 2, and the overlay file is neither created nor
   changed.
4. With `MINI_ORK_AGENTS` pointing at an existing file, `use codex` writes that
   file and leaves `<home>/config/agents.local.yaml` absent.
5. `roles --json` after `use codex` reports `implementer: codex`,
   `reviewer: opus`, and the overlay path.
6. `use sonnet --json` reports `same_family_reviewer: true` and prints the note;
   `use codex --json` reports `false` and prints no note.
7. The template `config/agents.yaml` is byte-identical after every `use`.

## Scope

Only these files change: `mini_ork/cli/providers.py`,
`tests/unit/test_providers_use.py`. No other file.

## Verification

1. `python3 -m pytest -q tests/unit/test_providers_use.py`
2. `python3 -m pytest -q tests/unit/test_provider_setup_py.py tests/unit/test_lane_conformance.py`
3. `python3 -m ruff check --select F,E9 mini_ork/cli/providers.py tests/unit/test_providers_use.py`
4. `H=$(mktemp -d) && mkdir -p "$H/config" && cp config/agents.yaml "$H/config/" && bin/mini-ork providers use codex --home "$H" --json && bin/mini-ork providers roles --home "$H" --json`
   — exits 0 and the second JSON shows `"implementer": "codex"`.

## Done when

1. `providers use <lane>` sets `implementer` and `worker` (or the given
   `--role`s) in the per-user overlay, keeps every other overlay key, and never
   touches the team template.
2. An unknown lane exits 2 and writes nothing.
3. `providers roles` prints the effective role → lane map, as text and JSON.
4. A same-family reviewer is reported on stderr and in JSON, without failing.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.
