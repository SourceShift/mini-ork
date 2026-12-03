# mini-ork as a plugin of every harness — integration surfaces, gaps, build order

> **Status 2026-12-03: shipped as v0.12.0.** §1–§6 are the pre-release analysis
> and are kept as written; where the build diverged from a sketch below, §8
> (what landed) is authoritative. The §1 table's right-hand columns describe
> the tree at `c444f340`, before the release.
>
> Research note, 2026-12-02. Every "exists" claim below names the file that
> implements it; every host-format claim was checked against that host's own
> source or reference docs on this date (Context7: `/openai/codex`,
> `/websites/code_claude`, `/google-gemini/gemini-cli`,
> `/websites/opencode_ai_plugins`). Host formats drift; re-verify before shipping.

## 0. The question, and the one-line answer

Today mini-ork drives harnesses: `codex`, `claude`, `opencode` and gateway
lanes are **workers** under the loop (`config/providers.yaml`, kinds
`codex-native`, `anthropic-native`, `opencode-native`, …). The question is the
other direction: how does mini-ork become a **feature inside** an existing
project or an existing agent harness, so that the people already living in
Claude Code, Codex, Cursor, Gemini CLI, OpenCode, VS Code, GitHub or a Python /
Node app can call the verified loop without adopting mini-ork's CLI first.

**Answer:** the engine already exposes every seam a plugin needs (an MCP server
that can start, watch and stop runs; ACP; A2A; a REST API; a `--json` CLI
contract; Python entry-point plugins; content packs with a marketplace index;
Claude-compatible hook scripts; a SKILL.md). What is missing is **packaging and
publication**, not capability. Nearly all of the ecosystem work is thin
adapters plus five publish steps, and one plugin directory can serve Claude
Code, Codex and Cursor at once because Codex reads `.claude-plugin/plugin.json`
as a fallback manifest.

```
          TODAY (one direction)                 ECOSYSTEM (both directions)

   ┌────────────┐  lanes   ┌────────────┐     ┌────────────┐ plugin  ┌────────────┐
   │  mini-ork  │ ───────► │ claude CLI │     │ Claude Code│ ──────► │            │
   │   loop     │ ───────► │ codex CLI  │     │ Codex      │ ──────► │  mini-ork  │
   │            │ ───────► │ opencode   │     │ Cursor     │ ──────► │   engine   │
   └────────────┘          └────────────┘     │ Gemini CLI │ ──────► │            │
                                              │ OpenCode   │ ──────► │  (MCP ·    │
                                              │ VS Code    │ ──────► │   ACP ·    │
                                              │ Zed        │ ──────► │   A2A ·    │
                                              │ GitHub CI  │ ──────► │   REST ·   │
                                              │ Python app │ ──────► │   SDK)     │
                                              │ Node app   │ ──────► │            │
                                              └────────────┘         └─────┬──────┘
                                                                           │ lanes
                                                                           ▼
                                                                     claude · codex · …
```

## 1. What already exists (verified in the tree at `c444f340`)

