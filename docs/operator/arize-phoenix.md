# Local tracing with Arize Phoenix

mini-ork can export a finished run's spans to a **self-hosted Arize Phoenix**.
Everything stays on your machine: no Arize account, no API keys, no cloud
spend. Phoenix ingests OTLP over plain HTTP on `localhost`.

This page is the operator guide. The exporter itself is
`mini_ork/otel_export.py`; the Langfuse (cloud) variant is documented in
[docs/architecture/otel-langfuse.md](../architecture/otel-langfuse.md).

## What you get

A span tree per run, shaped for OpenInference:

```
run  <run id>              openinference.span.kind = CHAIN
  task   <plan step>       CHAIN   one per plan decomposition step
  agent  <node>            AGENT   one per execution_trace
  tool   <tool name>       TOOL    when the run recorded one
  llm_call <node>          LLM     one per llm_calls row
```

**Everything hangs off the run, and that is deliberate.** Three joins were
looked for and none exists:

- *step to agent*: decomposition entries carry only `id` / `node_type` /
  `description` / `depends_on`; `execution_traces` has no node column (the node
  is parsed out of `tr-<node>-<ts>-<pid>`) and `node_type` repeats — a real plan
  has two `researcher` and two `implementer` steps for one node name.
- *llm_call to agent*: matching the `feature_name` suffix against agent node
  names resolves on **19 of 3201 calls (0.6%)** over the primary database,
  because those names are lane names (`minimax_lens`, `codex_lens`, `glm_lens`,
  `planner`) while the agent nodes are node types (`classify`, `plan`,
  `researcher`, `implementer`). That rate is noise.
- *dispatch/trace correlation*: `llm_calls.dispatch_id` is empty on all 3201
  rows, and `traceparent` is populated on 2707 of them but has no counterpart
  column in `execution_traces` to join against.

A tree that guesses its own structure reads as evidence, which is worse than a
flatter tree that is true. If a genuine join is added to the schema later, this
section and the fallback test are what to change.

**Status mapping.** Only genuine failures are ERROR:

| status | OTLP code |
|---|---|
| `failed`, `rolled_back`, `failure` | ERROR (2) |
| `published`, `superseded`, `reviewing`, `classified`, `executing`, `planned`, `not_needed`, `success`, `completed` | OK (1) |
| anything unrecognised | OK (1), with the raw value kept in `mini-ork.status` so it stays visible |

`superseded` and `not_needed` are terminal but not failures, which is why they
are listed explicitly rather than falling through.

The root is named `run`, not `session`: `task_runs` carries no session id
(`mini_orch_sessions` is job/epic-scoped with no run link). The one real
session id is `llm_calls.session_id`, and it is emitted per call on the LLM
span as `langfuse.session.id`.

## Prompt, completion and harness history

Content is **on by default** (operator decision 2027-01-01). `MO_OTEL_CONTENT=0`
withholds it per run. What appears where:

| span | attribute | source |
|---|---|---|
| `run` | `input.value` | the run's `kickoff.md` |
| `run` | `output.value` | `verdict.json`, else the diff size |
| `llm_call` | `llm.input_messages` / `llm.output_messages` | `sessions/<session_id>.jsonl` — only when `llm_calls.session_id` is set (2,605 of 25,334 calls) |
| `agent` | `input.value` | `agent-<label>.live.jsonl`, the harness JSON history |

The agent transcript attaches only where `tr-<node>-<label>-<id>` names a label
that **exactly one** trace in the run owns. A run with three `implementer`
traces and one `agent-implementer.live.jsonl` gets no attachment on any of
them — picking one would be a guess. Transcripts are capped at
`TRANSCRIPT_MAX_CHARS` (12,000) and prompts at `CONTENT_MAX_CHARS` (4,000);
the complete files stay in the run directory, because a span is not a log
store and a 10 MB attribute makes the tracer unusable.

Turning content on means **prompt text, including any code or secret that
reaches a model, is written to the Phoenix database**. It stays local, but it
is no longer the redacted-by-default behaviour the exporter shipped with.

Attributes are limited to an explicit allowlist: model name, prompt/completion
token counts, total cost, tool name, statuses, ids and durations. The guard is
enforced twice — the key must be on `ALLOWED_ATTRIBUTE_KEYS`, and every string
value is rejected if it carries a control character or a Unicode line separator
(U+2028/U+2029), because a value like that means unstructured text has leaked
into an attribute. Neither check trusts the other.
**Prompts, completions, file contents, environment variables, API keys and
filesystem paths are never exported.** `guard_attributes()` enforces this at
build time and `tests/test_otel_export.py` fails if a new key appears without
being added to `ALLOWED_ATTRIBUTE_KEYS` on purpose.

## Start Phoenix

Docker (the documented path):

```bash
docker run -d --name mo-phoenix -p 6006:6006 \
  -e PHOENIX_ENABLE_AUTH=False \
  -e PHOENIX_SQL_DATABASE_URL="sqlite:////tmp/phoenix.db" \
  arizephoenix/phoenix:latest
```

- `PHOENIX_ENABLE_AUTH=False` — current Phoenix images (v23.x) turn a
  login screen on by default. With auth on, the UI and GraphQL both demand an
  account and the trace never appears. Ingest (`/v1/traces`) stays open either
  way, so a successful export does **not** prove the UI will show it.
- `PHOENIX_SQL_DATABASE_URL` — keeps the data in a named sqlite file so a
  container restart does not throw the traces away.

UI: <http://localhost:6006>

**Check who actually owns the port before you trust a `docker ps` row.** A
container publishing `0.0.0.0:6006` and a separate process listening on
`127.0.0.1:6006` can both exist — the binding is address-specific, so
`docker run -p 6006:6006` succeeds even when `localhost` is already taken.
`localhost` resolves to `127.0.0.1`, so the *other* process serves every
request and your container receives nothing:

