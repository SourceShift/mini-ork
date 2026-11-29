# BoxLite workspace backend — one hardware-isolated micro-VM per agent

[BoxLite](https://github.com/boxlite-ai/boxlite) (Apache-2.0) is an embeddable,
daemonless micro-VM runtime: each box is a hardware-isolated VM
(Hypervisor.framework on macOS, KVM on Linux) that runs any OCI image, with no
root and no background service. Selecting it makes each agent's commands run in
its own box with the run's shared drive bind-mounted at `/workspace`.

BoxLite is a natural peer of the existing `docker` and `microvm` backends, and it
adds two things those lack:

- a **list API** (`list_info()`), so a box leaked by a crashed run can actually be
  reaped by age (`mini-ork sandbox-gc --backend boxlite`);
- **per-box egress control** (`allow_net`), so a box can reach only the hosts you
  name — or none at all.

## Host requirements

- macOS with Apple Silicon (Hypervisor.framework), or Linux with `/dev/kvm`.
- Python >= 3.10 (mini-ork itself needs >= 3.11).
- No root, no daemon, no cloud account.

## Simple tier (laptop, no server)

```bash
pip install 'mini-ork[boxlite]'
MO_SANDBOX_BACKEND=boxlite MO_SANDBOX_IMAGE=python:3.12-slim mini-ork run ...
# optional: isolate only the agent (scope=agent); tools run on the host
MO_SANDBOX_SCOPE=agent MO_SANDBOX_BACKEND=boxlite MO_SANDBOX_IMAGE=python:3.12-slim mini-ork run ...
```

That's it: after `pip install 'mini-ork[boxlite]'` the SDK is present, the box
boots on the host's hypervisor, and there is no daemon to start and no account to
sign up for.

## Secure tier (shared or cloud use)

Restrict egress per box so an agent can reach only what it must:

```bash
export MO_SANDBOX_BACKEND=boxlite
export MO_SANDBOX_IMAGE=python:3.12-slim
export MO_SANDBOX_NETWORK=allowlist
export MO_SANDBOX_ALLOW_NET=api.anthropic.com,github.com
# or drop the network entirely: MO_SANDBOX_NETWORK=none
```

Fail-closed: `MO_SANDBOX_NETWORK=allowlist` with an empty (or all-blank)
`MO_SANDBOX_ALLOW_NET` refuses to boot rather than booting with full egress.
Only the shared `_container_env` allowlist crosses into the box — never the host
shell identity or unrelated secrets — and the drive is the only host path
mounted. Leaked boxes are reaped by TTL:

```bash
mini-ork sandbox-gc --backend boxlite        # TTL from MO_SANDBOX_MAX_AGE
```

For scale-out, run the same backend on remote node VMs (see
[remote-nodes.md](remote-nodes.md)): the backend is name-agnostic, so a remote
node that has the SDK installed uses BoxLite exactly as the laptop does.

## Environment variables

| Variable | Meaning | Default |
|---|---|---|
| `MO_SANDBOX_BACKEND` | select this backend | `boxlite` (must be set) |
| `MO_SANDBOX_IMAGE` | OCI image the box boots | required (no default) |
| `MO_SHARED_DRIVE_ROOT` | host dir bind-mounted at `/workspace` | required (no default) |
| `MO_SANDBOX_CPU` | CPUs for the box (float) | unset (SDK default) |
| `MO_SANDBOX_MEMORY` | memory for the box, MiB (int) | unset (SDK default) |
| `MO_SANDBOX_NETWORK` | `full` \| `allowlist` \| `none` | `full` |
| `MO_SANDBOX_ALLOW_NET` | comma-separated hosts for `allowlist` | empty |
| `MO_SANDBOX_MAX_AGE` | reap TTL in seconds | 21600 (6 h) |

A malformed `MO_SANDBOX_CPU` or `MO_SANDBOX_MEMORY` fails the run with an error
naming the variable — never a silent fallback.

## Live smoke

```bash
python3.11 scripts/smoke_boxlite_workspace.py [IMAGE]
```

Boots one box, exercises exec/spawn/timeout/exit-code behaviour and the
`sweep_boxes` reap, then tears it down. Exits 2 with a clear message when the SDK
is not installed.
