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
session  <run id>          openinference.span.kind = CHAIN
  task   <plan step>       CHAIN         (one per plan decomposition step)
    agent <node>           AGENT         (one per execution_trace)
      tool <tool name>     TOOL          (one per tool_receipt)
      llm_call <node>      LLM           (one per llm_calls row)
```

Attributes are limited to an explicit allowlist: model name, prompt/completion
token counts, total cost, tool name, statuses, ids and durations.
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

No Docker on the box? Phoenix is also a pure-Python package. Use a throwaway
venv **outside** the repo so mini-ork gains no dependency:

```bash
python3 -m venv /tmp/phoenix-venv
/tmp/phoenix-venv/bin/pip install arize-phoenix
PHOENIX_ENABLE_AUTH=False PHOENIX_SQL_DATABASE_URL="sqlite:////tmp/phoenix.db" \
  /tmp/phoenix-venv/bin/phoenix serve --port 6006
```

## Turn it on

The backend is **off** unless you ask for it. With it off, the post-run hook
returns before reading the database — no socket, no span building, no cost.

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
above — **18 spans**: 1 session, 6 tasks (one per plan step), 5 agents,
6 `llm_call`s.

![Phoenix span tree for run-1798806796-92138](../assets/arize-phoenix-trace-tree.png)

Phoenix reports the same count back, which is the check worth trusting:

```bash
curl -s localhost:6006/graphql -H 'content-type: application/json' \
  -d '{"query":"{ getTraceByOtelId(traceId:\"e130f91f4eeb33d140f98c8562471181\"){ traceId numSpans } }"}'
# {"data":{"getTraceByOtelId":{"traceId":"e130f91f4eeb33d140f98c8562471181","numSpans":18}}}
```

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
| Traces vanish after a restart | no persistent DB | set `PHOENIX_SQL_DATABASE_URL` |
| No `tool` spans | the run recorded no tool receipts | `tool_receipts` is empty for most runs today; the level is covered by tests, not live data |
