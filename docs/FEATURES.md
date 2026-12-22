# mini-ork Feature Catalog

The complete inventory of what mini-ork provides, organized by the value it
delivers. Counts are mechanically verified against the repo by
`scripts/readme_claim_check.py`. Every feature below points at the code that
implements it.

mini-ork is a **task operating system for agents**: it receives a goal,
classifies the work, plans, dispatches specialized agents across *distinct
model families*, verifies artifacts deterministically, and stores execution
experience so the next run starts smarter than the last.

---

## 0. Certify a change — proof that a fix fixes the bug

> One command judges whether a change really fixes the bug it claims to fix, by running
> code against the repository instead of reading the diff.

| Feature | Where | What it gives you |
|---|---|---|
| `mini-ork certify` | `mini_ork/cli/certify.py` | Point it at a base and head commit (or a patch file) plus the bug report. Exits `0` PROVEN, `1` REFUTED, `2` UNVERIFIED, so CI can gate on it. |
| Reproduction probe grounded in the repo | `mini_ork/certify/probe.py`, `mini_ork/certify/context.py` | The model sees the base source of the changed files and must import the repository's own module; a probe that tests its own copy of the code is rejected before it runs. |
| Adversarial invariants | `mini_ork/certify/invariants.py` | Extra tests generated to vary whatever the patch may have special-cased; each one counts only if it fails on the unpatched code. PROVEN needs two thirds of them to hold. |
| Isolated runtime image | `mini_ork/certify/image.py` | Builds a Docker image of the repo at the base commit (Python projects auto-detected; anything else via `--image`). |
| Certificate v1 | `mini_ork/certify/certificate.py` | JSON with verdict, reason, probe, per-invariant results, hashes of the change and the claim, model, cost, and a digest. |
| Runnable demo | `examples/certify-demo/demo.sh` | A correct fix and a special-cased cheat for the same bug: PROVEN vs REFUTED. Measured results: [RESULTS.md](RESULTS.md). |

## 1. Heterogeneous multi-family orchestration

The load-bearing design choice: review panels span vendors, so no model
family grades its own homework.

| Feature | Where | What it gives you |
|---|---|---|
| Lane-based model routing | `.mini-ork/config/agents.yaml` + `mini_ork/dispatch/llm_dispatch.py` | Recipes declare roles (`reviewer`, `glm_lens`); config maps roles to model families. Swap vendors without touching workflows. |
| Committed provider lanes | `config/providers.yaml` | Zhipu, Moonshot, MiniMax and DeepSeek gateways, Anthropic ×2, Codex, OpenCode — each a clean process with isolated env and real timeouts. |
| BYO-key provider registry | `config/providers.yaml` + `mini_ork/dispatch/providers.py` | Declare any Anthropic/OpenAI-compatible endpoint (`anthropic-native`, `anthropic-compat`, `codex-native`, `opencode-native`, `openai-compat`, `uhp`, `executable`) with your own API keys. No wrapper code needed. |
| Heterogeneous lens panels | `recipes/refactor-audit/`, `recipes/db-migration/`, others | 4–5 parallel review lenses on *distinct* families per cycle — low-correlation evidence channels, not same-vendor consensus. |
| Coalition gate (ρ hard-block) | `lib/coalition_gate.sh` | Pre-synthesis family-diversity check: blocks synthesis when the panel degenerates into a same-family coalition. |
| Panel topology telemetry | `lib/topology_metrics.sh` | Measures realised (ρ, C, I) per panel run; classifies panel health into 8 topology classes. |
| Persuasion-override diagnostic | `lib/cw_por.sh` | Detects authority capture — one agent steamrolling the panel. |
| Adaptive debate stability | `lib/adaptive_stability.sh` | Early-terminates multi-round panel debate once positions stabilize — saves rounds you'd otherwise pay for. |
| Detection-fingerprint audit | UI route `/fingerprint` | Shows which model families ran which lens per recipe — the "is this an audit or an echo chamber?" test, automated. |

## 2. Cost control — spend goes to a ledger, not a black hole

Single-agent coders bill you for re-reading your codebase every session and
route every token through one frontier-priced model. mini-ork's cost story
is structural:

