# TraceOtter

TraceOtter is an OSS-oriented training pipeline for turning local coding-agent
trajectories into small-model training data.

It is built for this target loop:

```text
Codex JSONL + Claude JSONL + mini-ork runs
  -> ADP-inspired normalized episodes
  -> MemP-style procedural skill consolidation
  -> LLaMA-Factory SFT dataset/config
  -> later reward model + Agent-R1/verl RL
```

## Why It Exists

No existing open-source project currently does the whole job automatically:

- normalize local Codex/Claude/mini-ork transcripts;
- consolidate recurring behavior into procedural memory;
- export small-model training data;
- gate replacement with replay/eval.

TraceOtter is the missing glue. It uses:

- **Agent Data Protocol** as the normalization reference;
- **MemP** as the procedural-memory consolidation reference;
- **Open-SWE-Traces** and **SWE-Zero** as public bootstrap data sources for later training mixes;
- **LLaMA-Factory** as the first SFT/QLoRA training target;
- **Agent-R1/verl** only after the evaluator/reward model is stable.

## CLI

```bash
traceotter --json doctor
```

Normalize local traces:

```bash
traceotter --json ingest \
  --codex ~/.codex/sessions \
  --claude ~/.claude/projects \
  --mini-ork .mini-ork/runs \
  --out .traceotter/local \
  --limit-files 200
```

Consolidate procedural skills:

```bash
traceotter --json consolidate \
  --episodes .traceotter/local/episodes.jsonl \
  --out .traceotter/local/skills.json
```

Export LLaMA-Factory artifacts:

```bash
traceotter --json export-llamafactory \
  --episodes .traceotter/local/episodes.jsonl \
  --skills .traceotter/local/skills.json \
  --out .traceotter/local/llamafactory
```

Run the full local preparation pipeline:

```bash
traceotter --json pipeline \
  --codex ~/.codex/sessions \
  --claude ~/.claude/projects \
  --mini-ork .mini-ork/runs \
  --out .traceotter/local \
  --limit-files 500
```

## Running TraceOtter from mini-ork

`mini-ork traceotter analytics|skills|dataset|--all` distils this mini-ork's own
runs and renders the result. It **exports first, then runs the pipeline**: the
runs are written as a `mini-ork.episodes/v1` JSONL export, and that file — not
the raw runs directory — is handed to TraceOtter via `--mini-ork-export`:

```text
mini-ork traceotter analytics
  1. export_episodes(...)  ->  <out_dir>/episodes-export.jsonl
  2. <traceotter_home>/.venv/bin/python -m traceotter.cli --json pipeline \
       --mini-ork-export <out_dir>/episodes-export.jsonl --out <out_dir>
  3. render analytics / skills / dataset from <out_dir>
```

The subprocess runs with `cwd=<traceotter_home>`, so the real TraceOtter package
is imported even when a copy of it happens to sit in the caller's directory.
The TraceOtter home and the output directory are resolved to absolute paths
before the pipeline is built, so a relative `out_dir` (e.g. `.traceotter/local`)
or a relative `TRACEOTTER_HOME` (e.g. `vendor/TraceOtter`) cannot be re-resolved
against the TraceOtter checkout.
stdout and stderr are captured; on a non-zero exit mini-ork prints
`[traceotter] distill failed (rc=N)` plus the last 40 lines of stderr and
returns 1.

### Configuration — TraceOtter's location must be set

There is **no built-in TraceOtter default**. Copy
`config/traceotter.example.yaml` to `<MINI_ORK_HOME>/config/traceotter.yaml`:

```yaml
traceotter_home: ~/ps/TraceOtter   # a TraceOtter checkout with a .venv; env TRACEOTTER_HOME wins
export:
  tier: simple                     # simple | secure
  repos_allow: []                  # secure: required, non-empty; only these target repos are exported
  out_dir: null                    # default <MINI_ORK_HOME>/traceotter
```

The file is read with `yaml.safe_load`; a missing file is treated as an empty
mapping. A file that is not a mapping, or a `tier` other than `simple`/`secure`,
is an error (exit 2).

TraceOtter is located from the environment variable `TRACEOTTER_HOME` first,
then from `traceotter_home` in the config (`~` is expanded). When neither is
set, or `<traceotter_home>/.venv/bin/python` is not executable, mini-ork exits 2
with a message naming both ways to set it.

### Tiers

- **simple** — the default. Every run is exported with the plain `export_episodes`
  defaults, and the output directory/files use the ambient umask.
