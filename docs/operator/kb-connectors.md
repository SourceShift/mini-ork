# Knowledge-base connectors: Dify and RAGFlow

Research and audit nodes often need a team's own documents, and those documents
usually already live in a knowledge base. mini-ork ships two connector
templates that turn the retrieval endpoint of a knowledge base into an MCP tool
a node can call:

| `--template` | Product | Tool | Endpoint |
| --- | --- | --- | --- |
| `dify` | Dify Knowledge API | `retrieveSegments` | `POST {base}/datasets/{dataset_id}/retrieve` |
| `ragflow` | RAGFlow HTTP API | `retrieveChunks` | `POST {base}/api/v1/retrieval` |

Instead of dumping the raw response (often a megabyte of JSON) into the model's
context, the tool renders a compact, numbered and citable list:

```
[1] (score 0.92 · guide.txt) Pricing is per seat.
[2] (score 0.71 · faq.md) See the FAQ for volume deals.
```

Each chunk is truncated to 1,500 characters and at most 20 chunks are listed.
A non-zero RAGFlow `code` becomes an error result, and a response that does not
match the template's extraction paths is returned as the raw JSON with a note —
never as a crash.

## 1. Get the connection details

### Dify

1. In Dify, open the knowledge base and take its **dataset id** (the UUID in the
   dataset URL, or from the dataset API).
2. Create a **dataset API key** under *Knowledge Base → API*.
3. The base URL is the **Service API** base, usually `https://api.dify.ai/v1`
   (or `https://<your-dify-host>/v1` for a self-hosted instance).

### RAGFlow

1. Take the **dataset ids** you want to search (one or more).
2. Create an **API key** in RAGFlow's user settings.
3. The base URL is the RAGFlow server root, for example
   `https://ragflow.example.com` — the template appends `/api/v1/retrieval`.

### Put the credential where the vault can find it — both tiers

The registry never holds the token. `--auth-env NAME` records `${NAME}`, and the
value is resolved at launch.

**Simple tier (a laptop).** Export the variable, or add it to
`$MINI_ORK_HOME/config/secrets.local.sh` (owner-only, never committed):

```bash
export DIFY_KEY="dataset-xxxxxxxxxxxxxxxx"
# or: echo 'export DIFY_KEY="..."' >> "$MINI_ORK_HOME/config/secrets.local.sh"
```

**Secure tier (shared or cloud).** Store the value in a real secret manager and
let the vault resolve it. `config/vault.example.yaml` documents the sources;
`mini-ork vault status` shows what resolves. Either way a missing value fails
closed with a clear error — the connector never launches with an empty
`Authorization` header.

## 2. Add the connector in one command

```bash
# Dify: exactly one dataset id
mini-ork mcp add-kb kb \
  --template dify \
  --base-url https://api.dify.ai/v1 \
  --auth-env DIFY_KEY \
  --dataset 9d1c2f4a-1234-4a5b-8c9d-0123456789ab

# RAGFlow: one or more dataset ids
mini-ork mcp add-kb kb \
  --template ragflow \
  --base-url https://ragflow.example.com \
  --auth-env RAGFLOW_KEY \
  --dataset ds-alpha --dataset ds-beta
```

`add-kb`:

- copies the connector template to
  `$MINI_ORK_HOME/config/mcp-specs/<name>.yaml` so the registered server keeps
  working even if mini-ork is upgraded;
- registers the server through the same code path as
  `mini-ork mcp import-openapi`, with `--auth-env NAME` and the base URL;
- pins the dataset with `--param-default`: `dataset_id=<id>` for Dify,
  `dataset_ids=<id,id>` for RAGFlow. The tool therefore only asks the caller
  for the query;
- refuses to overwrite an existing name or spec file unless `--replace` is
  passed;
- prints the tool name, the next command, and a workflow snippet.

The registry entry looks like this (the token is only a name):

