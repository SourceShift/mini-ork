# API keys

mini-ork mints scoped, expiring, revocable API keys for callers of the server
(the A2A surface consumes them). A key is presented as a bearer token; the
store keeps only an HMAC-SHA256 `digest` of its secret, so a leaked store
cannot be replayed. This page is the operator guide; the module is
`mini_ork/apikeys.py` and the CLI is `mini-ork apikeys`.

## Two tiers, one config file

`<home>/config/apikeys.yaml` (copy `config/apikeys.example.yaml`) chooses the
tier. A missing file means `simple`.

| tier     | pepper lives in                                            | use for                          |
|----------|------------------------------------------------------------|----------------------------------|
| `simple` | `<home>/config/apikeys.pepper` (mode `0600`), auto-created  | a laptop, no infrastructure      |
| `secure` | the vault, resolved as `MO_APIKEY_PEPPER`; the chain must include a protected backend (`sops`, `command`, `openbao`) | shared and audited deployments |

`simple` needs nothing beyond a working directory. `secure` needs a real secret
store: it fails closed with a clear error when `MO_APIKEY_PEPPER` does not
resolve, when a configured backend cannot serve values, or when the vault chain
has no protected backend (an env/file-only chain is the `simple` tier's store;
a chain that merely *includes* a protected backend is what readiness checks,
since `env` always wins a lookup). The secure tier never reads or writes
`config/apikeys.pepper`.

Run `mini-ork apikeys tier` to see which tier is configured and whether it is
ready; it exits 0 when ready and 1 when not, and it never prints the pepper.

## Commands

```bash
# Mint a key. The token is printed once on stdout (JSON with --json).
mini-ork apikeys create --label "ci:code-fix" --scope recipe:code-fix
mini-ork apikeys create --label "ci:all" --scope '*'            # simple tier only
mini-ork apikeys create --label "ci:code-fix" --scope recipe:code-fix \
    --expires-days 30 --json

# List keys: key_id, label, scopes, status (active|revoked|expired), expires.
mini-ork apikeys list
mini-ork apikeys list --json

# Revoke a key by id. Exit 0 when revoked, 1 when the id is unknown.
mini-ork apikeys revoke <key_id>

# Show the tier and its readiness. Exit 0 when ready, 1 when not.
mini-ork apikeys tier
```

Usage errors, a bad tier configuration, and an invalid scope all exit 2 with
the message on stderr.

## What is stored, and what never is

- **At rest:** `<home>/apikeys.json` (mode `0600`) holds, per key, the `label`,
  `scopes`, an HMAC-SHA256 `digest` of the secret part, `created_at`,
  `expires_at` and `revoked_at`. The simple-tier pepper is a separate `0600`
  file. Writes are atomic (a temp file in the same directory, then
  `os.replace`) and serialised with an `fcntl.flock`.
- **Never stored or logged:** the token. `create` is the only command that
  emits it, exactly once, with a stderr reminder to store it now. No exception
  message, log line or argv carries a token, a secret or a pepper — not even on
  an error path. Do not pass a token as a command-line argument; there is no
  `verify <token>` and no `--token` flag.

The verification order is parse → look up → revoked → expired → digest
comparison → scope, so a revoked key reports `revoked` even if it is also past
its expiry, and a malformed token reports `malformed` without raising.

## Scopes, expiry and revocation

- **Scopes** are `recipe:<id>` (the id matches `^[a-z0-9][a-z0-9-]{0,63}$`) or,
  in the `simple` tier only, the wildcard `*`. A key must name at least one
  scope; the `secure` tier rejects `*` — secure keys must name recipes.
- **Expiry:** `simple` defaults to no expiry; `secure` defaults to 90 days with
  a maximum of 365. `--expires-days` sets it explicitly; `create` reports the
  effective `expires_at` in its record, so you can confirm what you got.
- **Revocation** is recorded (`revoked_at`) and immediate. Revoking an unknown
  id returns a failure (CLI exit 1); revoking an already-revoked key is a
  no-op that keeps the first `revoked_at`.

## Switching tiers: re-issue every key

The tier is a property of the pepper. Switching from `simple` to `secure` (or
rotating either pepper) changes the pepper, so every existing key stops
verifying — it fails with `bad_secret`, by design. **Re-issue** the keys after
a tier switch or a pepper rotation; do not treat the failure as a lost store.