- **secure** — for shared or careless deployments. `repos_allow` must be a
  non-empty list; only runs whose record `target_repo` is in it are exported,
  and the rest go into `manifest.skipped` with reason
  `"target repo not allowlisted"`. Missing output directory components are
  created `0o700` (a directory that already exists is left untouched), and the
  export and manifest files are created `0o600`. An empty `repos_allow` is an
  error (exit 2) — the secure tier fails closed rather than exporting everything.

`repos_allow` scopes only the mini-ork run export. `--all` keeps its existing
behaviour in every tier: it also feeds every `~/.claude/projects` and
`~/.codex/sessions` transcript, from every repo, to the pipeline. Under the
secure tier mini-ork prints a warning saying so, but does not narrow or refuse
it — run the default `analytics`/`skills`/`dataset` verbs if only allowlisted
repos may leave the machine.

Switch tiers by editing that one config file; no call site changes.

## Outputs

```text
.traceotter/local/
  manifest.json
  episodes.jsonl
  skills.json
  report.json
  llamafactory/
    traceotter_sft.json
    dataset_info.json
    llamafactory_sft.yaml
```

The LLaMA-Factory dataset uses an Alpaca-style shape:

```json
{
  "instruction": "Given this coding-agent task, choose the route, key procedure, and verification plan.",
  "input": "...episode context...",
  "output": "...route/procedure/verification..."
}
```

## Training

Copy or symlink the generated `dataset_info.json` and dataset JSON into your
LLaMA-Factory `data/` directory, then run the generated config:

```bash
llamafactory-cli train .traceotter/local/llamafactory/llamafactory_sft.yaml
```

Default base model:

```text
Qwen/Qwen2.5-Coder-1.5B-Instruct
```

This is intentionally small enough for early local or modest GPU experiments.
Increase model size only after the replay evaluator shows the dataset is clean.

## Public Bootstrap Data

TraceOtter's first local implementation does not download public datasets
automatically. The intended next dataset mixer should combine:

- local `episodes.jsonl`;
- NVIDIA Open-SWE-Traces;
- NVIDIA SWE-Zero OpenHands trajectories.

The local data should receive higher sampling weight for researcher-specific
behavior, while public SWE data should improve general coding-agent priors.

## mini-ork episodes export — `mini-ork.episodes/v1`

mini-ork can emit its own versioned dataset instead of letting a consumer guess
a run's outcome from files inside the run dir. The export is one JSONL record
per run plus a manifest, written by mini-ork, and it needs **no TraceOtter venv**
and no network — it is stdlib-only and reads `MINI_ORK_DB` /
`MINI_ORK_HOME` the way the rest of the runtime does.

```bash
mini-ork traceotter export \
  [--out FILE] [--since EPOCH_OR_ISO] [--run RUN_ID]... \
  [--task-class NAME] [--limit N] [--include-probes]
```

- The DB is `MINI_ORK_DB`, else `<MINI_ORK_HOME>/state.db`; runs live under
  `<MINI_ORK_HOME>/runs`. A missing DB or runs dir is an error (exit 2).
- `--out` defaults to `<MINI_ORK_HOME>/exports/episodes-<UTC %Y%m%dT%H%M%SZ>.jsonl`;
  parent directories are created.
- Runs come from `task_runs`, newest first. `--since` keeps
  `created_at >=` the value (epoch or ISO-8601), `--run` names runs explicitly,
  `--task-class` filters by class, `--limit` caps the count.
- `--include-probes` exports probe-scorer measurement runs (a recipe named
  `<recipe>__probe_<pid>_<idx>`). They are excluded by default — a probe arm is
  not a user task — and default skips are listed in `manifest.skipped` with
  reason `"probe-scorer arm (measurement run)"`. The `analytics` / `skills` /
  `dataset` / `--all` pipeline keeps the default, so probes are excluded there
  too.
- It prints one line:
  `exported N runs (imitate I, negative G, unlabelled U); refused R; skipped S -> <out>`
  and exits 0. A refused run is not an error.

### Record