| Feature | Where | What it gives you |
|---|---|---|
| Cheap-lane routing | `.mini-ork/config/agents.yaml` | Tactical checks run on budget families (GLM, DeepSeek); frontier models (Opus) are reserved for synthesis and architecture review. Price/role fit is configuration, not luck. |
| Per-call LLM ledger | `llm_calls` table (`db/migrations/0018_llm_calls_session_id.sql`) | Every dispatch logs model, tokens, cost, duration, session. Answer "where did the money go?" with SQL. |
| List-price cost meter | `mini_ork/dispatch/providers.py` (`claude_cost`) + `.mini-ork/config/pricing.yaml` | Token totals come from the result envelope; each non-Anthropic model is priced at its provider's list price (input, cache read, cache write, output), so the ledger and the daily cap reflect real spend. |
| Budget caps | `config/agents.yaml` (`budget:`) + `mini_ork/dispatch/llm_dispatch.py` | Declared defaults: $5/epic, $0.50/run, $50/day. The daily cap is enforced inside the dispatcher (`MO_DAILY_BUDGET_USD`); per-lane budgets are surfaced to every dispatch as flags. |
| Daily cost circuit breaker | `MO_DAILY_BUDGET_USD` + pre-iter cost check in `bin/mini-ork-self-improve` | Long-running loops halt *before* creating the next worktree once 24h spend exceeds the cap. |
| Behavioral circuit breaker | `lib/circuit_breaker.sh` | Detects cost-burn-without-write, artifact-hash stagnation, and stuck verdicts — kills spinning runs instead of letting them bill. |
| Stage-level memoization | `lib/cache.sh` | LLM stages emit cache rows; identical stages reuse prior output instead of re-paying. |
| Rubric pre-screen | `lib/rubric-prescreen.sh` | Cheap 8-item context-grounded checklist runs *before* expensive test execution (arXiv 2601.04171). |
| Deterministic verifiers | `recipes/*/verifiers/*.sh` | Pass/fail is a shell script exit code — zero tokens spent on judging what a test suite can decide. |
| Escalate-up-only ladder | `config/agents/*.yaml` (`fallback_above`) + `escalates_to` edges in `mini_ork/cli/execute.py` | Work starts on the cheapest capable model. DAG `escalates_to` edges fire only on gate failure; agent definitions declare a `fallback_above` precision ladder terminating at opus (see `config/README.md`). |
| Throttle guard | `lib/throttle-guard.sh` | Classifies provider throttles, applies per-lane exponential backoff, halts systemically at 3 simultaneous provider failures — no retry storms. |
| Free dry-run mode | `MINI_ORK_DRY_RUN=1` | Full classify → plan → execute → verify walk with zero LLM calls. Debug pipelines for free. |
| Cheap observability smoke | `recipes/obs-smoke/` | 2-node recipe that exercises every telemetry surface for pennies. |

## 3. Experience memory — runs that learn

Each single-agent session starts from zero. mini-ork persists execution
experience and feeds it forward:

| Feature | Where | What it gives you |
|---|---|---|
| Persistent state substrate | `.mini-ork/state.db` (SQLite, WAL) | `task_runs`, `execution_traces`, `gradient_records`, `pattern_records`, `benchmark_results`, `version_registry` survive across sessions, branches, machines. |
| 8 memory namespaces | `db/migrations/` (19 migrations) | task / workflow / agent_performance / failure / recovery / user_preference / artifact / benchmark. |
| Execution traces with lineage | `lib/trace_store.sh` | Every node dispatch records tool calls, files read/written, cost, duration, workflow-version hash, and prompt-template hash — full provenance per artifact. |
| Textual gradient extraction | `mini_ork/cli/reflect.py` + `mini_ork/learning/reflection_pipeline.py` | Reflection turns failed/successful traces into natural-language "gradients": what to do differently next time, with confidence scores. |
| Prior-run memory injection | `mini_ork/context_assembler.py` + native plan runtime | The planner prompt receives outcomes of the 5 most recent same-class runs (per-run: nodes, failures, cost, duration) — plans calibrate against history. |
| Learned-failure-mode injection | `mini_ork/cli/execute.py` | High-confidence gradients for the task class are injected into node prompts at dispatch time. |
| Auditable context packs | `bin/mini-ork-plan` (`context-pack.json`) | The full cite-tagged memory bundle available at plan time is persisted next to the plan — you can audit what the planner knew. |
| Pattern store | `lib/pattern_store.sh` | Recurring gradients consolidate into durable pattern records. |
| Agent performance history | `agent_performance_memory` + `lib/agent_registry.sh` | Success rate, cost, and latency accumulate per agent version — dispatch decisions get data. |
| Repair ladder | `mini_ork/recovery/auto_repair.py` | Diagnoses a failed run (rules, then a model for the unclassified) and runs the matching recovery: lane swap, infra retry, re-verify, revise, escalate. |
| Improvement chain | `bin/mini-ork-{reflect,improve,eval,promote}` + `lib/{group_evolver,benchmark_suite,promotion_gate,version_registry}.sh` | Gradients → workflow candidates → benchmark → gated promotion with rollback pointers. The pipeline itself evolves, with receipts. |
| Proof it works | README §"Recursive self-improvement evidence" | The loop ran against mini-ork itself: 10 autonomous commits to main in ~5h, each citing arXiv evidence, audit trail in `self_improve_runs`. |