```bash
lsof -nP -iTCP@127.0.0.1:6006 -sTCP:LISTEN   # the process localhost really hits
ps -o command= -p <pid>                       # confirm it is the one you think
```

Either process is a valid local Phoenix; the point is to know which one you
are exporting to, because the docker row in `docker ps` proves neither.

No Docker on the box? Phoenix is also a pure-Python package. Use a throwaway
venv **outside** the repo so mini-ork gains no dependency:

```bash
python3 -m venv /tmp/phoenix-venv
/tmp/phoenix-venv/bin/pip install arize-phoenix
PHOENIX_ENABLE_AUTH=False PHOENIX_SQL_DATABASE_URL="sqlite:////tmp/phoenix.db" \
  /tmp/phoenix-venv/bin/phoenix serve --port 6006
```

## Turn it on

The backend is **off** unless you ask for it. What "off" guarantees, and what
it does not:

| you set | guaranteed |
|---|---|
| `MO_PHOENIX` unset, no Langfuse keys | no DB read, no span building, no socket |
| `MO_OTEL_EXPORT=0` | the above, **and no vault access at all** — the opt-out is read from the process environment before any vault call |

Langfuse deliberately keeps its long-standing auto-detect: the vault is probed
on the live hook path to decide whether to export. That probe predates the
Phoenix backend and is not skipped. If the vault cannot be read at all, the
hook says so on stderr (`vault unavailable — no export (…)`) instead of
reporting "off" — an unreadable vault and an absent key are different things.

```bash
export MO_PHOENIX=1                          # enable the Phoenix backend
export MO_PHOENIX_ENDPOINT=http://localhost:6006   # default, can be omitted
```

`MO_PHOENIX_ENDPOINT` is validated: a value that is not a usable `http(s)` URL
is a **loud failure** (stderr + exit 2 from the CLI), never a silent no-op.

`MO_OTEL_EXPORT=0` turns the post-run hook off entirely, whatever else is set.

## Export a run

Export a **historical** run straight from `state.db` — no new run, no spending:

```bash
MO_PHOENIX=1 python3 -m mini_ork.otel_export <run_id> \
  --db .mini-ork/state.db --backend phoenix
```

Preview the exact payload without opening a socket:

```bash
python3 -m mini_ork.otel_export <run_id> --db .mini-ork/state.db --dry-run
```

Runs started with `MO_PHOENIX=1` exported automatically at the end, via
`export_after_run()` in `mini_ork/cli/execute.py`.

## Demo run and what the tree looks like

Trace `e130f91f4eeb33d140f98c8562471181` is the real run
`run-1798806796-92138` (a `framework-edit` run), exported with the command
above — **21 spans**: 1 `run`, 6 tasks (one per plan step), 6 agents,
8 `llm_call`s, 0 tools.

![Phoenix span tree for run-1798806796-92138](../assets/arize-phoenix-trace-tree.png)

The count is read back from Phoenix, never taken from the POST's 200:

```bash
curl -s localhost:6006/graphql -H 'content-type: application/json' \
  -d '{"query":"{ getTraceByOtelId(traceId:\"e130f91f4eeb33d140f98c8562471181\"){ traceId numSpans } }"}'
```

Parentage was verified from Phoenix's own sqlite file rather than the UI. In
that trace every `agent` and every `task` span parents to the root span
`76c6706403829c54`, and no span is parented to a task span. Note that Phoenix
stores `spans.parent_id` as the **OTel parent span id**, not as an internal row
id — comparing it to a row id silently yields "nothing is parented correctly".

**No TOOL spans, and that is the honest result.** Two tool sources are read:
`tool_receipts` (empty in practice) and `execution_traces.tool_calls`, which is
only populated under `MO_TRACE_RICH=1` — across 16,651 `execution_traces` rows
exactly **2** ever carried a non-empty list, and one of those stores `"[]"` as
a *string*. Spans built from that column carry only the tool name; its sibling
`input` field holds file paths and search patterns and is deliberately dropped.
Closing this needs upstream capture, not an exporter change.

The trace id is deterministic: `sha256(run_id)[:32]`, so you can compute it
without the exporter.

## Why the exporter speaks protobuf

Phoenix's OTLP receiver accepts **`application/x-protobuf` only**; posting
OTLP/JSON returns `415 Unsupported content type`. Rather than pull in a
protobuf dependency for a handful of messages, `to_protobuf()` encodes the OTLP
trace subset in the standard library. The JSON builder is unchanged and still
serves the Langfuse backend and `--dry-run`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `415 Unsupported content type` | posted OTLP/JSON | exporter already sends protobuf; check you are not `curl`ing JSON at `/v1/traces` |
| `422 invalid ExportTraceServiceRequest` | malformed protobuf | check `to_protobuf` tests; a resource attribute emitted outside its `Resource` message produces exactly this |
| Export says 200 but UI shows nothing | Phoenix auth is on | restart with `PHOENIX_ENABLE_AUTH=False` |
| Re-export changes nothing | Phoenix **keeps the first ingest** for a span id | span and trace ids are deterministic, so a re-export is ignored. Purge the trace before re-ingesting, or you will verify stale parentage and think your fix did not apply |
| Traces vanish after a restart | no persistent DB | set `PHOENIX_SQL_DATABASE_URL` |
| No `tool` spans | the run recorded no tool calls | `tool_receipts` is empty and `tool_calls` is only written under `MO_TRACE_RICH=1` (2 of 16,651 rows). Covered by tests, not by live data |
| Export looks fine but the UI disagrees | `localhost` served by a different process | `lsof -nP -iTCP@127.0.0.1:6006 -sTCP:LISTEN` and confirm the pid |
