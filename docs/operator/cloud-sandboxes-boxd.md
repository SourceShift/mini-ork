# Running agents in boxd microVMs

`provider: boxd` runs a run's agent nodes in a [boxd](https://boxd.sh) Ubuntu
microVM. It works the same way as the Daytona provider
([`cloud-sandboxes-daytona.md`](cloud-sandboxes-daytona.md)): one microVM per
run, a node-agent booted inside it from your engine, the ordinary remote-node
protocol on top, and the microVM deleted when the run ends. The shared machinery
is `mini_ork/remote/providers/sandbox_node.py`; the boxd adapter is
`mini_ork/remote/providers/boxd.py`.

## Quick start

```bash
pip install 'mini-ork[boxd]'
echo "export BOXD_API_KEY='bxd_…'" >> "$MINI_ORK_HOME/config/secrets.local.sh"
cp config/environments/boxd.yaml.example "$MINI_ORK_HOME/config/environments/boxd.yaml"

PYTHONPATH=. python3 scripts/smoke_sandbox_node.py --provider boxd   # one microVM
mini-ork run code-fix <kickoff> --placement remote --env boxd
```

## Connection

The connection is configured with environment variables, never under
`provider_options`, because `create`, `attach`, `release` and `reap` run in
separate processes that only see the environment — an inline value would apply
to `create` alone and leave the other verbs reaching the wrong region or
server.

- `BOXD_REGION` — the boxd region: `fra` or `nyc` (default: the SDK's default).
- `BOXD_ORG` — the boxd organization; passed to `create`/`list`/`get` when set.
- `BOXD_BASE_URL` — override the API endpoint.
- `BOXD_API_KEY` — the API key (a `bxd_…` credential), read through the vault
  chain (`$MINI_ORK_HOME/config/secrets.local.sh`, or a sops/pass/op/OpenBao
  backend in `config/vault.yaml`).

```bash
export BOXD_API_KEY='bxd_…'   # or the vault chain
export BOXD_REGION=nyc
# export BOXD_ORG=acme
# export BOXD_BASE_URL=https://api.example.com
```

## What differs from Daytona

| | boxd | Daytona |
|---|---|---|
| Isolation | Ubuntu microVM, `isolated=True` (no private network, no boxd creds inside) | container (VM classes available) |
| Port auth | public URL; the node-agent bearer token is the lock | per-sandbox preview token |
| Idempotency | `mo.run` / `mo.node` labels (names stay reserved after delete) | unique sandbox name `mo-<run_id>` |
| Lifetime | `delete_after` server-side delete timer (seconds) | `ttl_minutes`, enforced server-side |
| Default image | Ubuntu 24.04, `boxd` user, Python 3.12, git, uv, node | Python 3.14, git, Node 25, `claude`, `opencode` |
| CPU / memory | `vcpu` in 1/2/4/8, memory fixed at 4 GiB × vcpu | profile `resources` (image path) |
| Egress allowlist | `set_egress_allow` (`network: allowlist` + `allow_domains`) | `domain_allow_list` |

## Images / snapshots

boxd's default image is Ubuntu 24.04 with Python 3.12, git, uv and node. Name
another image or a snapshot in `provider_options.image` /
`provider_options.snapshot`. Sizes are set with `resources.cpus` (1/2/4/8) and
`resources.memory` (must equal `cpus × 4` GiB); `resources.disk` passes through
as the microVM disk.

## Security

The node URL is public: boxd's HTTPS edge serves `https://<name>.boxd.sh` (or
`https://<name>.nyc.boxd.sh`) with no platform auth, and port 7091 is exposed
through a named `agent` subdomain proxy that skips bot protection. The lock is
the node-agent's own per-sandbox bearer token, written to a 0600 file inside the
microVM and read only into the node-agent's own env (spawned agents never
inherit it). The provider's HTTPS edge terminates TLS and the node-agent is
started with `--edge-tls` (it binds `0.0.0.0`), so the only cleartext hop is
inside boxd's own network, which already controls the VM. The microVM is created
with `isolated=True`, so no boxd credentials and no private network reach inside
it. Credentials flow only through the vault chain: the simple tier is
`$MINI_ORK_HOME/config/secrets.local.sh`, the secure tier a sops/pass/op/OpenBao
backend in `config/vault.yaml`. Egress is restricted with `network: allowlist` +
`allow_domains`.

## Verified

Fake-SDK unit tests only (`tests/unit/test_boxd_provider.py`). The live check is
`PYTHONPATH=. python3 scripts/smoke_sandbox_node.py --provider boxd` and it has
not been run yet.
