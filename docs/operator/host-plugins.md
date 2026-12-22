# Host plugins — mini-ork inside Claude Code, Codex, Cursor and Gemini CLI

The repository root is a plugin. Four manifests at the top level describe the
same three things to four harnesses, so one checkout, one marketplace entry and
one release serve all of them:

| Host | Manifest it reads | Marketplace file |
|---|---|---|
| Claude Code | `.claude-plugin/plugin.json` | `.claude-plugin/marketplace.json` |
| Codex | `.codex-plugin/plugin.json` (falls back to the Claude and Cursor manifests) | `.agents/plugins/marketplace.json` |
| Cursor | `.cursor-plugin/plugin.json` (discovers `skills/` and `mcp.json` by convention) | — |
| Gemini CLI | `gemini-extension.json` | — (installs from the git URL) |

What they point at:

| Component | File | What it does in the host |
|---|---|---|
| MCP server | `mcp.json` → `mini-ork mcp-context` | runs, learnings, cost, lanes, recipes, drafts — **read-only** |
| Skills | `skills/mini-ork`, `skills/wizard` | the safe-usage contract and the onboarding wizard, as a skill the host loads on demand |
| Hooks | `hooks/agent-hooks.json` → the four scripts in `hooks/` | scope enforcement and subagent lineage **when a mini-ork run owns the session**; no-ops otherwise |
| Context | `GEMINI.md` (Gemini CLI only; the others use the skill) | what the server offers and the three rules that prevent damage |

`mini_ork/dispatch/skill_registry.py` reads project skills from
`<root>/.agents/skills`, which is also Codex's repo-scoped skill root and the
directory Zed reads. `.agents/skills/mini-ork` and `.agents/skills/wizard` are
symlinks into `skills/`, so the skill written once is seen by every lane, by
Zed, by a Codex session in a repo that vendors mini-ork, and by the plugin.

## Prerequisite

The plugin ships **no engine**. `mini-ork` must be on `PATH`:

```bash
curl -fsSL https://raw.githubusercontent.com/SourceShift/mini-ork/main/install.sh | sh
mini-ork version
```

A project is a mini-ork workspace when it has `.mini-ork/` (`mini-ork init`).
Without one, every MCP tool answers `{"error": …}` rather than failing the
host.

## Install

```bash
# Claude Code
claude plugin marketplace add SourceShift/mini-ork
claude plugin install mini-ork@sourceshift

# Codex
codex plugin marketplace add SourceShift/mini-ork
codex plugin add mini-ork@sourceshift

# Gemini CLI
gemini extensions install https://github.com/SourceShift/mini-ork
```

Or let mini-ork run those for every host it finds on `PATH`:

```bash
mini-ork hosts setup                 # install the plugin into claude / codex / gemini
mini-ork hosts status                # what each host reports
mini-ork hosts uninstall             # take it back out
mini-ork hosts setup --dry-run       # print the commands, run nothing
mini-ork hosts setup --host codex    # one host only
```

From a local checkout instead of GitHub (development): `mini-ork hosts setup
--source /path/to/mini-ork`. Gemini CLI links a local path
(`gemini extensions link`), so edits show up without reinstalling.

Claude Code and Codex take the whole marketplace directory as the plugin, so a
working checkout would ship its gitignored state with it: `.mini-ork/` run
artifacts (12–17 GB per install on a dev machine — this is what looked like
`codex plugin add` hanging on a local-path marketplace) and a dev `.mcp.json`,
which Claude Code loads as the plugin's own MCP servers, tokens and all. So
`hosts setup` stages a local source first: it copies the files git would commit
(`git ls-files --cached --others --exclude-standard`, so uncommitted edits are
included) into `~/.mini-ork/host-source` (`MINI_ORK_HOST_SOURCE_DIR` overrides)
and adds that directory as the marketplace. Re-run `hosts setup --source` after
an edit to refresh the staged copy. For these two hosts, a source that is not a
git checkout is refused, and so is a non-empty directory at the staging path that
`hosts setup` did not create. `--dry-run` names the staging path and copies
nothing.

The hosts prompt before installing, so pass `-y` (claude `-y`, gemini
`--consent`) when nothing is attached to a terminal, which `hosts setup --yes`
does.

`mini-ork onboard` offers the same as the `claude`, `codex` and `gemini`
components, on when the CLI is present and selectable with
`--with claude,codex,gemini` or `--no-claude` / `--no-codex` / `--no-gemini`.

