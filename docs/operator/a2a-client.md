# A2A client nodes — hand a recipe step to an external agent

A workflow node of `type: a2a` sends **one** message to an agent that speaks the
[Agent2Agent (A2A) protocol](https://a2a-protocol.org), polls the resulting task
until it finishes, and passes or fails the node from that outcome. An agent may
instead answer the message directly, without a task; that reply is the result
and the node finishes immediately (see [Replies](#replies--a-task-or-a-direct-message)).
Use it when a step belongs to another agent platform — a Nexent knowledge agent,
a Google ADK agent, a remote partner — rather than to a mini-ork model.

The reverse direction (other platforms calling mini-ork) is covered in
[`a2a.md`](a2a.md); this page is the outbound client.

## Workflow example

```yaml
version: "1.0"
task_class: framework_edit
nodes:
  - name: gather
    type: a2a
    dispatch_mode: serial
    a2a:
      agent_url: https://knowledge.example.com      # base URL, or a card URL
      skill: research                               # sent as metadata.skill
      message: "Summarise the release notes in: {kickoff}"
      credential: KNOWLEDGE_AGENT_TOKEN             # a secret NAME, never a token
      timeout_minutes: 20
      poll_seconds: 5
  - name: implement
    type: implementer
    dispatch_mode: serial
    inputs:
      notes: { required: true }
    # … reads a2a-gather.md as the prior step's answer
```

| Field | Required | Meaning |
|---|---|---|
| `agent_url` | yes | The agent's base URL, or the full URL of its Agent Card. |
| `skill` | no | Sent as `metadata.skill` so the remote agent can route the request. |
| `message` | one of | Inline text. The literal `{kickoff}` is replaced by the run's kickoff. |
| `message_file` | one of | A path relative to the run directory, e.g. an earlier node's output. |
| `credential` | no | The **name** of a secret resolved through the vault. |
| `timeout_minutes` | no | How long to poll before the node fails (default 30, max 240). |
| `poll_seconds` | no | Seconds between `GetTask` polls (default 5). |

Exactly one of `message` / `message_file` is required. The schema rejects both,
neither, an unknown field, or a `credential` that is not an uppercase secret name
(`^[A-Z][A-Z0-9_]{1,63}$`) — a literal token must never be committed to a recipe.
The schema also requires the whole `a2a:` block on every `type: a2a` node, so a
missing block fails at compile time rather than mid-run.

A relative `{kickoff}` in `message` resolves against the run directory first,
then against `MO_TARGET_CWD` (the tree the run edits, falling back to the
current directory) — the same target `subgraph` nodes use, never the engine
root.

## Discovery and the URL policy

If `agent_url` ends in `/.well-known/agent-card.json` or
`/.well-known/agent.json`, that document is fetched. Otherwise the client fetches
`<base>/.well-known/agent-card.json`, falling back to
`<base>/.well-known/agent.json`. The endpoint is `supportedInterfaces[0].url`
(v1.0) or the top-level `url` (v0.3).

The policy is enforced before every request and fails closed:

- **Scheme:** `https` everywhere; `http` only when the host is `localhost`,
  `127.0.0.1` or `::1`.
- **Same host:** the resolved endpoint must share the Agent Card's host, so a
  card cannot redirect traffic to a third host.
- **No redirects:** a 3xx response is refused (an `A2AClientError`), never
  followed.
- **Size cap:** a response body over 1 MiB is refused before it is parsed.

A violation fails the node; nothing is fetched from the rejected target.

## Credentials — both tiers

A `credential` is a *name*, resolved through the mini-ork vault. The value goes
into the `Authorization: Bearer …` header and **nowhere else**: it never reaches
the node's JSON or markdown record, a log line, or an exception message.

**Simple tier (laptop).** Put the value in the env file the vault reads by
default, `$MINI_ORK_HOME/config/secrets.local.sh`, kept owner-only (`chmod 600`):

```bash
# $MINI_ORK_HOME/config/secrets.local.sh  (mode 0600)
export KNOWLEDGE_AGENT_TOKEN="…"   # never commit this file
```

**Secure tier (shared deployment).** Point the live
`$MINI_ORK_HOME/config/vault.yaml` at a protected backend (SOPS, a command that
returns the secret, OpenBao). The node resolves the same name and the same call
site; only the config changes. The keys are `type:` and `file:` (or `argv:` for
`type: command`), as in `config/vault.example.yaml`:

```yaml
# $MINI_ORK_HOME/config/vault.yaml
backends:
  - type: sops
    file: secrets/prod.sops.yaml
```

If the name does not resolve, the node fails closed with
`credential <NAME> did not resolve` — never with an empty token. Check the source
with `mini-ork vault which KNOWLEDGE_AGENT_TOKEN`.

A value carrying a control character (a trailing CR from a CRLF secrets file, a
newline pasted into a UI) cannot be sent in an HTTP header, so the node also
fails closed *before* any request, naming the credential and never echoing the
value: `credential <NAME> has a control character … cannot be sent in an HTTP
header`. This matters because `http.client` refuses such a header with a
`ValueError` that quotes the header value. Fix the secrets file's line endings.

## Replies — a Task or a direct Message

The A2A spec lets an agent answer `SendMessage` in two ways, and the client
normalises both so a caller never has to guess which arrived:

- **`{"kind": "task", "task": <Task>}`** — the usual case. The node polls
  `GetTask` until the task reaches a terminal state (below).
- **`{"kind": "message", "message": <Message>}`** — a direct answer. There is no
  task to poll: the node records `final_state: "completed"`, `reply: "message"`,
  `task_id: null` and `polls: 0`, writes the message's text parts to
  `a2a-<node>.md`, and returns `(0, "done")`.

Both the v1.0 wrapped form (`{"task": …}` / `{"message": …}`) and a bare object
are accepted (a Task with `id` and `status`, or a Message with `kind: "message"`
— or `parts` and `role` and no `status`). A Task without a non-empty `id`, or a
reply that is neither, fails the node before any poll with a reason such as
`agent returned a task without an id`.

## Outputs

The handler writes two files into the run directory:

- **`a2a-<node>.json`** — `agent_url`, `endpoint`, `skill`, `task_id`, `reply`
  (`"task"` or `"message"`), `final_state`, `polls`, `duration_s`, `artifacts`,
  `status_message`. `task_id` is `null` for a direct Message reply. No token.
- **`a2a-<node>.md`** — the concatenated text of every artifact (or the direct
  message's parts) plus the status message, so a downstream node can consume
  the answer as plain markdown.

It also prints one status line in the `subgraph` style:

```
  [a2a] gather -> https://knowledge.example.com/a2a completed (task 8f3c…)
```

## Declared outputs

When the node declares `outputs:` in `workflow.yaml`, the `a2a-<node>.md`
markdown is published into the **first** declared port through the same
artifact-ledger mechanism every other node uses (`ArtifactLedger.output_path`
plus the run-local `workspace/manifests/<node>.outputs.json` record a downstream
`inputs:` consumer reads). No separate file-name convention is introduced.

```yaml
  - name: gather
    type: a2a
    dispatch_mode: serial
    a2a:
      agent_url: https://knowledge.example.com
      message: "Summarise the release notes in: {kickoff}"
    outputs:
      - name: notes
        path: gather-notes.md
```

With no `outputs:` declared, behaviour is as above: the answer lives in
`a2a-<node>.md`. A declaration the ledger cannot satisfy fails the node rather
than silently leaving a consumer with nothing.

## Task states and the node result

The client normalises both `TASK_STATE_X` (v1.0) and lowercase/hyphenated (v0.3)
spellings.

| Final state | Node result |
|---|---|
| `completed` | `(0, "done")` |
| `input_required` / `auth_required` | `(1, "<state>")`; the agent's question is in `status_message` |
| `failed` / `canceled` / `rejected` | `(1, "<state>")` |
| timeout | `(1, "timeout after …")` |
| policy / JSON-RPC / transport error | `(1, "<reason>")` |