| Surface | Entry point | Code | Built | Published |
|---|---|---|---|---|
| Workspace in any repo | `mini-ork onboard` / `init` → `.mini-ork/` | `mini_ork/cli/onboard.py`, `init.py` | yes | n/a |
| Installer | `curl … install.sh \| sh` → `~/.local/share/mini-ork` (git clone) | `install.sh`, `scripts/full_install.py` | yes | yes (raw GitHub) |
| Python package | `pip install mini-ork` (name, extras, `mini-ork-python` script) | `pyproject.toml` | yes | **no** — `pypi.org/pypi/mini-ork` answers 404 |
| Python SDK | `MiniOrk().run(RunRequest(...))`, primitives, `RecipeBuilder`, `ExtensionRegistry` | `mini_ork/client.py`, `extensions.py`, `docs/PYTHON-SDK.md` | yes | with the package |
| Python entry-point plugins | group `mini_ork.plugins`, `PluginContext` → node handlers, gate evaluators, routing policies, subcommands, workspace + shared-drive backends, `register_provider_kind` | `mini_ork/plugins.py`, `dispatch/providers.py:968` | yes | with the package |
| Content packs (recipes · verifiers · skills) | `mini-ork plugin install\|pack\|search\|info\|list\|verify\|remove`, `mini-ork-pack.yaml`, `plugins.lock.json`, remote indexes | `mini_ork/packs.py`, `plugin_index.py`, `docs/operator/plugins.md` | yes | **no public index** (`config/plugins.yaml` ships `indexes: []`) |
| MCP server (read) | `mini-ork mcp-context`: list_runs, run_detail, learnings, cost, lanes, describe_recipe, list_automations, workspaces, recipe_guide, get_recipe_spec, draft_recipe, draft_kickoff, propose_automation | `mini_ork/mcp_context/server.py` | yes | n/a |
| MCP server (control) | `--control` or `MO_MCP_CONTROL=1` adds list_recipes, **start_run**, run_status, wait_for_run, stop_run, certify | same, `cli/mcp_context_cmd.py` | yes | n/a |
| MCP steering | `mini-ork-mcp-steering` → `get_operator_steering(run_id, role)` | `mini_ork/steering/mcp_server.py`, `mcp/steering.json` | yes | n/a |
| MCP shim for secrets | `mini-ork mcp launch\|proxy <name>` resolves `${VAR}` from the vault at spawn | `mini_ork/cli/mcp_cmd.py`, `dispatch/mcp_registry.py` | yes | n/a |
| OpenAPI → MCP | `mini-ork mcp import-openapi` | `mini_ork/dispatch/openapi_mcp.py` | yes | n/a |
| ACP agent | `mini-ork acp` (Zed Agent Panel, any ACP client) | `mini_ork/acp/`, `acp_orchestrator/` | yes | n/a |
| Zed wiring | `mini-ork zed setup\|status\|uninstall` (backup, dry-run, lenient JSONC) | `mini_ork/cli/zed_cmd.py`, `docs/ZED.md` | yes | n/a |
| VS Code extension | thin client over `mini-ork serve` (REST + SSE + PTY), Dispatch Console renders the engine's page spec | `extensions/vscode/` v0.2.1, publisher `sourceshift` | yes (.vsix) | **no** — Marketplace item 404 |
| GitHub Action | composite; allowlist `fallbacks`, `security-scan`, `certify`, `eval-report`; SARIF upload; refuses `run` by design | `action.yml`, `docs/operator/github-action.md` | yes | usable by path; no Marketplace listing / release pin documented |
| A2A | `/a2a`, `/.well-known/agent-card.json`, scoped keys `mini-ork apikeys create --scope recipe:<id>` | `mini_ork/a2a/`, `docs/operator/a2a.md` | yes | n/a |
| REST | `mini-ork serve` (FastAPI, `app.openapi()` → generated schema) | `mini_ork/web/app.py`, `control.py:launch_run` | yes | n/a |
| Work intake | GitHub / Jira / Linear / local tickets → threads → runs; webhook `POST /api/v1/intake/{source}` | `mini_ork/intake/`, `pm/`, `docs/operator/work-intake.md` | yes | n/a |
| Chat | Discord, Slack, Telegram transports | `mini_ork/integrations/` | yes | n/a |
| Events out | `MINI_ORK_ON_EVENT` command hook, SSE `/api/v1/stream`, WebSocket, OTel | `docs/EVENT-HOOKS.md`, `otel_export.py` | yes | n/a |
| Claude Code hooks | scope-enforce (PreToolUse Edit/Write), subagent-spawn (PreToolUse Task), subagent-stop, subagent-prefetch (UserPromptSubmit) | `hooks/*.sh` | yes | **manual wiring only** — no `hooks.json`, each header says "OPT-IN, not auto-wired" |
| Agent skill | `skills/mini-ork/SKILL.md` (safe-usage contract), `skills/wizard/SKILL.md` | `skills/` | yes | **not discoverable**: `skill_source_dirs` reads `<root>/.agents/skills`, and `.agents/skills/` holds no mini-ork skill |
| Team deploy | Compose (simple), Compose + Caddy + OpenBao or Helm (secure) | `deploy/`, `docs/operator/deploy.md` | yes | no published image named in the docs |

