# mini-ork — context for the host agent

You are running inside an agent harness that has the mini-ork extension
installed. mini-ork is a task operating system for agents: it takes a goal,
picks a **recipe** (a graph of agent nodes), runs each node on a **model lane**,
**verifies** the result with checks the agents cannot game, publishes only what
passed, and learns from every run. Every verdict comes from what the code did
when it ran, not from a model's opinion of its own output.

## What the extension gives you

An MCP server named `mini-ork` (the `mini-ork mcp-context` command). By default
it is **read-only**:

| Tool | Use it to |
|---|---|
| `list_runs`, `run_detail`, `run_status` | see what ran, what it produced, what failed |
| `learnings` | failure-mode gradients and patterns learned from verified runs |
| `cost` | spend by day |
| `lanes` | which model lanes exist and their families |
| `list_automations`, `workspaces` | scheduled work and open task worktrees |
| `describe_recipe`, `get_recipe_spec`, `recipe_guide` | understand a recipe before proposing one |
| `draft_kickoff`, `draft_recipe`, `propose_automation` | draft, never run |

Starting, stopping and certifying runs (`start_run`, `stop_run`, `certify`,
`wait_for_run`) exist only when the operator has deliberately enabled the
control server (`mini-ork mcp-context --control`). If those tools are absent,
do not try to work around it; tell the operator how to enable them:
`mini-ork hosts setup --control` or `gemini mcp add -s user mini-ork-control mini-ork mcp-context --control`.

## Prerequisites you can check

- `mini-ork` must be on `PATH` (installed by `install.sh`, see the README).
  If the MCP server fails to start, that is the first thing to check:
  `mini-ork version`.
- A project is a mini-ork workspace when it has a `.mini-ork/` directory
  (`mini-ork init` creates one). Without it every tool answers with an
  `{"error": ...}` object rather than failing.

## The three rules that prevent real damage

These come from the mini-ork skill (`skills/mini-ork/SKILL.md`); every serious
failure mode comes from breaking one of them.

1. **cwd / target isolation.** A model lane runs git operations in its working
   directory. Runs must target the user's repository, never a mini-ork
   framework checkout. `start_run` already sets `MO_TARGET_CWD` to the project
   root; do not point a run at this extension's own directory.
2. **Install / root isolation.** `MINI_ORK_ROOT` is the engine install;
   `MINI_ORK_HOME` is where state lives (`<project>/.mini-ork`, holding the
   non-git-recoverable `state.db` and `config/secrets.local.sh`). Never delete
   or rewrite either.
3. **Kickoff sizing.** One deliverable per kickoff. An oversized kickoff
   truncates the planner's output into a hollow plan and wastes the budget.
   Several deliverables are several kickoffs.

## Secrets

Provider keys live in `<home>/config/secrets.local.sh` or in the operator's
vault, never in a manifest, a settings file or a conversation. If a lane needs
a key, say which `*_API_KEY` is missing and let the operator set it with
`mini-ork providers configure <lane>`.

## Where to read more

- `README.md` — install, first run, everyday commands
- `skills/mini-ork/SKILL.md` — the full safe-usage contract and recipe list
- `docs/operator/host-plugins.md` — how this extension is wired and tested
- `docs/MODELS.md` — lanes and provider kinds
