
<h1 align="center">mini-ork</h1>

<p align="center">
  <strong>A task operating system for AI agents — one that makes them prove their work.</strong>
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue.svg"></a>
  <a href="https://github.com/SourceShift/mini-ork/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/SourceShift/mini-ork/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/SourceShift/mini-ork/actions/workflows/codeql.yml"><img alt="CodeQL" src="https://github.com/SourceShift/mini-ork/actions/workflows/codeql.yml/badge.svg"></a>
  <img alt="Python 3.11 | 3.12" src="https://img.shields.io/badge/python-3.11%20%7C%203.12-blue.svg">
</p>

<p align="center">
  <a href="https://aiagentsdirectory.com/agent/mini-ork" target="_blank" rel="noopener" title="Discover mini-ork on AI Agents Directory">
    <img src="https://aiagentsdirectory.com/featured-badge.svg?v=2024" alt="mini-ork - Featured on AI Agents Directory" width="200" height="50" />
  </a>
</p>

<p align="center">English | <a href="README.zh-CN.md">简体中文</a> | <a href="README.ja.md">日本語</a> | <a href="README.ko.md">한국어</a> | <a href="README.es.md">Español</a> | <a href="README.pt-BR.md">Português (Brasil)</a> | <a href="README.de.md">Deutsch</a> | <a href="README.fr.md">Français</a> | <a href="README.ru.md">Русский</a> | <a href="README.hi.md">हिन्दी</a> | <a href="README.it.md">Italiano</a> | <a href="README.tr.md">Türkçe</a> | <a href="README.id.md">Bahasa Indonesia</a></p>

<p align="center">
  <a href="https://miniork.dev/media/mini-ork-demo.mp4">
    <img src="assets/mini-ork-demo.gif" alt="A sample run in the mini-ork IDE: classify, plan, implement, verify, three review lenses, publish, then Keep or Reject for each changed file" width="900">
  </a>
</p>
<p align="center"><sub>A sample run in the mini-ork IDE: classify → plan → implement → verify → three review lenses on three model families → publish, then each changed file waits for Keep or Reject. The shipped <code>code-fix</code> recipe uses one reviewer. From the <a href="https://miniork.dev/">walkthrough</a> · <a href="https://miniork.dev/media/mini-ork-demo.mp4">full-quality video</a>.</sub></p>