Reading the two right-hand columns (as of `c444f340`; every row below was closed
by v0.12.0 except PyPI and the VS Code Marketplace, see §8): the engine is done; the **distribution is
not**. Five surfaces are built and unpublished (PyPI, VS Code Marketplace, a
public pack index, Action release pin, container image), and the two agent-side
surfaces (hooks, skill) exist but are not wired into any host's native plugin
format.

## 2. The host plugin formats (verified 2026-12-02)

| Host | Manifest | Can bundle | Install command | Note |
|---|---|---|---|---|
| **Claude Code** | `.claude-plugin/plugin.json` — `name`, `version`, `skills` (dirs), `agents`, `commands`, `hooks` (path to hooks.json), `mcpServers` (uses `${CLAUDE_PLUGIN_ROOT}`), `lspServers`, `userConfig` | skills · hooks · MCP · agents · commands | `claude plugin marketplace add <owner/repo \| git url \| path>` then `/plugin install <name> --marketplace <owner/repo>` (one command since v2.1.275) | marketplace file `.claude-plugin/marketplace.json` beside it, `plugins: [{name, source: "./"}]` publishes from the plugin's own repo |
| **Codex** | `.codex-plugin/plugin.json` — `name`, `skills: "./skills"`, `mcpServers: "./.mcp.json"`, `hooks: "./hooks.json"`, `apps`, `interface` | skills · hooks · MCP · apps | `codex plugin marketplace add <path \| owner/repo --ref \| url --sparse>`; `config.toml [plugins] "<plugin>@<marketplace>"` | **Discoverable manifest paths in order: `.codex-plugin/plugin.json`, `.claude-plugin/plugin.json`, `.cursor-plugin/plugin.json`** (`codex-rs/exec-server-protocol/src/protocol.rs`). Marketplace file: `.agents/plugins/marketplace.json`, sources `local` and `git-subdir`. Skill roots: `<repo>/.agents/skills`, `~/.agents/skills` |
| **Cursor** | `.cursor-plugin/plugin.json` | same family | — | Known only through Codex's fallback list; verify Cursor's own schema before shipping |
| **Gemini CLI** | `gemini-extension.json` — `name` (must equal dir name), `version`, `description`, `mcpServers` (`${extensionPath}`), `contextFileName` (default `GEMINI.md`), `excludeTools` | MCP · context file · commands | `gemini extensions install <github url \| path> [--ref]` | listed on geminicli.com/extensions |
| **OpenCode** | npm package exporting a plugin module (event hooks: `tool.execute.before`, …) | JS hooks · tools; MCP via `opencode.jsonc` | `opencode plugin add <npm \| github:owner/repo \| git+ssh …>`; `opencode.jsonc` `plugins: [...]` | a thin package: register the MCP server, forward events to `MINI_ORK_ON_EVENT` |
| **VS Code** | VSIX (`extensions/vscode/package.json`) | UI · terminal · REST client | Marketplace / `code --install-extension` | built, not published |
| **Zed** | `settings.json` `agent_servers` + `context_servers` | ACP + MCP | `mini-ork zed setup` | done |
| **GitHub** | `action.yml` | CI gates | `uses: SourceShift/mini-ork@<tag>` | pin to a release tag (`v0.11.0` exists) |
| **Any agent platform** | A2A agent card | one skill per recipe | `POST /a2a` with a scoped key | done |
| **Python app** | `pip install mini-ork` + entry points | everything | — | needs the PyPI release |
| **Node / TS app** | — | — | — | **nothing**: consumers shell out through hand-written wrappers today |

