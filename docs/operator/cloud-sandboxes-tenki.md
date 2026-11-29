# Running agents in Tenki (Luxor) microVMs

`provider: tenki` runs a run's agent nodes in a [Tenki](https://tenki.cloud)
(now branded Luxor) Ubuntu microVM. It works the same way as the Daytona
provider ([`cloud-sandboxes-daytona.md`](cloud-sandboxes-daytona.md)): one
microVM per run, a node-agent booted inside it from your engine, the ordinary
remote-node protocol on top, and the microVM deleted when the run ends. The
shared machinery is `mini_ork/remote/providers/sandbox_node.py`; the Tenki
adapter is `mini_ork/remote/providers/tenki.py`.

## Quick start

```bash
pip install 'mini-ork[tenki]'
echo "export LUXOR_API_KEY='lx_…'" >> "$MINI_ORK_HOME/config/secrets.local.sh"
cp config/environments/tenki.yaml.example "$MINI_ORK_HOME/config/environments/tenki.yaml"

PYTHONPATH=. python3 scripts/smoke_sandbox_node.py --provider tenki   # one microVM
mini-ork run code-fix <kickoff> --placement remote --env tenki
```

## Connection

The connection is configured with environment variables, never under
`provider_options`, because `create`, `attach`, `release` and `reap` run in
separate processes that only see the environment — an inline value would apply
to `create` alone and leave the other verbs reaching the wrong server or
workspace.

- `LUXOR_BASE_URL` (else `TENKI_BASE_URL`) — the API endpoint.
- `LUXOR_WORKSPACE_ID` (else `TENKI_WORKSPACE_ID`) — the workspace; passed to
  `create`/`list` when set.
- `LUXOR_API_KEY` / `LUXOR_AUTH_TOKEN` (else `TENKI_API_KEY` /
  `TENKI_AUTH_TOKEN`) — the credential, read through the vault chain
  (`$MINI_ORK_HOME/config/secrets.local.sh`, or a sops/pass/op/OpenBao backend
  in `config/vault.yaml`).

```bash
export LUXOR_API_KEY='lx_…'   # or the vault chain
# export LUXOR_BASE_URL=https://api.example.com
# export LUXOR_WORKSPACE_ID=ws_…
```

## What differs from Daytona

| | Tenki | Daytona |
|---|---|---|
| Isolation | Ubuntu microVM, `allow_inbound=True` | container (VM classes available) |
| Port auth | public URL; the node-agent bearer token is the lock | per-sandbox preview token |
| Idempotency | `mo.run` / `mo.node` tags + exact-case metadata (names not documented unique) | unique sandbox name `mo-<run_id>` |
| Lifetime | `max_duration` (seconds); the sandbox is *paused*, not deleted, at the cap | `ttl_minutes`, enforced server-side |
| Default image | Ubuntu 24.04, `tenki` user (uid 1000), Python 3.12, git | Python 3.14, git, Node 25, `claude`, `opencode` |
| CPU / memory | `cpu_cores`, `memory_mb` (even; GiB × 1024) | profile `resources` (image path) |
| Egress allowlist | `allow_outbound=True` + `allow_domains` | `domain_allow_list` |

## Images / snapshots

Tenki's default image is Ubuntu 24.04 with Python 3.12 and git, and a **5 GiB**
disk that is already ~56 % used fresh — `disk_size_gb` defaults to 20. Name
another image in `provider_options.image`. `resources.cpus` maps to
`cpu_cores`, `resources.memory` to `memory_mb` (must be even), and
`resources.disk` overrides the disk size.

## Security

The node URL is public: `sandbox.expose_port(7091)` returns a generated
`https://…sb.tenki.sh` host with no platform auth. The lock is the node-agent's
own per-sandbox bearer token, written to a 0600 file inside the microVM and read
only into the node-agent's own env (spawned agents never inherit it). The
provider's HTTPS edge terminates TLS and the node-agent is started with
`--edge-tls` (it binds `0.0.0.0`), so the only cleartext hop is inside Tenki's
own network, which already controls the VM. Credentials flow only through the
vault chain: the simple tier is `$MINI_ORK_HOME/config/secrets.local.sh`, the
secure tier a sops/pass/op/OpenBao backend in `config/vault.yaml`. Egress is
restricted with `network: allowlist` + `allow_domains`.

## Verified

Fake-SDK unit tests only (`tests/unit/test_tenki_provider.py`). The live check is
`PYTHONPATH=. python3 scripts/smoke_sandbox_node.py --provider tenki` and it has
not been run yet.
