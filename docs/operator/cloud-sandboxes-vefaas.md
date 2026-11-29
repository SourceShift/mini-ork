# Running agents in BytePlus veFaaS cloud sandboxes

`provider: vefaas` runs a run's agent nodes in a
[BytePlus Function Service (veFaaS)](https://www.byteplus.com/en/product/vefaas)
Cloud Sandbox — a managed per-session instance of the AIO
`all-in-one-sandbox` image. It works the same way as the Daytona provider
([`cloud-sandboxes-daytona.md`](cloud-sandboxes-daytona.md)): one sandbox per
run, a node-agent booted inside it from your engine, the ordinary remote-node
protocol on top, and the sandbox deleted when the run ends. The shared
machinery is `mini_ork/remote/providers/sandbox_node.py`; the veFaaS adapter is
`mini_ork/remote/providers/vefaas.py`.

> **Status: experimental.** The control plane (create / describe / list / kill
> over the veFaaS OpenAPI with BytePlus SigV4) is a direct port of deer-flow's
> byte-checked `community/vefaas_sandbox/` client. The data plane is the
> instance's AIO HTTP API through the Sandbox App's access domain. The parts
> **not yet verified end to end on veFaaS** are:
>
> - the node-agent hop through the AIO port proxy `/proxy/7091/` (documented by
>   AIO, not exercised against a live veFaaS instance);
> - streamed responses through that proxy;
> - the ~900 s per-request gateway cap versus long node-agent streams.
>
> Run the live check with `PYTHONPATH=. python3 scripts/smoke_sandbox_node.py
> --provider vefaas` before relying on it.

## Quick start (laptop)

```bash
# In the BytePlus console: create a Sandbox Application from the
# all-in-one-sandbox image (note its FunctionId), then attach an API Gateway
# access domain to it (note the domain).
echo "export BYTEPLUS_ACCESS_KEY_ID='…'" >> "$MINI_ORK_HOME/config/secrets.local.sh"
echo "export BYTEPLUS_SECRET_ACCESS_KEY='…'" >> "$MINI_ORK_HOME/config/secrets.local.sh"
export BYTEPLUS_VEFAAS_SANDBOX_APP_ID='<FunctionId>'
export BYTEPLUS_VEFAAS_SANDBOX_BASE_URL='https://<access-domain>'
cp config/environments/vefaas.yaml.example "$MINI_ORK_HOME/config/environments/vefaas.yaml"

PYTHONPATH=. python3 scripts/smoke_sandbox_node.py --provider vefaas   # one sandbox
mini-ork run code-fix <kickoff> --placement remote --env vefaas
```

## Two tiers

### Simple (laptop)

- AK/SK (and, if you use them, `BYTEPLUS_SESSION_TOKEN` and
  `BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN`) in
  `$MINI_ORK_HOME/config/secrets.local.sh` — the zero-setup tier of the vault
  chain (env, then that file, then a backend in `config/vault.yaml`).
- The connection settings are plain environment variables (exported in your
  shell): `BYTEPLUS_REGION` (default `ap-southeast-1`), the two required ones
  (`BYTEPLUS_VEFAAS_SANDBOX_APP_ID`, `BYTEPLUS_VEFAAS_SANDBOX_BASE_URL`), and
  optionally `BYTEPLUS_VEFAAS_ENDPOINT` and `BYTEPLUS_VEFAAS_ACCESS_HEADER`
  (the header-name half of the gateway key pair).
- Works after copying the example config; no server, no daemon, no extra SDK.

### Secure (shared/hostile deployment)

- Put `BYTEPLUS_ACCESS_KEY_ID` / `BYTEPLUS_SECRET_ACCESS_KEY` through a real
  backend (`sops`, `pass`, `op`, or OpenBao in `config/vault.yaml`), exactly
  like every other provider.
- Use an STS session token (`BYTEPLUS_SESSION_TOKEN`) so the long-lived AK/SK
  never sits on a run host.
- Enable gateway key auth on the Sandbox App route with a configurable header
  (`BYTEPLUS_VEFAAS_ACCESS_HEADER`) **other than `Authorization`** and its key
  in `BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN` (the two are set together, or
  neither) — see the header-collision rule below — or leave it off and let the
  node-agent's own per-sandbox bearer be the lock.

## What differs from Daytona

| | veFaaS | Daytona |
|---|---|---|
| Isolation | managed AIO sandbox instance (per session) | container (VM classes available) |
| Port auth | AIO gateway header (`X-Faas-Instance-Name`), optional gateway key | per-sandbox preview token |
| Idempotency | `mo.run` / `mo.node` metadata (the id is generated, no name) | unique sandbox name `mo-<run_id>` |
| Lifetime | `Timeout` minutes (3–1440), enforced server-side | `ttl_minutes`, enforced server-side |
| Default image | AIO `all-in-one-sandbox`: `gem` (uid 1000), `python3.11`/`python3.12`, git | Python 3.14, git, Node 25, `claude`, `opencode` |
| CPU / memory | `CpuMilli` = `cpus` × 1000, `MemoryMB` = `memory` GiB × 1024 | profile `resources` (image path) |
| Egress allowlist | not wired yet (fails closed) | `domain_allow_list` |

## Connection settings are environment-only

`BYTEPLUS_VEFAAS_SANDBOX_APP_ID`, `BYTEPLUS_VEFAAS_SANDBOX_BASE_URL`,
`BYTEPLUS_REGION`, `BYTEPLUS_VEFAAS_ENDPOINT` and `BYTEPLUS_VEFAAS_ACCESS_HEADER`
are plain environment variables, never `provider_options`. The reason is the
same as the boxd, Tenki and OpenSandbox providers: `create`, `attach`,
`release` and `reap` run in separate processes that only see the environment,
so an inline `provider_options` value would apply to `create` alone and leave
the other verbs unable to re-find or delete the sandbox (which keeps billing).
Naming `function_id`, `sandbox_base_url`, `region`, `endpoint` or
`access_header` in `provider_options` fails closed naming the environment
variable to set instead. `BYTEPLUS_VEFAAS_SANDBOX_BASE_URL` must be `https://`
and carry no userinfo; `BYTEPLUS_VEFAAS_ENDPOINT` must be `https://` and carry
no userinfo.

The credentials — `BYTEPLUS_ACCESS_KEY_ID`, `BYTEPLUS_SECRET_ACCESS_KEY`,
`BYTEPLUS_SESSION_TOKEN` and `BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN` — resolve
through the vault chain and fail closed. The gateway key pair is fail-closed:
setting `BYTEPLUS_VEFAAS_ACCESS_HEADER` without
`BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN`, or the reverse, is an error before any
API call.

## Security

The node URL is the Sandbox App's AIO access domain with the port proxy
`/proxy/7091`, routed by `X-Faas-Instance-Name: <SandboxId>` (or a
`{sandbox_id}` placeholder in the base URL). The node-agent binds `127.0.0.1`,
so its per-sandbox bearer token never leaves the sandbox except through the
gateway. The bearer is a 0600 file inside the sandbox, read only into the
node-agent's own env. Credentials flow only through the vault chain, and error
messages name the action and the API error code — never the AK, SK, session
token, gateway token or node-agent bearer.

**Header-collision rule.** The node-agent authenticates with
`Authorization: Bearer <token>`, so a gateway token configured with
`BYTEPLUS_VEFAAS_ACCESS_HEADER=Authorization` would need the same header twice.
That fails closed before any API call: disable key auth on the Sandbox App
route, or use a different header (e.g. `X-Api-Key`).

## Verified

Fake-`_http` unit tests only (`tests/unit/test_vefaas_provider.py`), including
an independent recomputation of the SigV4 signature. The live check is
`PYTHONPATH=. python3 scripts/smoke_sandbox_node.py --provider vefaas` and it
has not been run yet — see the experimental caveats at the top.