The decisive fact is in the Codex row: **one plugin root with a
`.claude-plugin/plugin.json`, a `hooks.json`, a `.mcp.json` and a `skills/`
directory is a valid plugin for Claude Code and for Codex, and (pending
verification) for Cursor.** Gemini CLI needs one more file in the same root.
That is one directory, three or four hosts, zero new orchestration code.

## 3. Target shape: one engine, one wire contract, thin adapters

```
                           ┌──────────────────────────────────────────┐
                           │              mini-ork engine              │
                           │  classify → plan → execute → verify → …  │
                           └───────────────┬──────────────────────────┘
                                           │  the wire contract (OSS, versioned)
          ┌───────────────┬────────────────┼────────────────┬───────────────┐
          ▼               ▼                ▼                ▼               ▼
   MCP (context+control)  ACP           REST + OpenAPI    A2A card       CLI --json
          │               │                │                │               │
   ┌──────┴──────┐  ┌─────┴─────┐   ┌──────┴──────┐  ┌──────┴─────┐  ┌──────┴──────┐
   │ agent plugin│  │ Zed       │   │ VS Code ext │  │ Dify, ADK, │  │ Python SDK  │
   │ Claude Code │  │ any ACP   │   │ @mini-ork/  │  │ LangGraph, │  │ MiniOrk()   │
   │ Codex       │  │ client    │   │  client (TS)│  │ Nexent …   │  │ entry-point │
   │ Cursor      │  └───────────┘   └─────────────┘  └────────────┘  │  plugins    │
   │ Gemini CLI  │                                                   └─────────────┘
   │ OpenCode    │
   └─────────────┘
```

Rules that keep this cheap and honest:

1. **Adapters contain no orchestration.** The VS Code extension already states
   the precedent ("a thin client: it does not reimplement any orchestration").
   Every adapter talks to the engine over one of the five contract surfaces.
2. **Adapters are not framework scope.** `GOVERNANCE.md` limits the framework
   to the loop and primitives; adapters live beside `extensions/vscode/`, not
   inside `mini_ork/`. The only core additions are `onboard` writer commands
   (the Zed pattern) and manifest files.
3. **The contract is the open-core seam.** `docs/decisions/20261025-open-core-boundary.md`
   lists the public contract layer (schemas, Python protocols, local HTTP,
   entry-point loading, certificate). Host adapters and packs are adoption
   surface → OSS. The hosted console, tenancy and billing stay in the private
   layer. The same ADR already requires the private repo to depend on
   `mini-ork==X.Y.Z` **from PyPI** — so the PyPI release is a prerequisite
   the project has already committed to.
4. **Secrets never enter a manifest.** Host manifests name a command, not a
   token. The `mini-ork mcp launch <name>` shim exists for exactly this: the
   registry resolves `${VAR}` from the vault at spawn time. Reuse it in every
   `.mcp.json` the plugin ships.
5. **Control is opt-in.** The plugin's default MCP entry runs `mcp-context`
   read-only. A second, clearly named entry (`mini-ork-control`) adds
   `--control`; a host user enables it deliberately. A plugin that can spend
   money on install is the GitHub Action's refused-`run` problem in another
   coat.

## 4. The gaps, surface by surface

### 4.1 One agent-plugin root (Claude Code · Codex · Cursor · Gemini CLI)

