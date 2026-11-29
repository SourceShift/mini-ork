# A2A endpoint (Agent2Agent)

`mini-ork serve` can speak the [Agent2Agent (A2A)](https://a2a-protocol.org)
protocol so another agent platform (Nexent, Dify, a LangGraph deployment,
Google ADK, …) can hand mini-ork a task and get a verified result back.

A **task is a run**: a `SendMessage` launches a recipe run, the task id is the
run id, and `GetTask` reports the run's outcome. The server implements A2A v1.0
and the widely deployed v0.3 dialect.

## Enabling it

Copy the example into your home:

```bash
cp config/a2a.example.yaml .mini-ork/config/a2a.yaml
```

```yaml
enabled: true
tier: simple            # simple | secure
skills: [code-fix]      # recipe ids exposed as A2A skills
public_url: null        # secure tier: required, https://…
max_kickoff_bytes: 65536
stream_poll_seconds: 2  # how often an SSE stream re-reads the run state
max_stream_seconds: 3600 # longest one stream stays open before it pauses
```

The file is read on every request, so a change takes effect without a restart.
It **fails closed**: a missing file, or `enabled` not `true`, makes every A2A
path answer `404 {"error": "a2a not enabled"}`. An unknown key, an unknown
tier, or a skill the recipe catalog cannot resolve answers `503 {"error": …}`.

Check the card:

```bash
curl -s http://127.0.0.1:7070/.well-known/agent-card.json | jq .
```

The card is public (no key), lists one skill per configured recipe, and is
also served at the pre-1.0 path `/.well-known/agent.json` with the same body.

## Creating a scoped key

Every JSON-RPC call needs an API key. Mint one scoped to the recipe the caller
may run:

```bash
mini-ork apikeys create --label nexent --scope recipe:code-fix
```

The token is printed **once**; store it in the caller's secret store. It is
never written to disk in clear, never logged, and the A2A surface never echoes
it back. A key scoped `recipe:docs` cannot send to `code-fix` (403), and a
revoked or malformed key gets 401.

List and revoke keys with `mini-ork apikeys list` and
`mini-ork apikeys revoke <key_id>`.

## Calling it

### SendMessage

```bash
curl -s http://127.0.0.1:7070/a2a \
  -H "Authorization: Bearer $MINI_ORK_A2A_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "SendMessage",
    "params": {
      "message": {
        "role": "user",
        "messageId": "m1",
        "parts": [{"text": "Fix the failing test in tests/unit/test_widget.py"}]
      },
      "metadata": {"skill": "code-fix"}
    }
  }'
```

The result is `{"task": {…}}` with `status.state == "TASK_STATE_SUBMITTED"` and
`id` equal to the launched run id. When exactly one skill is configured you may
omit `metadata.skill`.

Text parts (with or without `kind: "text"`) are joined with a blank line; a
data part is appended as a fenced JSON block. File, url and raw parts are
rejected with `-32005`.

### GetTask

```bash
curl -s http://127.0.0.1:7070/a2a \
  -H "Authorization: Bearer $MINI_ORK_A2A_KEY" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"GetTask","params":{"id":"run-1720000000-ab12cd"}}'
```

A task is visible only to the key that created it. `GetTask`/`CancelTask` from
another key gets `-32001`, the same answer as a missing task, so existence is
not leaked.

### CancelTask

`CancelTask` on a live run asks the dispatcher to stop cleanly and returns the
task in its current state. A finished run gets `-32002`.

### Streaming

Instead of polling `GetTask`, a caller can keep one connection open and let
the server push each change. The card advertises `capabilities.streaming: true`.

* **`SendStreamingMessage`** (v0.3 `message/stream`) starts a task exactly as
  `SendMessage` does — same auth, scope, validation and launch — and then
  returns `200` with `Content-Type: text/event-stream`.
* **`SubscribeToTask`** (v0.3 `tasks/resubscribe`) re-attaches to an existing
  owned task; ownership is checked as `GetTask` does (`-32001` for a foreign or
  missing id).

Each event is one JSON-RPC response object on one `data: <json>` line,
terminated by a blank line, carrying the request's `id`:

```
data: {"jsonrpc":"2.0","id":1,"result":{"statusUpdate":{…}}}

```

The events, in order:

1. the task in its current state — `result.task` in v1.0, the Task itself with
   `kind: "task"` in v0.3;
2. a status update on every state or status-message change — v1.0
   `{"statusUpdate": {taskId, contextId, status}}`, v0.3
   `{"kind": "status-update", taskId, contextId, status, final}`;
3. on `completed` / `failed`, an artifact update carrying the `run-summary`
   artifact before the final status — v1.0
   `{"artifactUpdate": {taskId, contextId, artifact, index: 0}}`, v0.3
   `{"kind": "artifact-update", taskId, contextId, artifact, lastChunk: true}`.

The stream ends after `completed`, `failed`, `canceled`, `rejected` or
`input-required`; in v0.3 the last status update carries `final: true`. A
resubscribe to an already-terminal task gets one `-32004` error event and
closes. Errors found before the stream starts (auth, scope, bad params,
version, config) are ordinary `application/json` JSON-RPC errors, not SSE.

The server re-reads the run state every `stream_poll_seconds` and holds no
lock between polls; a silent stream carries a `: keepalive` comment every 15
seconds so proxies do not cut it. After `max_stream_seconds` the stream ends
with a **non-final** status update of the current state — `final: false` in
v0.3 — and the caller can `SubscribeToTask` to keep following the run.

### v0.3 clients

Use the aliases `message/send`, `tasks/get` and `tasks/cancel` (and
`message/stream`, `tasks/resubscribe` for streaming). In v0.3 the result is
the Task itself (`kind: "task"`), states are lower-case (`submitted`,
`working`, `input-required`, `completed`, `failed`, `canceled`), and parts
carry `kind: "text"` / `kind: "data"`. The dialect is selected by the alias the
caller uses.

An `A2A-Version` request header other than `1.0` or `0.3` is rejected with
`-32009`.

## State mapping

| Run | A2A state |
|---|---|
| no row yet | `submitted` |
| status in `mini_ork.run_status.LIVE` | `working` |
| `published` | `completed` |
| `failed` / `rolled_back` with `profile_status == "needs_answers"` | `input-required` |
| `failed` / `rolled_back` with `cancel_requested` | `canceled` |
| other `failed` / `rolled_back` | `failed` |
| `not_needed` / `superseded` | `canceled` |

A `needs_answers` run carries the planner's questions in `status.message`;
answer them on the same task — see [Continuing a task](#continuing-a-task).

A `completed` / `failed` task carries one `run-summary` artifact: a data part
(`run_id`, `recipe`, `status`, `verdict`, `cost_usd`, `duration_ms`,
`artifact_hash`) and a one-line text summary. Neither contains a filesystem
path.

## Continuing a task

When a `needs_answers` run is reported as `input-required`, send a `SendMessage`
(alias `message/send`) that carries the task id in `params.message.taskId` and
the answers. The task must belong to the calling key; a foreign or unknown id is
`-32001`. The server saves the answers to the run profile, then re-enters the
run's lifecycle in a detached process (`mini-ork resume <run_id> --reenter`) so
the planner re-plans with those answers. A recovery retry would only replay the
existing `plan.json`, which a profile-gated run wrote hollow (`needs_answers`,
empty decomposition) — re-entry is what makes the answers reach the planner. The
run keeps its original `contextId` (a `contextId` sent on a continuation is
ignored), and the task comes back in state `working`.

Most headless runs never reach this point: with `MO_AUTO_ANSWER_PROFILE=1` the
planner auto-answers its own profile questions. `input-required` therefore
appears only when that auto-answer is off or failed, and the answers you send
are the ones the planner could not supply.

**One question pending** — the joined text of the message parts answers it:

```json
{"jsonrpc": "2.0", "id": 7, "method": "SendMessage",
 "params": {"message": {"taskId": "run-abc", "parts": [{"text": "py311, be terse"}]}}}
```

**Several questions pending** — pass a map, either `params.metadata.answers` or
`params.message.metadata.answers`. Each key is a question's exact text or its
1-based id `q<N>`; each value is that question's answer:

```json
{"message": {"taskId": "run-abc", "parts": []},
 "metadata": {"answers": {"q1": "py311", "q2": "the repo root"}}}
```

Plain text while several questions are pending is refused (`-32602`) with the
pending `{id, text}` pairs in the error's `data` — it never guesses. A map key
that names no pending question, or a blank answer, is also `-32602`. A task in
any other state (working, completed, failed, canceled) is `-32004`, naming the
state. A resume failure is `-32603`: the answers were already saved, so the
caller may retry. Answer text is never written to the A2A task store; only the
answered question ids and a timestamp are recorded.

## Tiers

### Simple (laptop default)

No server, no cloud account, no secret store beyond a local pepper file.

* Only **loopback** callers (`127.0.0.1`, `::1`, `localhost`); anything else
  gets 403.
* The card's URL is taken from the request's own base URL.
* Keys live in `<home>/apikeys.json` with the pepper in
  `<home>/config/apikeys.pepper` (mode `0600`).

Use this when the A2A caller runs on the same machine, or over an SSH tunnel.

### Secure (shared deployment)

* Remote callers are allowed; the card advertises `public_url`, which is
  required and must start with `https://`, else 503.
* The API-key store must itself be on the secure tier
  (`mini-ork apikeys tier`), so the pepper resolves through the vault chain
  (`MO_APIKEY_PEPPER`) rather than a local file. Otherwise 503 with
  "secure A2A needs secure-tier API keys".

```yaml
# .mini-ork/config/apikeys.yaml
tier: secure
```

```bash
mini-ork vault status          # confirm the pepper resolves
mini-ork apikeys tier          # should print "secure"
```

Both tiers are chosen by one config file; switching from simple to secure does
not change any call site.

## Not supported yet

* **Push notifications** — no `tasks/pushNotificationConfig/*`; use
  `SubscribeToTask` or poll `GetTask` instead.
* **Calling external A2A agents from a recipe** — mini-ork is an A2A *server*
  here, not a client.

## Home resolution

A2A routes always use the server's default home
(`mini_ork.web.deps.get_default_home`). The `X-Mini-Ork-Home` header and the
`?home=` query are deliberately ignored: a remote caller must not be able to
choose which workspace its task reads from or writes to.