## 4. Verification & safety — outcomes, not vibes

| Feature | Where | What it gives you |
|---|---|---|
| Deterministic verifier registry | `${MINI_ORK_HOME}/verifiers/` + `recipes/*/verifiers/`, resolved by `mini_ork/cli/verify.py` | Executable specs: exit 0 = pass. Recipe-scoped verifiers override globals. |
| 7 gate types + custom | `mini_ork/gates/gate_registry.py` | deterministic_verifier / reviewer_gate / human_gate / budget_gate / scope_gate / deployment_gate / liveness_gate. |
| Minimum-evidence policy | `mini_ork/cli/verify.py` (verdict) + `mini_ork/cli/execute_handlers.py` (reward) | Zero verifiers executed, zero-byte evidence, or a self-declared vacuous verifier ⇒ verdict `vacuous`, *not* success; a statically no-op probe (`true`/`:`) also has its `pass` stripped before it reaches the reward. "Nothing was checked" is never laundered into a pass. |
| Run-scoped evidence | `mini_ork/cli/verify.py` | Verifier evidence files live with the run that produced them — every verdict is replayable. |
| Probe-validity publish gate | `mini_ork/verify/probe_validity.py` | Refuses to publish a run whose probes proved nothing, are aliased across acceptance criteria, or already pass on the untouched base tree. **Default OFF** (`MO_PROBE_VALIDITY`; `1` = enforce, `shadow` = record only) pending an n ≥ 30 A/B against the K1 frozen baseline — see `docs/operator/feature-flags.md` |
| Mutation adversary | `mini_ork/gates/mutation_adversary.py` | Generates 5 plausible buggy diffs; the spec must catch ≥80% before implementation proceeds. Tests the tests. |
| Scope guards | `config/scope-patterns.yaml.example` + `lib/scope-overlap.sh` | Per-lane file-glob allow/deny — a backend worker can't quietly edit your frontend. |
| Bounded autonomy ladder | README §"Bounded Autonomy" + `docs/SAFETY.md` | 7 risk rungs from "tune prompt wording" (free) to "promote runtime changes" (benchmark + human gate + quarantine clear). |
| Class-restricted self-evolution | `docs/positioning/why-mini-ork.md` | Auto-promotion only for task classes with an external oracle (tests, schemas). LLM-judged classes stay operator-gated — the framework refuses to fabricate an oracle. |
| Branch quarantine + rollback | `lib/branch-quarantine.sh`, `lib/version_registry.sh`, rollback node type | Bad candidates are quarantined, promotions carry rollback pointers. |
| Worktree isolation | `lib/worktree-guard.sh` + `bin/mini-ork-spawn` | Risky work happens in disposable git worktrees, not your checkout. |
| Live steering | `lib/mo-steer.sh` | Push a steering message into a running worker mid-flight — course-correct without killing the run. |
| Verdict ledger | `mini-ork ledger` (`mini_ork/verify/ledger.py`) | Append-only, hash-chained record of every finished run: the verdict and a separate **admission** (ADMIT/DENY with reasons), plus a `proof_ref` that commits to the evidence files' sha256s. `ledger verify` catches any edited, deleted or reordered record; the secure tier signs records with a vault key. Verdict vs admission and proof refs follow QWED's Verification Context idea. See [operator/verdict-ledger.md](operator/verdict-ledger.md). |
| Tool-poisoning guard | `mini-ork mcp scan` (`mini_ork/verify/tool_poison.py`) | Deterministic scan of MCP tool definitions and A2A agent cards for injected instructions, override phrases, secret-exfiltration requests, hidden Unicode, tool shadowing, encoded blobs and external URLs. `mcp test` and the `a2a` node refuse a high finding before any call, unless the risk is accepted by rule name (never in the secure tier). See [operator/tool-poisoning.md](operator/tool-poisoning.md). |
| Runtime tool guard | `mini-ork mcp guard` (`mini_ork/dispatch/mcp_guard.py`) | Every stdio MCP server a node is granted runs behind a relay that scans each live `tools/list`, `initialize` instructions and prompt/resource lists, by content rather than by id, so a server that turns hostile after `mcp test` is still caught. Simple tier drops poisoned tools; secure tier blocks the server. Refusals are JSON-RPC `-32090`; every scan is logged to `<run_dir>/mcp-guard.jsonl`. See [operator/tool-poisoning.md](operator/tool-poisoning.md). |
| SARIF + GitHub Action | `--sarif` on `fallbacks` / `security_scan`, `action.yml` | SARIF 2.1.0 findings for GitHub code scanning, and a composite Action that runs fallbacks, security-scan, certify or eval-report in CI (arguments never reach a shell). See [operator/github-action.md](operator/github-action.md). |
| Spec-test preflight | `recipes/framework-edit/verifiers/spec-tests-preflight.py` | Runs the blind spec tests on a copy of the unchanged tree before the implementer starts. A test broken in its own code (undefined name, wrong call to its own helper, fixture misuse) goes back to its author once; it never judges the change and never ends a run. `MO_SPEC_PREFLIGHT=0` turns it off. Opt-in: with `MO_SPEC_JUDGES=lane_a,lane_b` two model families also look for tests that no correct change could pass. |
| Spec-gate isolation | `recipes/framework-edit/verifiers/spec-tests.py` | Each blind spec file runs in its own pytest process, so one file's module surgery cannot fail another's tests; import-time `sys.modules`/`sys.path` edits are flagged to an advisory that never ends a run's revise rounds. |