Make the repository root the plugin root (Claude's `source: "./"` convention),
so the existing `hooks/` and `skills/` move nowhere and `${CLAUDE_PLUGIN_ROOT}`
resolves to the checkout.

```
mini-ork/
  .claude-plugin/
    plugin.json          name, version (equal to mini_ork/version.py, pinned by test),
                         skills: ["./skills"], hooks: "./hooks/agent-hooks.json",
                         mcpServers: "./mcp.json"  — ONE read-only server, `mini-ork mcp-context`.
                         Run control is deliberately absent from every manifest (see §3 rule 5);
                         `mini-ork hosts setup --control` adds `mini-ork-control` per host.
    marketplace.json     {name: "mini-ork", owner, plugins: [{name: "mini-ork", source: "./"}]}
  .codex-plugin/
    plugin.json          same content in Codex's shape (skills/mcpServers/hooks as paths);
                         optional — Codex falls back to .claude-plugin/plugin.json
  .agents/
    plugins/marketplace.json   Codex marketplace: {plugins: [{name: "mini-ork", source: {source: "local", path: "."}}]}
    skills/mini-ork -> ../../skills/mini-ork   symlinks, so the engine's skill root sees the shipped skills (see 4.2)
    skills/wizard   -> ../../skills/wizard
  gemini-extension.json        name: "mini-ork", the same single server, contextFileName: "GEMINI.md"
  hooks/
    agent-hooks.json           wraps the four scripts: PreToolUse(Edit|Write) scope-enforce,
                               PreToolUse(Task) subagent-spawn, SubagentStop, UserPromptSubmit prefetch
    *.sh                       unchanged
```

Two things to settle while writing `agent-hooks.json`:

- The hooks read `MINI_ORK_RUN_DIR` / `MINI_ORK_DISPATCH_ID` and are no-ops
  when a session was not launched by a mini-ork worker. Keep that behaviour:
  a plugin user who installs the hooks in a plain session must see no change
  until a run owns the session.
- `subagent-prefetch.sh` talks to ContextNest. It must stay silent when
  ContextNest is absent (its header promises this; pin it with a test once the
  hook is shipped through a manifest).

Install, after this lands, is one line per host:

```bash
claude plugin marketplace add SourceShift/mini-ork && /plugin install mini-ork --marketplace SourceShift/mini-ork
codex plugin marketplace add SourceShift/mini-ork --ref v0.12.0
gemini extensions install https://github.com/SourceShift/mini-ork --ref v0.12.0
```

### 4.2 The skill is in the wrong directory

`mini_ork/dispatch/skill_registry.py:59` resolves skills from
`<run>/config/skills`, `<home>/config/skills` and `<root>/.agents/skills` —
the last one "so a skill written once serves both the editor and every node",
and it is also Codex's repo-scoped skill root. `skills/mini-ork/SKILL.md` is in
none of them. Link it from `.agents/skills/mini-ork` (a symlink into `skills/`,
which every host scans by default and which the skills pack copies) and the
skill reaches Codex sessions, Zed, every lane, and the plugin manifest in 4.1
with no further work. Today a Codex session in
a repo that vendors mini-ork has never seen the safe-usage contract.

### 4.3 `mini-ork onboard --with claude,codex,cursor,gemini,vscode`

`onboard.py:43` had `COMPONENTS = ("contextnest", "zed")` (shipped: `claude`, `codex`,
`gemini`; `cursor` and `vscode` were not built — no CLI to drive). Each new component
is a writer command in the `zed_cmd.py` mould: resolve the launcher's absolute
path, back up the target file, refuse an unparseable one, `--dry-run`,
`status`, `uninstall`. Targets:

| Component | Writes |
|---|---|
| `claude` | `~/.claude/settings.json` → `extraKnownMarketplaces` / plugin enable, or simply runs `claude plugin marketplace add` when the CLI is present |
| `codex` | `~/.codex/config.toml` `[plugins]` entry + `~/.agents/plugins/marketplace.json` local source |
| `gemini` | `gemini extensions install <checkout>` |
| `cursor` | project `.cursor/mcp.json` entry (verify Cursor's plugin format first) |
| `vscode` | `code --install-extension sourceshift.mini-ork` once published |

For a host without a CLI on `PATH` the step reports `skipped`, as the Zed
component does today.

### 4.4 Publish what is already built (no code)

| Channel | Step | Why it unblocks the rest |
|---|---|---|
| PyPI | trusted publishing from `release.yml` under the name `mini-ork` (free: the index answered 404). Note: the wheel's console script is `mini-ork-python` (the SDK facade); the `mini-ork` launcher, recipes and config come from a checkout via `install.sh`, so the host plugins require the launcher on PATH, not the wheel | the open-core ADR's exact-pin rule for the private layer; the SDK for Python consumers |
| VS Code Marketplace | `vsce publish` as `sourceshift` (the publisher id is already in `package.json`) | the extension is the only GUI for people who will not open a terminal |
| GitHub Action | already tag-pinned in `docs/operator/github-action.md` (bumped to `@v0.12.0` at release); optional Marketplace listing from `action.yml` branding, which needs the Developer Agreement accepted by a person | CI users copy the snippet; a floating `@main` would be a supply-chain hole |
| Pack index | host `https://miniork.dev/packs/index.yaml` (the `packs:` map `plugin_index.py` already fetches, HTTPS, 1 MiB cap, sha256-pinned) and ship it as the default in `config/plugins.example.yaml` | third-party recipes become `mini-ork plugin install <name>`; this is the supply side of the ecosystem |
| Container image | push the `deploy/` image to GHCR and name it in `docs/operator/deploy.md` | team installs, A2A hosts, the Node client in 4.6 |

### 4.5 Gemini CLI and OpenCode

- **Gemini CLI**: `gemini-extension.json` at the repo root (4.1) plus
  `contextFileName: "AGENTS.md"` so the existing context map is the extension's
  context. Nothing else to build.
- **OpenCode**: a small npm package `opencode-mini-ork` whose plugin module (a)
  registers the `mini-ork mcp-context` server and (b) forwards OpenCode tool
  events to `MINI_ORK_ON_EVENT` so a run launched from OpenCode shows up in
  `run_events` like any other. Publish on npm; users run
  `opencode plugin add opencode-mini-ork`.

### 4.6 A Node / TypeScript client

Node consumers that embed mini-ork today shell out through hand-written
wrappers around `bin/mini-ork run` and parse the `--json` line themselves.
`mini-ork serve` is FastAPI and already builds an OpenAPI schema
(`mini_ork/web/app.py:168`), so a generated client is cheap:

- `@mini-ork/client`: generated from `/openapi.json` (REST) plus a typed
  wrapper for the CLI `--json` result contract (`mini_ork_result={…}`) for
  the no-server case.
- Lives under `extensions/node/` (adapter, not framework), published on npm,
  versioned with the engine.

### 4.7 Embedding mini-ork as a feature of an existing product

The pattern a consumer application already runs in production, stated in
vendor-neutral terms:

```
consumer repo
  .mini-ork/                      a MIRROR of the engine at a pinned sha (never a fork)
  <consumer>/miniork-config/      the consumer's lane policy (agents.yaml, providers.yaml),
                                  re-applied after every re-vendor
  <consumer>/private-recipes/     recipes the engine must not know about
  scripts/dispatch.sh             exports MINI_ORK_HOME, MO_TARGET_CWD, the consumer's
                                  typecheck/test commands, then `exec mini-ork run`
```

Two of those four pieces are what the engine already ships a mechanism for:

- **Private recipes → a pack.** The consumer symlinks its recipe directories
  into `.mini-ork/recipes/` and self-heals the links after each re-vendor.
  `mini-ork plugin install ./private-recipes --yes` does the same with a
  SHA-pinned lock, `plugin verify` drift detection and clean removal, and
  survives a re-vendor because it writes under `MINI_ORK_HOME`, not into the
  engine tree. The symlink code can be deleted.
- **Engine pin → a PyPI pin.** Once 4.4 lands, "mirror at a sha + re-vendor
  script" becomes `mini-ork==X.Y.Z` in the consumer's lock file, which is the
  exact mechanic the open-core ADR prescribes for the private layer.

The pieces the engine does not and should not absorb: the consumer's lane
policy (policy, not mechanism — stays with the consumer) and its
typecheck/test commands (`MINI_ORK_TYPECHECK_CMD`, `MINI_ORK_TEST_CMD`, already
env knobs).

## 5. Build order — one kickoff each, cheapest first

*(As planned on 2026-12-02; §8 records what each line became.)*

Each line is sized for one `mini-ork run framework-edit <kickoff>` (one
deliverable per kickoff; an oversized kickoff produces a hollow plan).

| # | Kickoff | Code? | Unlocks |
|---|---|---|---|
| P0 | Publish: PyPI `mini-ork`, `vsce publish`, Action tag pin in docs, GHCR image, `uv tool install` in README | no | every later phase; the open-core pin rule |
| P1 | Link `skills/mini-ork` and `skills/wizard` from `.agents/skills/`; add `hooks/agent-hooks.json` wrapping the four scripts | 2 symlinks + 1 file | Codex + Zed + lanes see the skill; hooks become manifest-installable |
| P2 | `.claude-plugin/{plugin,marketplace}.json`, `.codex-plugin/plugin.json`, `.agents/plugins/marketplace.json`, `gemini-extension.json`; a test that every manifest path exists | manifests + 1 test | Claude Code, Codex, Gemini CLI install in one line |
| P3 | `onboard --with claude,codex,gemini` writer commands (Zed pattern: backup, dry-run, status, uninstall) | ~3 small modules | `mini-ork onboard` wires every harness on the machine |
| P4 | Public pack index at miniork.dev + default entry in `plugins.example.yaml`; publish the first two packs from the engine's own recipes | config + hosting | the supply side |
| P5 | `extensions/node/` `@mini-ork/client` generated from `/openapi.json` + `--json` wrapper | new adapter | Node consumers drop bash wrappers |
| P6 | `opencode-mini-ork` npm plugin; Cursor manifest after schema verification | new adapter | the remaining two harnesses |

P0 through P2 need no new orchestration code and could land in one week. P3
onward each stands alone.

## 6. Decisions to take before P2

1. **Repo root as plugin root, or `plugins/agent/` as a sub-tree?** Root is
   simplest (Claude's `source: "./"`, Gemini's name-equals-directory rule,
   `${CLAUDE_PLUGIN_ROOT}` = checkout) and keeps `hooks/` in place. The cost is
   four manifest files at the top level. Recommendation: root.
2. **Does the plugin ship the control MCP entry at all?** Yes, as a separately
   named server a user enables on purpose; never as the default. Same stance
   as the Action's refusal to run paid commands from a workflow input.
3. **Version source.** Manifests carry a `version`; the engine's is
   `mini_ork/version.py`. Either generate the manifests at release
   (`RELEASING.md` step) or test that they agree. Recommendation: a test,
   because a stale manifest version is exactly the drift the project has had
   with hand-maintained copies before.

## 7. What this is not

- Not a hosted product. `ROADMAP.md` keeps the SaaS out of scope here; the
  console and tenancy belong to the private layer per the open-core ADR.
- Not a new protocol. MCP, ACP, A2A, OpenAPI and PyPI entry points are the
  whole wire; a host that speaks none of them is out of scope until it does.
- Not a reason to grow `mini_ork/`. Everything above is a manifest, a writer
  command, a generated client or a publish step.

## 8. Status — 2026-12-02, same day

| # | Kickoff | Landed as |
|---|---|---|
| P0 | Publish | `release.yml` gained a trusted-publishing PyPI job (skipped until the repository variable `PYPI_PUBLISH` is `true`, i.e. until the pending publisher exists on pypi.org) and a GHCR image job; the Action was already pinned to a tag in `docs/operator/github-action.md`. **Still a person's step:** the pending publisher on pypi.org, the org's public-packages policy for GHCR, the Azure DevOps PAT for `vsce publish`, `npm login` for the two packages. See the release table below. |
| P1 | Skill + hooks | `.agents/skills/{mini-ork,wizard}` symlinks (the skill stays canonical in `skills/`, which every host scans by default); `hooks/agent-hooks.json`; three hook scripts made executable |
| P2 | Manifests | `.claude-plugin/`, `.codex-plugin/`, `.cursor-plugin/`, `.agents/plugins/marketplace.json`, `gemini-extension.json` + `GEMINI.md`, `mcp.json`; `tests/unit/test_host_plugin_manifests_py.py`; `claude plugin validate .` and `gemini extensions validate .` pass |
| P3 | onboard | `mini-ork hosts setup\|status\|uninstall` runs each host's own CLI (idempotent, `--dry-run`, `--control` opt-in); `onboard --with claude,codex,gemini` |
| P4 | Pack index | `--path` / `path:` subdirectory sources in the engine; `packs/index.yaml` + `packs/mini-ork-skills` in this repo (a separate packs repository was not created in this session; the index moves there unchanged when it exists) |
| P5 | TS client | `extensions/node` (`@mini-ork/client`): REST typed from `openapi.json`, CLI `--json` parser |
| P6 | OpenCode · Cursor | `extensions/opencode` (`opencode-mini-ork`); the Cursor manifest is present and follows Cursor's published layout, install not exercised (no Cursor CLI here) |

Decisions taken as recommended in §6: repo root is the plugin root; control is a separately
named opt-in server everywhere (Claude/Codex/Gemini via `hosts setup --control`, OpenCode via
`MINI_ORK_OPENCODE_CONTROL=1`); manifest versions are pinned to `mini_ork/version.py` by test.

Live install smoke on the author's machine, from a local checkout
(`mini-ork hosts setup --source ~/ps/mini-ork --yes`):

| Host | Result |
|---|---|
| Claude Code | installed and enabled; `claude plugin details` lists 2 skills, 3 hook events, the `mini-ork` MCP server (plus the checkout's dev `.mcp.json` servers — the local-source caveat in `docs/operator/host-plugins.md`) |
| Gemini CLI | linked and enabled (`gemini extensions list` shows `mini-ork`) once `--consent` is passed |
| Codex | from the **GitHub** marketplace source: installed and enabled (`codex plugin list` → `mini-ork@sourceshift installed, enabled 0.12.0`). From a **local-folder** marketplace source `codex plugin add` hung with no output (also with `--json`, no TTY, `RUST_LOG=debug`, logged in) — `hosts setup` says so when given a local `--source`; install Codex from GitHub. |

### Release — v0.12.0, 2026-12-03

Tag `v0.12.0` → `517ec30d` (PR #240 squash-merged by the maintainer). Release run
47090427998: every CI job green; `mini_ork-0.12.0-py3-none-any.whl` (4.3 MB, 698
files, carries `acp_orchestrator/prompt.md` and `gates/probes/`) and the sdist are
attached to https://github.com/SourceShift/mini-ork/releases/tag/v0.12.0.

| Channel | State |
|---|---|
| GitHub release | published |
| GHCR `ghcr.io/sourceshift/mini-ork:0.12.0` / `:0.12` / `:latest` | pushed, **private**: the SourceShift org disallows public packages (Settings → Packages → Package creation → Public), and the package's "Public" radio is disabled until that is enabled. Flip the org setting, then the package visibility. |
| PyPI | job skipped by design: no pending publisher yet; `PYPI_PUBLISH` unset |
| npm (`@mini-ork/client`, `opencode-mini-ork`) | built and tested, not published: no npm session on the release machine |
| VS Code Marketplace | not published: no Azure DevOps PAT |
| Claude Code / Codex / Gemini CLI | install from GitHub verified on the maintainer's machine at 0.12.0 |