| field | source |
| --- | --- |
| `schema` | `"mini-ork.episodes/v1"` |
| `run_id`, `recipe`, `task_class`, `status`, `verdict` | `task_runs` row |
| `probe` | `null` for an ordinary run; `{"base_recipe": ...}` when `recipe` is a probe-scorer arm |
| `created_at`, `ended_at` | ISO-8601 UTC from the row's epoch seconds, or `null` |
| `goal` | `run_profile.json` `user_goal`, else the first 2000 chars of `kickoff.md` |
| `success_criteria` | `run_profile.json` `success_criteria` (may be empty) |
| `target_repo` | basename of `run_profile.json` `roots.target`, or `null` |
| `run_verdict` | `{"verdict", "levels", "levels_ok"}` via the publish bundle's verdict reader |
| `evidence` | `reward_audit.classify_run` — `backed` / `contradicted` / `unmeasured` |
| `verifiers` | `[{"name", "verdict", "confidence"}]`, excluding pre-vacuous passes |
| `cost_usd`, `input_tokens`, `output_tokens` | sums over `llm_calls` for the run |
| `nodes` | one per `execution_traces` row, in `rowid` order (see below) |
| `diff` | `framework-edit.diff`, else `review-diff.patch`, else `""` |
| `label` | `{"imitate", "negative", "reason"}` |

Each node carries `node_id` / `node_type` (from the trace's
`verifier_output` JSON), `lane` (`agent_version_id`), `status`, `reward_g`,
`reward_source`, `process_reward`, `session_id`, and `transcript`.
`session_id` is the node's Claude Code session id (the stripped
`.sessions/<node_id>.session` pointer), or `null` when it ran without one.
Consumers use it to drop the duplicate episode TraceOtter ingests from
`~/.claude/projects` when `--all` adds that corpus: the same session is a file
named `<session_id>.jsonl` under `~/.claude/projects/<encoded cwd>/`.

A transcript is a list of `{"role", "blocks"}` messages in the publish bundle's
normalised shape (`text`, `tool_use`, `tool_result`; `thinking` dropped). The
node's full Claude Code session is preferred — `.sessions/<node_id>.session`
names a file under `sessions/` — because its first user message is the run
prompt. Otherwise the exporter reads `agent-<node_id>.live.jsonl` (or
`.stream.jsonl`), and otherwise the transcript is `[]`.

### Label

- `imitate` is true only when **all three** hold: `evidence == "backed"`, the
  engine verdict is a pass (`pass`), and `levels_ok is True`.
- `negative` is true when `evidence == "contradicted"` or the engine verdict is
  a fail.
- Otherwise both are false and `reason` names the missing input (missing
  evidence, a non-pass verdict, or a level vector that did not hold).

### Caps and redaction

Caps clip, never drop. The **effective per-message clip is 4 000 chars**: the
shared publish normaliser (`bundle._normalise_message`) clips every `text` /
`tool_result` body to 4 000 chars with `…` before the exporter sees it, so an
exported transcript never carries a longer body. The exporter's own 20 000-char
backstop (marked `"\n[clipped]"`) still exists for a body the normaliser passed
through whole, but in practice it does not fire on today's normalised
transcripts. The remaining caps are enforced by the exporter: 4 MB of
transcript per node, 12 MB per record, and 200 000 chars of diff.

Every record is redacted with the same rules as `mini-ork publish`
(`mini_ork.publish.redact.redact_value`), then re-scanned with
`scan_for_secrets_obj`. If any rule still matches, the run is **not written**:
it is listed in `manifest.refused` with the surviving rule names. This is
fail-closed in every tier.

### Manifest

Written next to the JSONL as `<out>.manifest.json`:

```json
{
  "schema": "mini-ork.episodes/v1",
  "producer": {
    "name": "mini-ork",
    "version": "0.11.0",
    "url": "https://github.com/SourceShift/mini-ork"
  },
  "created_at": "...",
  "out": "...",
  "sha256": "<sha256 of the JSONL bytes>",
  "runs_considered": 6,
  "exported": 5,
  "label_counts": {"imitate": 1, "negative": 2, "unlabelled": 2},
  "refused": [{"run_id": "...", "rules": ["github_token"]}],
  "skipped": [{"run_id": "...", "reason": "..."}]
}
```

The manifest's `producer` block names what wrote it — `"mini-ork"`, the version
that labelled the runs, and the project URL — so a consumer can tell which
exporter produced a dataset.

A run with no run dir or no `task_runs` row is listed under `skipped` with a
reason; it never aborts the export. The manifest itself is passed through
`redact_value` before it is written, so `out` and a skip reason never carry a
`/Users/<name>/` or `/Volumes/<name>/` prefix.

## Safety

TraceOtter redacts obvious token/API-key patterns, but this is not enough for
public release of private traces. Treat all generated datasets as private until
reviewed.

Do not train directly on raw transcripts. Train on normalized, redacted,
deduplicated, and labeled episodes.

