# opencode-mini-ork

mini-ork inside [OpenCode](https://opencode.ai). The plugin registers the
mini-ork MCP server with OpenCode at startup, so the agent can read runs,
learnings, cost, lanes and recipes, describe a recipe before proposing one, and
draft kickoffs. It is a thin adapter: no orchestration is reimplemented here.

## Install

```bash
opencode plugin opencode-mini-ork          # or add "opencode-mini-ork" to plugins in opencode.jsonc
```

The engine is separate and must be on `PATH`:

```bash
curl -fsSL https://raw.githubusercontent.com/SourceShift/mini-ork/main/install.sh | sh
mini-ork version
```

A project is a mini-ork workspace when it has `.mini-ork/` (`mini-ork init`);
without one every tool answers `{"error": …}` rather than failing OpenCode.

## What it registers

| Server | Command | Default |
|---|---|---|
| `mini-ork` | `mini-ork mcp-context` | on — **read-only** |
| `mini-ork-control` | `mini-ork mcp-context --control` | off — set `MINI_ORK_OPENCODE_CONTROL=1` in OpenCode's environment |

Run control (`start_run`, `stop_run`, `certify`, `wait_for_run`) is deliberately
a separate server you enable on purpose, the same posture as the Claude Code,
Codex and Gemini CLI plugins (`docs/operator/host-plugins.md` in the mini-ork
repository). A server you already configured under either name is left as is;
the plugin fills gaps and never overwrites.

## Secrets

None. The read-only server needs no key; provider keys stay in mini-ork's own
`<home>/config/secrets.local.sh` or vault.

## Develop

```bash
npm install
npm test        # tsc + node --test
```

The version tracks the engine's (`mini_ork/version.py`).
