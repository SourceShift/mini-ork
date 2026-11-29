# Team server: roles and access

`mini-ork serve` is a single-operator server by default. Team mode adds
identities and roles on top of the scoped API keys (`mini_ork/apikeys.py`,
`mini-ork apikeys`), so a team can share one server: who may only watch, who
may start and stop runs, and who administers. Every request is attributable in
an audit log.

With team mode off — the default — behaviour is byte-identical to the
single-operator server. Nothing below applies until you opt in.

## Enable team mode

Copy `config/team.example.yaml` to `<home>/config/team.yaml` and set
`enabled: true`:

```yaml
enabled: true
tier: simple      # simple | secure
audit: true       # default
```

`<home>` is `$MINI_ORK_HOME` (or the server's `--home`).

Team mode is read per request, so flipping `enabled` takes effect without a
restart. Two configuration failures **fail closed** — every request answers
`503 {"error": ...}` rather than falling back to no auth:

- an unknown key or an unknown `tier` in `team.yaml`;
- `tier: secure` while the API-key store itself is `simple`
  (`team secure tier needs secure-tier API keys`).

### Two tiers, one config file

| tier     | what it requires                                                                 |
|----------|----------------------------------------------------------------------------------|
| `simple` | nothing beyond the API-key store; keys from either store tier work                |
| `secure` | the API-key store must be `secure` (vault-backed pepper; `mini-ork apikeys tier`) |

Start with `simple` on a laptop. Switch to `secure` when the server is shared —
no call sites change; only `tier:` in `team.yaml` (and the API-key tier) moves.

## Create a key per person

Each person gets their own key, with a role:

```bash
mini-ork apikeys create --label "alice" --scope recipe:code-fix --role viewer
mini-ork apikeys create --label "bob"   --scope recipe:code-fix --role operator
mini-ork apikeys create --label "ada"   --role admin --json
```

The token is printed once; hand it to that person and store it in their secret
manager, never in a shared file or a shell history.

- `--role viewer|operator|admin` sets the role at mint time.
- `mini-ork apikeys set-role <key_id> <role|none>` changes it. `none` clears the
  role, which makes the key unusable for team-mode requests (401) without
  revoking it. An unknown key id exits 1; an unknown role exits 2.
- `mini-ork apikeys list` shows a `ROLE` column; `list --json` includes `role`.

A key may carry recipe scopes, a role, or both: `--role admin` with no `--scope`
mints a role-only key, which is what the route table below wants. A key with
**neither** is rejected at mint time — it could authenticate nothing. Switching
a key's role does not change its secret; revoke and re-issue if the secret is
lost.

## Route → role

The middleware authenticates `Authorization: Bearer <mok_…>` against the
server's own API-key store and enforces one role per request:

| request                                                                            | requires |
|------------------------------------------------------------------------------------|----------|
| `/.well-known/*`, `/a2a`, `/health`, `/alive`, `/ready`                            | exempt   |
| `/api/v1/intake/*`, `/api/v1/chat/*`                                                | exempt   |
| `/api/v1/pty` (and every WebSocket route)                                          | `admin`  |
| any other GET or HEAD                                                              | `viewer` |
| POST, PUT, PATCH or DELETE                                                         | `operator`|

- Missing, invalid, revoked, expired or **role-less** key → `401` with
  `WWW-Authenticate: Bearer`.
- A role below the requirement → `403 {"error": "requires <role>"}`.
- On success the request carries `request.state.mo_principal =
  {"key_id", "label", "role"}` for route code (and audit).
- `OPTIONS` is exempt so browser CORS preflight — which never carries the
  credential — still works; the credentialed request that follows is enforced.

The exempt endpoints keep their **own** auth and are not protected by RBAC:

- `/a2a` and `/.well-known/*` — the A2A surface authenticates with its own
  configured API keys / service token;
- `/api/v1/intake/*` and `/api/v1/chat/*` — webhooks verify the source's HMAC
  signature;
- `/health`, `/alive`, `/ready` — liveness and readiness probes.

Write endpoints guarded by `require_token` (control, runs, node-live) accept an
operator-or-above team principal directly, so team mode needs no
`auth-tokens.txt`. The `Origin` guard (`require_local_caller`) stays in place:
it is still the CSRF defence for browser callers.

## Audit log

With `audit: true`, every non-GET/HEAD request that reaches a route — including
the ones RBAC denies — appends one JSON line to
`<home>/audit/team-access.jsonl` (mode `0600`, directory created on first
write):

```json
{"at": "2026-11-29T10:04:11.982+00:00", "key_id": "0123456789ab",
 "label": "alice", "role": "viewer", "method": "POST",
 "path": "/api/v1/task-runs/run-1/pause-cost", "status": 403}
```

Denied requests record their `401`/`403`; `key_id` is `null` when the
credential was missing or unknown. A request whose route raised is recorded
with status `500`. The line never contains the token, the query string or the
body. Reads are not logged.

Every denied request — including anonymous ones — appends a line, so the file
grows with unauthenticated traffic. Rotate or truncate it with normal
log-rotation tooling (e.g. `logrotate`); nothing in the server reads it back.


## Binding beyond localhost

`mini-ork serve` binds `127.0.0.1` by default. Bind a wider interface **only in
team mode**, and only behind TLS:

```bash
mini-ork serve --host 0.0.0.0     # with team.yaml enabled, tier: secure
```

Terminate TLS at a reverse proxy in front of the server so bearer tokens never
cross the network in the clear. Do not combine a public bind with `tier:
simple`; use `tier: secure` with vault-backed API keys.

## Browsers in team mode

The credential travels in an `Authorization: Bearer` header. A browser cannot
attach a header to a page navigation (`GET /`) or to a WebSocket handshake, so
in team mode the bundled web UI and its `/sockets/*` streams answer `401` /
close with `1008` before they ever reach a route. Team mode is for API clients
and agents; to drive the UI from a browser, put a small reverse proxy in front
that injects the Bearer header, or run the UI against a single-operator server
with team mode off.

CORS is layered outside RBAC, so a cross-origin browser client can still read a
`401`/`403` denial body — but it must send the header itself through `fetch`,
not page navigation.

## What the middleware will not do

- It never trusts `X-Mini-Ork-Home` or the `home` query parameter for
  authorization: those pick a workspace, and the credential is always checked
  against the server's own home.
- It never falls open on a broken config. A malformed `team.yaml` answers 503.
- It does not gate the exempt endpoints listed above; their own auth does.