mini-ork turns a goal into a planned, executed, and **verified** run across a fleet of
models: **classify → plan → execute → verify → reflect**. In `code-fix`, the main recipe for
code changes, a pass has to rest on evidence rather than on a model's opinion of its own
output: static checks, the verification command you name, and a replay of its tests against
the old code. If that command runs no tests, the run ends without a verdict and publishes
nothing. A separate reviewer model can veto a result but can never create a pass. What a
run teaches can feed later runs; improving mini-ork itself is a separate loop, described
under
[Self-improvement, gated](#self-improvement-gated).

This page is the install guide. For the argument behind the project, see
[Why mini-ork exists](docs/WHY.md).

**Handing the setup to a coding agent?** Give it [SETUP.md](SETUP.md) instead of
this page. It states its own attention budget — at most six questions, one plan,
one confirmation, and no secret ever typed into the conversation — and it is
checked by `tests/unit/test_setup_doc_py.py`, so every command it names exists.

## Quick start

macOS, Linux, or WSL:

~~~bash
curl -fsSL https://raw.githubusercontent.com/SourceShift/mini-ork/main/install.sh | sh
~~~

The installer:

- clones mini-ork into `~/.local/share/mini-ork` (`MINI_ORK_INSTALL_DIR` overrides it),
- creates a checkout-local `.venv` and installs the full Python profile
  (CLI, local web sidecar, Crucible),
- puts `mini-ork` on your PATH in `~/.local/bin`,
- offers the first-run wizard when it is running on a terminal.

To install from your own checkout instead, clone it and run `make install` (skip the clone
if you already have one):

~~~bash
git clone --recurse-submodules https://github.com/SourceShift/mini-ork.git
cd mini-ork
make install
mini-ork version        # open a new terminal if PATH changed
~~~

`--recurse-submodules` fills in `ui/`, the IDE crate
([`SourceShift/mini-ork-ui`](https://github.com/SourceShift/mini-ork-ui)). The Python
runtime does not need it; see [docs/UI.md](docs/UI.md) to build the IDE.

### Install as a Python package

Every [release](https://github.com/SourceShift/mini-ork/releases) carries a wheel for
applications that want to *embed* mini-ork rather than run it. It is not on PyPI yet:

~~~bash
pip install https://github.com/SourceShift/mini-ork/releases/download/v0.12.0/mini_ork-0.12.0-py3-none-any.whl
~~~

That gives you the in-process primitives — `Crucible` (execution-anchored
verification), `dispatch_model` (heterogeneous model dispatch), `memory` and
`router` — plus the typed spec objects, the extension registries, and a
`mini-ork-python` entry point as a smoke check.

It does **not** give you a runner. `recipes/`, `schemas/`, `config/`, `bin/mini-ork`
and the installer live in the checkout, and the `MiniOrk` orchestrator shells out
to `bin/mini-ork` — so it needs `root=` (or `MINI_ORK_ROOT`) pointing at a
checkout. For the full system, use the installer above.

See [docs/PYTHON-SDK.md](docs/PYTHON-SDK.md) for both layers, and
[docs/operator/pypi-publish.md](docs/operator/pypi-publish.md) for how releases will
reach PyPI.

## First run: `mini-ork onboard`

One command takes a fresh machine to a workspace you can run a recipe in. It never
calls a model and never spends money. The core steps are local; the optional components
may download from GitHub.

~~~bash
cd ~/my-project
mini-ork onboard
~~~

| Step | What happens |
|---|---|
| prerequisites | Checks Python ≥ 3.11 and git; notes `sqlite3` / `jq` if present |
| workspace | Creates `.mini-ork/` in the current directory (runs `git init` if needed) |
| provider lanes | Reports whether credentials are stored, or names the command that adds them |
| contextnest | *Optional:* clones, builds, and seeds a config for the local memory service |
| zed | *Optional:* wires mini-ork's agent + MCP servers into Zed's `settings.json` |
| claude, codex, gemini | *Optional:* installs the read-only mini-ork plugin into Claude Code, Codex or Gemini CLI |

An optional component is on by default when its executable is on `PATH`: `cargo` for
ContextNest, `zed` for Zed, and `claude`, `codex` or `gemini` for the plugin in that
harness. Choose with `--with <list>`, or skip one with `--no-<name>`:

~~~bash
mini-ork onboard --with contextnest,zed   # force both
mini-ork onboard --dry-run                # print the plan, change nothing
mini-ork onboard -y                       # accept defaults (scripts, CI)
mini-ork onboard --json                   # machine-readable step results
mini-ork onboard --help                   # every flag

# core only
mini-ork onboard --no-contextnest --no-zed --no-claude --no-codex --no-gemini
~~~

Exit codes: `0` done (skipped components are fine), `1` a selected component failed
under `--strict`, `2` usage error. A non-interactive run has no prompts: `-y` accepts
every default.

### ContextNest — local memory substrate

A Rust HTTP service that remembers what past sessions decided, failed at, verified, and
shipped. The wizard seeds `.mini-ork/config/contextnest.yaml` in the **simple** tier
(under `$MINI_ORK_HOME` instead, if you set it). For the secure tier, run it with
`--secure`, or set `tier: secure` in that file, and put `CN_TOKEN` in the secret store. A
missing token is then an error, never a fallback to the simple tier, and `--secure` reports
a failure when an existing config or `CN_TIER` would leave you outside the secure tier.

~~~bash
mini-ork onboard --with contextnest     # clone + cargo build --release + seed config
mini-ork cn status                      # tier, endpoint, reachability, latency
~~~

By hand: `git clone https://github.com/SourceShift/ContextNest.git`, then
`make cn-serve` (binds `127.0.0.1:28080`). Requires Rust 1.80+. Details:
[docs/CONTEXTNEST-INTEGRATION.md](docs/CONTEXTNEST-INTEGRATION.md).

### Zed — editor integration

Wires `mini-ork acp` (external agent) and `mini-ork mcp-context` (read-only run,
learning, and cost context) into Zed. Every write to `settings.json` is preceded by a
timestamped backup.

~~~bash
mini-ork onboard --with zed     # or at any time:
mini-ork zed setup
mini-ork zed status
mini-ork zed uninstall
~~~

See [docs/ZED.md](docs/ZED.md) and [docs/UI.md](docs/UI.md).

### Your agent harness — Claude Code, Codex, Cursor, Gemini CLI

The repository root is also a plugin for the agent harnesses, so the harness you
already use can read mini-ork's runs, learnings and cost, carry the mini-ork
skill, and (when you opt in) start and certify runs. Claude Code, Codex and Gemini CLI
install with one line each, or all together with `mini-ork hosts setup`:

~~~bash
claude plugin marketplace add SourceShift/mini-ork && claude plugin install mini-ork@sourceshift
codex plugin marketplace add SourceShift/mini-ork && codex plugin add mini-ork@sourceshift
gemini extensions install https://github.com/SourceShift/mini-ork
~~~

Cursor is manual for now: copy or clone the repository into
`~/.cursor/plugins/local/mini-ork/`.

The plugin's MCP server is **read-only** by default. Run control is a separate server you
enable on purpose. It adds 12 tools: start, watch and stop runs, run `certify`, list and
draft recipes, and propose kickoffs and schedules that you then confirm:

~~~bash
mini-ork hosts setup --control   # Claude Code, Codex and Gemini CLI, when on PATH
~~~

`mini-ork` itself must be on `PATH` (the installer above puts it there); the
plugin ships no engine. Details, the hook list and uninstall:
[docs/operator/host-plugins.md](docs/operator/host-plugins.md).

## Your first verified workflow

~~~bash
cd ~/my-project
mini-ork onboard                      # initialize the project
mini-ork providers configure <lane>   # once per provider; hidden prompt, keys never touch argv
mini-ork doctor                       # preflight with a verdict; ends with one Next: command

# Write kickoff.md for one small bug (see below), then check the wiring.
MINI_ORK_DRY_RUN=1 mini-ork run code-fix ./kickoff.md   # no model calls, no spend
mini-ork validate   # static checks, and a one-token test request to each provider it can probe

# Then run it for real.
mini-ork run code-fix ./kickoff.md
~~~

Before the real run, every role `code-fix` uses needs a working lane. By default those are
Claude, Codex and MiniMax. With a single provider, point every role in
`.mini-ork/config/agents.yaml` at it, including `codex_lens` and `judge`; `code-fix` then
runs without model-written blind tests (see [Model access](#requirements)). Lanes that call
an Anthropic-style endpoint are probed first: when the provider rejects the key or is out
of quota, the run stops after planning, before any step of the recipe starts. Lanes that
use a command-line tool's own login, such as Codex, cannot be probed: the run warns and
goes on, or stops if you set `MO_LANE_REQUIRE_VERIFICATION=1`. OpenAI-compatible
lanes are not probed either. A key that is not set at all does not stop the run at the
start: it only shows when a step needs that lane. `mini-ork doctor` finds it beforehand.

Pick a small bug in a repository that has a test suite. The kickoff says what is wrong,
which files may change, and, under `## Verification commands`, the test command that
proves the fix. Give it a command that runs tests: `code-fix` then publishes only when a
test fails on the old code and passes on the new code. With a command that only builds or
lints there is nothing to replay: the run ends without a verdict and publishes nothing. An
edit that only touches documentation is not a good first run either; the
`docs` recipe is for those.

When the checks and the reviewer pass, `code-fix` commits the fix to the branch you have
checked out. To review it first, add `--workspace worktree`: the change then stays on its
own branch in a separate worktree. (The Keep or Reject step in the video above belongs to
the IDE.) Run artifacts land in `.mini-ork/runs/`, recorded state in `.mini-ork/state.db`.
Review `.mini-ork/config/agents.yaml` to change which lane serves which role.

### Prove a fix in one command

`mini-ork certify` takes a change and the bug it claims to fix, reproduces the bug
against your code, generates inputs the change was not written for, runs everything in
a Docker sandbox, and returns a verdict with the evidence attached:

~~~text
$ mini-ork certify --base base --head fix-cheat \
    --issue "median([1, 2, 3, 4]) returns 3, should return 2.5"
REFUTED  the fix does not generalise — only 0% of 4 invariants hold,
         which is the signature of a patch that special-cases the reported input
exit code: 1
~~~

Exit codes `0` PROVEN, `1` REFUTED, `2` UNVERIFIED — it abstains rather than guesses,
so CI can gate on it. A usage error, such as an unknown git ref, exits `64`. Needs Docker
and one model lane.
Try `bash examples/certify-demo/demo.sh`.

## Verification, learning, and self-improvement

<p align="center">
  <a href="https://miniork.dev/media/mini-ork-loops.mp4">
    <img src="assets/mini-ork-loops.gif" alt="The zone map on miniork.dev: the run loop, the learning loop, the repair loop and the RSI loop light up in turn, each showing what flows between the engine, verification, learning and recovery" width="900">
  </a>
</p>
<p align="center"><sub>Four loops around one engine, from the <a href="https://miniork.dev/">walkthrough</a> (sample data) · <a href="https://miniork.dev/media/mini-ork-loops.mp4">full-quality video</a>.</sub></p>

The GIF at the top of this page is the run loop. Learning, repair and self-improvement
are the three loops around it. A repaired run has to pass its recipe's checks again, and
a code change to mini-ork itself has to pass the gates of the command that made it. The
repair loop diagnoses a failed run, then tries another lane, an infrastructure retry, a
re-verify or a revision ([docs/ECOSYSTEM.md](docs/ECOSYSTEM.md)).

### What a pass rests on

In `code-fix`, a pass rests on running the code. Your verification command has to succeed,
and at least one of its tests has to fail on the old code and pass on the new code. A
command that runs no tests leaves nothing to replay: that run ends without a verdict and
publishes nothing. Static checks and a tamper guard run as well.

Both `code-fix` and `framework-edit` have a separate step write blind tests from the
kickoff before the implementer starts. In `framework-edit` the change has to pass the ones
that were written. In `code-fix` their result is recorded and does not decide the pass.

Other instruments, such as mutation checks, apply only to some changes or only record what
they saw. [docs/architecture/verification-stack.md](docs/architecture/verification-stack.md)
lists where each one runs and whether it decides or only records.

Every other recipe brings its own checks, and they differ in strength. Some run the changed
code. Audit, research and writing recipes mostly check that the artifact is complete, which
does not show that it is right. Read a recipe's `verifiers/` folder to see what its pass
means.

By default the publisher's gate chain refuses anything that did not pass, and a reviewer
model may veto a result but can never create a pass. An operator can relax the gates on
purpose, with a recorded waiver or an environment switch; see the
[waiver register](docs/architecture/verification-stack.md) and the
[feature flags](docs/operator/feature-flags.md).

`certify` applies the same stance to one change and answers PROVEN, REFUTED, or
UNVERIFIED when it cannot prove either way. The oracle it was ported from was measured on
an adversarial SWE-bench corpus: in its second version, 21 of 21 PROVEN verdicts were
correct with 0 false completions, over the first 86 instances of the re-run. On three
external repositories `certify` itself got 5 of 6 verdicts right and abstained on the
sixth, after a first pass of 4 of 6. Both samples are small; the method, the misses and
the limits are in [docs/RESULTS.md](docs/RESULTS.md).

### Learning from past runs

After a run, mini-ork scores its nodes from their traces and drops a positive score that
the run's verifier results contradict. The scores feed the model router, and a reflection
step turns traces into lessons. By default a lesson reaches a later prompt only when
several separate runs support it. That shows where the lesson comes from, not that it
helps: there is not enough held-out data yet to report an effect. A ledger records which
lessons each node received. Lifecycle and status:
[docs/LEARNING-LOOP-LIFECYCLE.md](docs/LEARNING-LOOP-LIFECYCLE.md).

### Self-improvement, gated

mini-ork can work on its own code and prompts. Each path has its own gates:

| Path | What it does | Gates and limits |
|---|---|---|
| `framework-edit` recipe | Makes one change to mini-ork and leaves a diff for review | [recipe](recipes/framework-edit/README.md) |
| `mini-ork rsi-cycle` | Finds one gap, has a `framework-edit` run fix it, then merges or quarantines the result | [docs/operator/rsi-cycle.md](docs/operator/rsi-cycle.md) |
| `mini-ork self-improve` | Repeats scan, review, synthesis and implementation until a time or cost cap | [docs/RECURSIVE-SELF-IMPROVE.md](docs/RECURSIVE-SELF-IMPROVE.md) |
| `mini-ork apply` | Rewrites prompts and workflows; off by default | [docs/WHY.md](docs/WHY.md#warning-this-system-modifies-itself-unattended) |

Most `self-improve` iterations so far failed or were rejected; its page has the counts. The
overall safety posture is in [docs/SAFETY.md](docs/SAFETY.md).

> [!WARNING]
> mini-ork can change itself without human review. None of these paths runs unless you
> start it or switch it on:
>
> - A recipe that commits its own edits, such as `code-fix`, run in a mini-ork checkout by
>   you or by a loop, queue or schedule you switched on. When its checks and the reviewer
>   model pass, the fix is committed to the branch checked out there. Run it with
>   `--workspace worktree` to review the change before it is merged. A run started from the
>   checkout that mini-ork itself runs from is refused unless you set
>   `MO_ALLOW_FRAMEWORK_CWD=1`. `framework-edit` on its own does not commit: it leaves a
>   diff in the run folder for you to review and apply.
> - The apply loop rewrites its own prompts and workflows and promotes the change. Unattended
>   it needs both `MO_APPLY_ENABLED=1` and `MO_AUTO_APPLY=1`. Its blast radius, caps and
>   rollbacks are in [docs/WHY.md](docs/WHY.md#warning-this-system-modifies-itself-unattended).
> - `mini-ork rsi-cycle` runs only when you start it. Without a config file it never merges,
>   but the example config sets `decide.auto_merge: true`: with that, a change that passes
>   every gate and both critics is pushed to `main`. High-risk paths still need a recorded
>   approval. Set it to `false` to review each change first.
> - `mini-ork self-improve --auto-merge` merges each successful iteration into the branch you
>   have checked out.

### Trace a run locally (Arize Phoenix)

Every run leaves a span tree in `state.db`. You can send it to a
[self-hosted Arize Phoenix](docs/operator/arize-phoenix.md) and read it in a
UI — no account, no API key, nothing leaves the machine.

```bash
# 1. Phoenix, locally (UI on http://localhost:6006)
docker run -d --name mo-phoenix -p 6006:6006 \
  -e PHOENIX_ENABLE_AUTH=False arizephoenix/phoenix:latest

# 2. Off by default. Turn the backend on only when you want it.
export MO_PHOENIX=1
export MO_PHOENIX_ENDPOINT=http://localhost:6006      # default

# 3. Export a run you already have — no new run, no spend
python3 -m mini_ork.otel_export <run_id> --db .mini-ork/state.db --backend phoenix
```

The tree is one `run` span with `task`, `agent`, `tool` and `llm_call` children,
carrying OpenInference span kinds and attributes limited to ids, model name,
token counts, cost, tool names and statuses. Everything sits directly under the
run on purpose: there is no reliable key tying a plan step, an LLM call or a
tool call to the agent that produced it (the best candidate resolves on 0.6% of
calls), so nothing is nested under a guessed parent. Prompts, completions, file contents,
environment variables and paths are never exported — an explicit allowlist
enforced by `guard_attributes()` and a test.

With `MO_PHOENIX` unset the hook returns before touching the database, so
tracing costs nothing when you are not using it. Full guide, the protobuf
detail and a troubleshooting table:
[docs/operator/arize-phoenix.md](docs/operator/arize-phoenix.md).

## Everyday commands

| Command | Does |
|---|---|
| `mini-ork run <recipe> <kickoff.md>` | Run one recipe end to end |
| `mini-ork doctor` | Check dependencies, environment, provider preflight |
| `mini-ork validate` | Pre-run checks with `Fix:` hints: static checks, and a one-token test request to each provider it can probe (`MO_LANE_PROBE=0` skips the request) |
| `mini-ork providers status <lane>` | Show credential presence and source (never values) |
| `mini-ork serve` | Local HTTP API on `127.0.0.1:7090`; the graphical UI is the separate [IDE](docs/UI.md) |
| `mini-ork garden` | Drift detection: collisions, orphans, stale runs |
| `mini-ork recover` / `resume` | Resurrect a failed or interrupted run |
| `mini-ork mcp` / `vault` | MCP server registry; secret-vault backend chain |
| `mini-ork zed setup` / `cn status` | Editor wiring; ContextNest tier and reachability |

Starting recipes: `code-fix`, `docs`, `refactor-audit`, `bug-audit-cmgk`,
`research-synthesis`, `spec-driven-delivery`, and `procedure` — the lightweight path for a
fixed step-by-step task: one node runs the whole procedure in one context and a deterministic
check grades its step report (changes stay uncommitted for review). See [recipes/](recipes/)
and the [extension guide](docs/EXTENSION.md); a recipe can run another as a node
(`type: subgraph`).

## Upgrade

If you used the installer, run it again: it fetches the latest `main` into the managed
checkout and reinstalls.

From your own checkout, fetch the new code first, because `make install` does not:

~~~bash
git pull --ff-only
make install            # safe to re-run: reuses .venv and repairs the managed command
~~~

Then run `mini-ork update` in each project. It applies pending database migrations and
reports config drift.

## Uninstall

Undo the integrations first, while the `mini-ork` command still exists:

~~~bash
mini-ork zed uninstall                     # remove the Zed entries
mini-ork hosts uninstall                   # the Claude Code, Codex and Gemini CLI plugins
                                           # (add --control if you enabled run control)
mini-ork automations scheduler uninstall   # only if you installed the OS tick
rm -rf ~/.cursor/plugins/local/mini-ork    # only if you copied the plugin into Cursor
rm -rf ~/.local/share/mini-ork ~/.local/bin/mini-ork
~~~

If `~/.local/bin` was not on your PATH, the installer added it in your shell profile, for
example `~/.zshrc`. Delete the lines from `# >>> mini-ork PATH >>>` to
`# <<< mini-ork PATH <<<`, unless other tools rely on them.

If the wizard installed ContextNest, its checkout is in `~/.local/share/contextnest` by
default; remove it separately.

Project state lives in each project's `.mini-ork/`; delete it where you want it gone.
The steps above leave your source checkouts and git history alone.

## Requirements

| | |
|---|---|
| OS | macOS, Linux, WSL. Native Windows: install Python 3.11, Git, jq, yq, and SQLite with `winget`, then run `py -3 .\scripts\full_install.py` |
| Python | 3.11 or newer (CI tests 3.11 and 3.12) |
| Git | required |
| Docker | Not needed for a plain `mini-ork run`. `certify` and Crucible need it, and so do the container options, such as the [Docker-based sandboxes](docs/operator/aio-sandbox.md) and the [Compose deployment](docs/operator/deploy.md) |
| Rust | 1.80 or newer for ContextNest, which is optional. The IDE is built in its own repository, which pins its own toolchain; see [docs/UI.md](docs/UI.md) |
| Model access | At least one provider lane for real runs; dry runs need none. `code-fix` uses several providers by default. With a single one, point every role in `.mini-ork/config/agents.yaml` at it, including `judge` and `codex_lens`. `codex_lens` writes the blind tests, and `code-fix` drops them when it is on the same model family as the implementer, so a single-provider run has none unless your kickoff brings its own check in an `## Independent check` section; the checks that decide the pass still run. That a different family makes fewer of the same mistakes is a design assumption that mini-ork has not measured |

## Learn more

| | |
|---|---|
| [docs/WHY.md](docs/WHY.md) | Why the project exists; measurements; what it does not claim |
| [docs/SAFETY.md](docs/SAFETY.md) | Self-modification posture and the gates that hold |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | System design and component diagrams |
| [docs/operator](docs/operator) | Running mini-ork: env vars, troubleshooting |
| [docs/PYTHON-SDK.md](docs/PYTHON-SDK.md) | Embed mini-ork in your own app |
| [docs/RESULTS.md](docs/RESULTS.md) | Methods and sample sizes behind the numbers |
| [CHANGELOG.md](CHANGELOG.md) | What has shipped, release by release |
| [ROADMAP.md](ROADMAP.md) | Early direction; the dated plan ends at v0.4, followed by an undated v1.0 list |

## Podcast

[Verifying AI-generated code: beyond plausibility](https://storage.googleapis.com/libwit-static-asset/podcasts/verifying-ai-generated-code-beyond-plausibility.m4a)
(45 min, 32 MB, m4a) — on why a patch that looks right is not evidence, and what a
gate has to prove instead.

## Contributing and license

mini-ork is **Apache-2.0**, © Amir Khakshour. It is early and research-grade: use a
dedicated worktree for framework changes, keep a verifier with every behaviour claim, and
run the focused checks for the surface you change. See [AGENTS.md](AGENTS.md) for the
contribution workflow and [GOVERNANCE.md](GOVERNANCE.md) for project direction.