Cursor: the manifest is present and validates against Cursor's published
layout (`skills/*/SKILL.md`, `mcp.json`, `.cursor-plugin/plugin.json`), but no
Cursor CLI was available to exercise an install, so `hosts setup` does not
drive Cursor yet. Copy or clone the repository into
`~/.cursor/plugins/local/mini-ork/`.

## OpenCode and Node

Two more hosts are packages rather than manifests, under `extensions/`:

| Package | Host | What it does |
|---|---|---|
| `opencode-mini-ork` (`extensions/opencode`) | OpenCode | registers the read-only `mini-ork` MCP server at startup; `MINI_ORK_OPENCODE_CONTROL=1` adds `mini-ork-control`; never overwrites a server you configured |
| `@mini-ork/client` (`extensions/node`) | any Node / TypeScript program | the `mini-ork serve` REST API typed from its OpenAPI schema, and the CLI `--json` result contract — for a product that embeds mini-ork rather than a person who drives it |

Both carry the engine's version and are published to npm by a maintainer (`RELEASING.md`).

## Packs for a home that does not vendor the repo

A project that only has `.mini-ork/` and the engine on `PATH` gets the same skills through the
public pack index. Declare that index in `<home>/config/plugins.yaml` first
(`docs/operator/plugins.md`, "Shared indexes"), then run
`mini-ork plugin install mini-ork-skills`.

## Run control is opt-in

The shipped server is read-only on purpose: a plugin that could start paid
runs the moment it is installed is the same hole the GitHub Action closes by
refusing `run` from a workflow input. Control is a second server you add by hand,
with a name that says what it is. Its 12 tools are `list_recipes`, `start_run`,
`run_status`, `wait_for_run`, `stop_run`, `certify`, `workspaces`, `recipe_guide`,
`get_recipe_spec`, and three that only propose something for you to confirm:
`draft_recipe`, `propose_automation` and `draft_kickoff`.

```bash
mini-ork hosts setup --control       # adds mini-ork-control to every host found
# or per host:
claude mcp add --scope user mini-ork-control -- mini-ork mcp-context --control
codex  mcp add mini-ork-control -- mini-ork mcp-context --control
gemini mcp add -s user mini-ork-control mini-ork mcp-context --control
```

`start_run` sets `MO_TARGET_CWD` to the project root, so a run from the host
operates on the user's checkout, never on the plugin's directory.

## What the hooks do, and when they do nothing

| Event | Script | Behaviour |
|---|---|---|
| `PreToolUse` on `Edit`/`Write` | `scope-enforce.sh` | denies an edit outside the run's `scope-manifest.json`; **allows everything** when no `MINI_ORK_RUN_DIR` / `MINI_ORK_DISPATCH_ID` is set |
| `PreToolUse` on `Task` | `subagent-spawn.sh` | records the spawn in `subagent_runs`, linked to the owning run |
| `SubagentStop` | `subagent-stop.sh` | closes that row |
| `UserPromptSubmit` | `subagent-prefetch.sh` | fetches ContextNest atoms for the first turn; silent when ContextNest is absent |

A host that has the plugin but is not running under a mini-ork worker sees no
change. Each script exits `{"continue": true}` on every failure path; a hook
that cannot do its job never blocks the user.

Commands in `hooks/agent-hooks.json` use the shell form with
`"${CLAUDE_PLUGIN_ROOT}"` quoted, the variable both Claude Code and Codex
export (Codex also sets `PLUGIN_ROOT` and substitutes `${…}` before running).

## Secrets

A manifest names a command, never a token. The read-only server needs no key.
Provider keys stay in `<home>/config/secrets.local.sh` or the vault; the
`mini-ork mcp launch <name>` shim exists for MCP servers that do need one
(`docs/ZED.md`, "MCP servers inside Zed").

## How this is tested

`tests/unit/test_host_plugin_manifests_py.py` pins: every manifest's `version`
equals `mini_ork/version.py`; every `./…` path resolves inside the repo; the
hooks file carries the `"hooks"` wrapper, names every shipped script exactly
once, and each script is executable; `mcp.json` ships exactly one server,
`mini-ork mcp-context`, without `--control`, env or headers; no manifest or
marketplace mentions `--control`; the `.agents/skills` links resolve and
`load_skills` finds `mini-ork` and `wizard` from the repo root.

Validate against the hosts themselves from a checkout:

```bash
claude plugin validate .
gemini extensions validate .
```

## Release

Bump `mini_ork/version.py` and the four manifests together; the test refuses a
mismatch. Hosts that pin a ref install the tag (`codex plugin marketplace add
SourceShift/mini-ork --ref v0.12.0`, `gemini extensions install … --ref
v0.12.0`); Claude Code tracks the marketplace.