```json
{
  "mcpServers": {
    "kb": {
      "command": "python3",
      "args": ["-m", "mini_ork.dispatch.openapi_mcp",
               "--spec", "/home/me/.mini-ork/config/mcp-specs/kb.yaml",
               "--base-url", "https://api.dify.ai/v1",
               "--auth-env", "DIFY_KEY",
               "--param-default", "dataset_id=9d1c2f4a-1234-4a5b-8c9d-0123456789ab"],
      "env": {"DIFY_KEY": "${DIFY_KEY}"}
    }
  }
}
```

## 3. Try it before you grant it

```bash
mini-ork mcp test kb
mini-ork mcp test kb --tool retrieveSegments --args '{"query": "pricing"}'
mini-ork mcp test kb --tool retrieveSegments --args '{"query": "pricing"}' --json
```

`mcp test` handshakes with the server, lists its tools, and optionally calls
one. A retrieval that returns chunks exits 0; an error result (an HTTP failure,
or a non-zero RAGFlow `code`) exits 1, so a script can gate a grant on it.

## 4. Grant it to a node

Name the server in the node's `mcp_servers` envelope:

```yaml
nodes:
  - name: researcher
    type: researcher
    mcp_servers: [kb]
    prompt: |
      Answer from the team's knowledge base. Use the retrieveSegments tool
      with a focused query, and cite the document name and score for every
      claim you make.
```

`mini-ork mcp check --workflow workflow.yaml` resolves every grant before the
run, so an unset `${DIFY_KEY}` or a disabled entry is reported up front rather
than failing inside the node.

## 5. Add another knowledge base

A template is a small OpenAPI 3.0 document with one operation and two
extensions. Copy one of the shipped templates and edit it:

```yaml
paths:
  /search:
    post:
      operationId: searchDocs
      x-mini-ork-read-only: true          # a POST that only reads
      x-mini-ork-extract:
        items: hits                        # dotted path to the result list
        text: snippet                      # dotted path within each item
        score: relevance
        source: document.title
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              required: [q]
              properties:
                q: {type: string}
                collection: {type: string}      # what --param-default fills below
```

- `x-mini-ork-read-only: true` exposes a read-only `POST` without `--allow-writes`.
  The flag is honoured on `POST` only: on any other write verb it is ignored and
  one stderr line records the refusal, so a spec cannot reclassify a `DELETE` or
  `PUT` as a read. Without the flag (or the extension) a POST stays hidden.
- `x-mini-ork-extract` compacts the JSON response. `items` points at a list;
  `text`, `score` and `source` are dotted paths inside each item. An optional
  `error_code` path turns a present code that is not a numeric zero (`null`
  included) into an error result. When the response is a 2xx and the path is
  missing, the result is not an error: it is an extract mismatch that shows the
  raw body. On a non-2xx status that same mismatch is reported as an error.
- An extracting operation **with a request body** also flattens that body:
  callers pass its fields as top-level arguments (`{"query": "..."}`, not
  `{"body": {"query": "..."}}`). An extracting operation without a request
  body (a plain GET) stays a GET and sends no body.

Register it like any other spec:

```bash
mini-ork mcp import-openapi docs \
  --spec ./search.yaml \
  --base-url https://docs.example.com \
  --auth-env DOCS_TOKEN \
  --param-default collection=handbook
```

`--param-default NAME=VALUE` fills a path, query or body field when the caller
omits it and removes it from the tool's `inputSchema.required`; an array-typed
body field is split on commas. A name that no declared parameter accepts and no
selected operation's body accepts (a declared property, an `allOf`/`anyOf`/
`oneOf` branch property, or — for a non-extracting tool — any name when the body
schema allows additional properties) is dropped rather than sent, and one
server-wide stderr line records `[openapi-mcp] ignoring --param-default <name>:
no selected operation accepts it`, so a typo cannot silently change the request.
An extracting operation flattens its body, so there an unknown name stays
dropped. Then `mini-ork mcp test docs` before the first run, exactly as above.
