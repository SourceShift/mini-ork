# OpenAPI → MCP: reach a REST API from a node

mini-ork nodes reach tools through MCP servers named in the registry
(`mini-ork mcp add|list|rm|check|launch|proxy`). A company's internal REST API
is not an MCP server, so this bridge turns an **OpenAPI 3.x document** into one:

- `mini_ork.dispatch.openapi_mcp` — a stdio MCP server that exposes the spec's
  operations as tools and calls the API behind them.
- `mini-ork mcp import-openapi` — validates a spec and registers that server.
- `mini-ork mcp test` — handshakes with a registered server, lists its tools,
  and optionally calls one, so you can see a tool's output **before** granting
  it to a node.

Everything below works on a laptop with no server, no daemon and no cloud
account. Credentials are resolved by the vault at launch; the registry holds
only a variable **name**.

## 1. Import the spec

```bash
mini-ork mcp import-openapi pets \
  --spec ./petstore-mini.yaml \
  --base-url https://api.example.com \
  --auth-env PETSTORE_TOKEN
```

This parses the spec with the same builder the server uses, prints the tool
names it found, and writes a stdio entry to
`$MINI_ORK_HOME/config/mcp_servers.json`:

```json
{
  "mcpServers": {
    "pets": {
      "command": "python3",
      "args": ["-m", "mini_ork.dispatch.openapi_mcp",
               "--spec", "/abs/path/petstore-mini.yaml",
               "--base-url", "https://api.example.com",
               "--auth-env", "PETSTORE_TOKEN"],
      "env": {"PETSTORE_TOKEN": "${PETSTORE_TOKEN}"}
    }
  }
}
```

The entry runs `python3 -m mini_ork.dispatch.openapi_mcp`, so the `python3` on
the spawning process's `PATH` must be one that can import `mini_ork` (the repo
root on `PYTHONPATH`, or an installed package).

`--auth-env NAME` sends `Authorization: Bearer $NAME`. `--header-env
X-Tenant=TENANT` sends header `X-Tenant` with the value of `$TENANT`. Both are
stored as `${NAME}` placeholders and resolved by the vault at launch; the value
is never written to the registry, a log line, an exception or argv:

```bash
export PETSTORE_TOKEN=...        # or add it to config/secrets.local.sh
```

An unset variable is a hard startup error (exit 2), never an empty header.

## 2. Test before you grant

```bash
mini-ork mcp test pets
mini-ork mcp test pets --tool getPet --args '{"petId": 1}'
mini-ork mcp test pets --json
mini-ork mcp test pets --timeout 10
```

`mcp test` resolves the entry exactly as `launch` does (vault placeholders
expanded), spawns it, performs the MCP handshake, and lists the tools with
one-line descriptions. With `--tool` it performs one `tools/call` and prints the
returned content.

Exit codes: `0` ok; `1` the server failed the handshake, the tool returned an
error, or the tool is unknown; `2` a usage or config error. Only stdio servers
can be tested — an `http`/`sse` entry exits 2.

## 3. Grant it to a node

Name the server in a node's `mcp_servers` envelope (or `tools.mcp`):

```yaml
nodes:
  - name: summarize_pets
    type: implementer
    dispatch_mode: serial
    mcp_servers: [pets]
```

Before a run, `mini-ork mcp check --workflow workflow.yaml` reports whether each
grant resolves; `mini-ork mcp list` shows every registered server and whether it
is ready.

## Safety defaults

- **Read-only by default.** Only `GET` and `HEAD` operations become tools. Pass
  `--allow-writes` at import time to expose `POST`/`PUT`/`PATCH`/`DELETE`.
- **`--include opId,...`** narrows the surface to the named operations.
- **Transport policy.** `https` is always accepted; plain `http` only for
  `localhost`, `127.0.0.1` and `::1` unless the server is started with
  `--allow-insecure-http`. `import-openapi` applies the same check before it
  writes an entry (so it cannot bless a URL the server would refuse) and accepts
  `--allow-insecure-http` itself, passing it through to the entry's args. This
  keeps a bearer token off a cleartext wire by accident.
- **Bounded calls.** Requests time out after 30 s, redirects are not followed,
  and a response is capped at 1 MiB.
- **`$ref`s.** Local `#/components/...` references are inlined (depth capped at
  10, and a schema that refers back to itself collapses to a bare object, so
  cyclic schemas are safe). Parameters and request bodies may themselves be
  `$ref`s, not just their schemas. An operation with a remote `$ref` is skipped
  and logged rather than taking the whole server down.

## Secure tier

The simple tier above resolves `${NAME}` from the environment or
`config/secrets.local.sh`. For a shared or audited deployment, point the vault
at a real backend (`config/vault.yaml` — sops, OpenBao or a command backend) and
keep the same `${NAME}` references in the registry; `mini-ork vault status`
reports the active chain. No call site changes, and no secret value ever enters
the registry file.
