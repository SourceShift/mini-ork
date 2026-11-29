# Running agents in OpenSandbox sandboxes

`provider: opensandbox` runs a run's agent nodes in an
[OpenSandbox](https://github.com/opensandbox-group/OpenSandbox) sandbox — a
container on a server *you* host (Docker or Kubernetes). It works the same way
as the Daytona provider
([`cloud-sandboxes-daytona.md`](cloud-sandboxes-daytona.md)): one sandbox per
run, a node-agent booted inside it from your engine, the ordinary remote-node
protocol on top, and the sandbox deleted when the run ends. The shared machinery
is `mini_ork/remote/providers/sandbox_node.py`; the OpenSandbox adapter is
`mini_ork/remote/providers/opensandbox.py`.

OpenSandbox is the only cloud provider with a fully local tier: run
`opensandbox-server` on your own Docker host, no account and no cloud bill.

## Quick start (laptop)

```bash
pip install 'mini-ork[opensandbox]' opensandbox-server
opensandbox-server init-config ~/.sandbox.toml --example docker
# edit ~/.sandbox.toml: set network_mode = "bridge" — mini-ork needs the execd
# proxy (the server's default host mode would give every sandbox the host's
# port 7091)
OPENSANDBOX_INSECURE_SERVER=YES opensandbox-server
export OPEN_SANDBOX_DOMAIN=localhost:8080
cp config/environments/opensandbox.yaml.example "$MINI_ORK_HOME/config/environments/opensandbox.yaml"

PYTHONPATH=. python3 scripts/smoke_sandbox_node.py --provider opensandbox   # one sandbox
mini-ork run code-fix <kickoff> --placement remote --env opensandbox
```

## Two tiers

The connection is environment-only. `OPEN_SANDBOX_DOMAIN` and
`OPEN_SANDBOX_API_KEY` resolve through the vault chain, while
`OPEN_SANDBOX_PROTOCOL` and `OPEN_SANDBOX_ALLOW_INSECURE_REMOTE` are plain
environment variables.

### Simple (laptop, local server)

- `opensandbox-server` on your own Docker, `network_mode = "bridge"`, started
  with `OPENSANDBOX_INSECURE_SERVER=YES` so it needs no API key.
- `OPEN_SANDBOX_DOMAIN=localhost:8080`, `OPEN_SANDBOX_PROTOCOL` defaults to
  `http` on a loopback address. The node-agent binds `127.0.0.1` and is reached
  through OpenSandbox's execd proxy, which forwards to `127.0.0.1:7091` and
  checks the per-sandbox access token in `X-EXECD-ACCESS-TOKEN` before proxying.
- No account, no key export, works after copying the example config.

### Secure (Kubernetes runtime, shared/hostile deployment)

- Run the OpenSandbox server on Kubernetes and reach it over `https`
  (`OPEN_SANDBOX_PROTOCOL=https`).
- Put `OPEN_SANDBOX_API_KEY` through the vault chain (sops, `pass`, `op` or
  OpenBao in `config/vault.yaml`), exactly like every other provider; optionally
  enable `secure_access` on the server.
- The cleartext guard refuses `http` to a non-loopback server unless
  `OPEN_SANDBOX_ALLOW_INSECURE_REMOTE=true` is set explicitly — that switch is
  unsafe and documented as such, because it lets the node-agent bearer token
  cross the network in cleartext. Keep it off.

## What differs from Daytona

| | OpenSandbox | Daytona |
|---|---|---|
| Isolation | container on your own Docker/Kubernetes | container (VM classes available) |
| Port auth | execd proxy + per-sandbox `X-EXECD-ACCESS-TOKEN` header | per-sandbox preview token |
| Idempotency | `mo.run` / `mo.node` metadata (the server generates the id, no name) | unique sandbox name `mo-<run_id>` |
| Lifetime | server-side `timeout` (default 6 h) | `ttl_minutes`, enforced server-side |
| Default image | `python:3.11-bookworm` (deer-flow's choice), root, git | Python 3.14, git, Node 25, `claude`, `opencode` |
| CPU / memory | profile `resources.cpus`/`memory` → `resource.cpu`/`resource.memory` | profile `resources` (image path) |
| Egress allowlist | not wired yet (fails closed) | `domain_allow_list` |

## Images / resources

The default image is `python:3.11-bookworm` (Debian bookworm, root, `HOME=/root`,
git present). Name another image in `provider_options.image`.
`resources.cpus` maps to `resource.cpu` and `resources.memory` to
`resource.memory` (`4g` → `4Gi`).

## Security

The node URL is the OpenSandbox execd proxy (`<host>/proxy/7091` on the Docker
bridge network). Every request must carry the sandbox's
`X-EXECD-ACCESS-TOKEN` header (returned by `get_endpoint()`), which is a second
lock in front of the node-agent's own per-sandbox bearer token (a 0600 file
inside the sandbox, read only into the node-agent's own env). The node-agent
binds `127.0.0.1`, so the bearer never leaves the sandbox except through the
token-checking proxy. The adapter refuses a host-mode endpoint
(`network_mode = host` returns the bare `<host>:<port>`) and refuses `http` to a
non-loopback server unless `OPEN_SANDBOX_ALLOW_INSECURE_REMOTE=true` is set
explicitly. The same cleartext guard also inspects the host `get_endpoint()`
reports (the server's configured public host), so an SSH tunnel whose connection
domain is loopback but whose server reports a non-loopback endpoint host is
refused rather than handed an off-box `http://` node URL. Credentials flow only
through the vault chain; the API key is optional for a local insecure server.

## Verified

Fake-SDK unit tests only (`tests/unit/test_opensandbox_provider.py`). The live
check is `PYTHONPATH=. python3 scripts/smoke_sandbox_node.py --provider
opensandbox` and it has not been run yet.