## 5. Observability — watch the fleet, audit the run

| Feature | Where | What it gives you |
|---|---|---|
| Read-only API | `bin/mini-ork serve` + `mini_ork/web/` | FastAPI JSON API over `state.db`: fleet summary, per-run DAG forensics, agent transcripts, cost breakdowns. The native UI is the Rust IDE in the `zed-mini-ork` fork; its crate is [`SourceShift/mini-ork-ui`](https://github.com/SourceShift/mini-ork-ui), vendored here as the `ui/` submodule. |
| Trajectory metrics | `bin/mini-ork-metrics` + UI `/trajectory` | Cross-cycle cost trend, wall-time trend, finding-discovery rate, gradient yield per recipe. |
| Coalition audit panel | UI `/fingerprint` | Which families ran which lens, per recipe, per run. |
| Run event stream | `lib/mo_node_events.sh` (`run_events`) | Node-level lifecycle events for live progress. |
| Honest status taxonomy | `db/migrations/0019_execution_traces_status_vacuous.sql` | `running` and `vacuous` are first-class statuses — in-flight work is visible, empty verification reads amber, not green. |
| OTel / Langfuse path | `docs/architecture/otel-langfuse.md` | Architecture for exporting traces to standard observability stacks. |
| Release-readiness report | `mini-ork eval-report` (`mini_ork/eval_report.py`) | Delivery, vacuous and verifier-pass rates, cost and duration percentiles, failing nodes and lane mix for one recipe, checked against release gates (`config/release-gates.example.yaml`). Exit 0 READY, 1 NOT_READY, 3 INSUFFICIENT_DATA, so CI can gate on it. Read-only on `state.db`; the secure tier redacts paths and signs the report. See [operator/eval-report.md](operator/eval-report.md). |

## 6. Extensibility — extend without forking

| Feature | Where | What it gives you |
|---|---|---|
| 4 canonical extension points | `docs/EXTENSION.md` | WorkflowGraph (YAML), AgentRegistry, VerifierRegistry, ExperienceMemory — all user-land. |
| Recipe system | `recipes/` (12 shipped) | Pipeline shapes are data, not framework code. Copy one, edit YAML, run. |
| Python SDK | `mini_ork/` + `docs/PYTHON-SDK.md` | Importable primitives (verification, dispatch, memory, routing) **and** the typed `MiniOrk().run(RunRequest(...))` orchestrator — embed mini-ork inside your own app. |
| Recursive orchestration | `bin/mini-ork-spawn` + `lib/recursive_orchestration.sh` | Bounded parent/child mini-ork delegation with lineage tracking and policy limits. |
| Custom utility scoring | `${MINI_ORK_HOME}/config/utility_functions/` | Override the promotion utility function per task class. |
| Plain-language recipe builder | `mini-ork recipes new` (`mini_ork/recipe_builder.py`) | Describe a workflow; a model turns it into a recipe spec, asking up to three clarifying questions. The spec is validated, repaired and drafted, then graded. Every generated verifier command is shown before commit. Headless use passes `--answers` (exit 3 means questions are pending). The IDE's `/recipe new` uses the same `recipe_author` core. See [operator/recipe-builder.md](operator/recipe-builder.md). |
| Recipe versions | `mini-ork recipes versions / diff / rollback / drafts` (`mini_ork/recipe_versions.py`) | Every published recipe's earlier trees, compared and restored atomically (rolled back again if the restored tree fails the recipes check), with an audit log. See [operator/recipe-versions.md](operator/recipe-versions.md). |
| Plugin packs | `mini-ork plugin install / list / verify / remove` (`mini_ork/packs.py`) | Share recipes, verifiers and skills as a directory or git repo with a manifest. Install shows the code, flags risky commands (block in the secure tier), refuses symlinks, pins every file by sha256 in a lock, and rolls back on any error; `verify` reports drift. See [operator/plugins.md](operator/plugins.md). |
| Plugin marketplace | `mini-ork plugin search / info / pack` (`mini_ork/plugin_index.py`) | Discover packs across the local index and shared remote indexes (HTTPS, no redirects, cached; the secure tier requires a sha256 pin per index), install by name, and export your own recipes, skills and verifiers as a pack with its digest and a ready index entry. See [operator/plugins.md](operator/plugins.md). |
| MCP servers in containers | `mini-ork mcp add NAME --container IMAGE` (`mini_ork/dispatch/mcp_containers.py`) | Run an MCP server under docker or podman with a hardened default: no network, read-only root, all capabilities dropped, no new privileges, memory/CPU/pid limits, read-only mounts, secrets passed by name only. The secure tier requires digest-pinned images and refuses sensitive mounts and root. See [operator/mcp-containers.md](operator/mcp-containers.md). |
| OpenAPI → MCP tools | `mini-ork mcp import-openapi` / `mcp test` (`mini_ork/dispatch/openapi_mcp.py`) | Any OpenAPI 3.x API becomes MCP tools (read-only by default, credentials by vault name, no redirects); `mcp test` calls a tool before it is granted to a node. See [operator/mcp-openapi.md](operator/mcp-openapi.md). |
| Knowledge-base connectors | `mini-ork mcp add-kb --template dify\|ragflow` | Dify and RAGFlow retrieval as one MCP tool each, returning a compact, cited list of chunks for `mcp_servers:` grants. See [operator/kb-connectors.md](operator/kb-connectors.md). |

## 7. Interoperability — other agent platforms call mini-ork

| Feature | Where | What it gives you |
|---|---|---|
| A2A endpoint | `mini_ork/a2a/` + `mini_ork/web/routes/a2a.py` | `mini-ork serve` speaks Agent2Agent (v1.0, plus the v0.3 method aliases):<br>• Agent Card at `/.well-known/agent-card.json`, listing the recipes `config/a2a.yaml` exposes.<br>• `POST /a2a`: `SendMessage` launches a run, `GetTask` maps the run's status to a task state, `CancelTask` soft-stops it.<br>• A run that needs answers surfaces as `input-required`, carrying its questions.<br>• A task is visible only to the key that created it.<br>• Answering an input-required task re-enters the run so the planner re-plans with the answers.<br>• SSE streaming (`SendStreamingMessage`, `SubscribeToTask`) and webhook push notifications (SSRF-checked, token header).<br>See [operator/a2a.md](operator/a2a.md). |
| Scoped API keys | `mini-ork apikeys` (`mini_ork/apikeys.py`) | `mok_` keys scoped per recipe, with expiry and revocation. Only an HMAC digest is stored, and the token is shown once. Simple tier: a 0600 pepper file. Secure tier: the pepper comes from a protected vault backend, and the command refuses to run without one. See [operator/api-keys.md](operator/api-keys.md). |
| A2A client node | `type: a2a` in workflow.yaml (`mini_ork/orchestration/a2a_node.py`) | A recipe step sends a message to an external A2A agent (https or loopback only, same-host endpoint, no redirects, credential by vault name), polls it, scans its card for poisoning, and publishes the answer to the node's declared outputs. See [operator/a2a-client.md](operator/a2a-client.md). |
| Team mode | `<home>/config/team.yaml` (`mini_ork/web/rbac.py`) | Roles on API keys (viewer, operator, admin) enforced on every request to `mini-ork serve`, WebSockets included, with an audit log of writes and denials. See [operator/team-server.md](operator/team-server.md). |
| Deployment | `docker/server/`, `deploy/compose/`, `deploy/helm/mini-ork/` | Non-root server image; Compose with a loopback simple tier and a TLS + OpenBao secure overlay; a Helm chart (one replica, read-only root filesystem, secrets only from an existing Secret). See [operator/deploy.md](operator/deploy.md). |
| Postgres mirror | `mini-ork db-mirror` (`mini_ork/stores/pg_mirror.py`) | One-way, incremental copy of run-state tables into Postgres, tagged per home, so a team queries every machine's runs in one place; SQLite stays the source of truth. The plan for Postgres as the primary store is [plans/2026-11-29-postgres-run-store.md](plans/2026-11-29-postgres-run-store.md). See [operator/pg-mirror.md](operator/pg-mirror.md). |
| Run-history parity | `mini-ork db-parity` (`mini_ork/cli/db_parity_cmd.py`) | One read port (`RunHistory`) with SQLite and Postgres adapters; `db-parity` compares every method for the newest runs and reports missing runs, row-count and cell differences, schema differences and not-yet-mirrored runs. Exit 0 clean, 1 divergence, 2 config/connection, 3 empty mirror. Read-only — writes stay on SQLite. See [operator/pg-run-history.md](operator/pg-run-history.md). |

---

## Inventory (mechanically checked)

### 13 user-facing entrypoints (`bin/`)

| Entrypoint | Role |
|---|---|
| `mini-ork` | Top-level runner: kickoff → recipe → full lifecycle |
| `mini-ork-init` | Project bootstrap: `.mini-ork/`, state.db, task classes |
| `mini-ork-classify` | Goal → task_class + risk + contracts |
| `mini-ork-plan` | Plan synthesis with memory injection + context pack |
| `mini-ork execute` | Workflow DAG dispatch across lanes |
| `mini-ork-verify` | Deterministic verifier + gate execution |
| `mini-ork-reflect` | Trace → gradient extraction |
| `mini-ork-metrics` | Cross-cycle trajectory reporting |
| `mini-ork-spawn` | Bounded child-orchestrator delegation |
| `mini-ork-topology` | Panel topology measurement |
| `mini-ork-self-improve` | Wall-clock-budgeted self-improvement driver |
| `mini-ork-serve` | Observability UI server |
| `mini-ork-invoke-prompt` | Python-owned single-prompt lane dispatch utility |

### Substrate

- **44 framework primitives** in `lib/` — dispatch, gates, memory, evolution, safety, telemetry (full list: `ls lib/*.sh`)
- **19 schema migrations** in `db/migrations/` — the full memory + telemetry + safety substrate
- **12 recipes** in `recipes/` — see the README recipes table
- **Provider lanes** in the `config/providers.yaml` registry (committed lanes + your own BYO entries)

---

*Related: [README.md](../README.md) · [docs/EXTENSION.md](EXTENSION.md) ·
[docs/MODELS.md](MODELS.md) · [docs/SAFETY.md](SAFETY.md) ·
[docs/positioning/why-mini-ork.md](positioning/why-mini-ork.md)*
