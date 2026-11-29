# AIO Sandbox workspace backend — one browser+MCP container per agent

[AIO Sandbox](https://github.com/agent-infra/sandbox) ("All-in-One", agent-infra /
ByteDance) is a single docker image that bundles a shell, a file API, a Chromium
browser (CDP), VNC, code-server, Jupyter and an MCP endpoint behind one HTTP API
on port 8080. Selecting `MO_SANDBOX_BACKEND=aio` runs each agent inside that
image with the image's **own** entrypoint (so the browser and MCP tools are
actually up), published on `127.0.0.1` only with a per-box random API key. Agents
inside the box get `MO_AIO_URL` / `MO_AIO_API_KEY`, so they can drive the browser
and MCP tools at `$MO_AIO_URL/mcp`.

The transport is the ordinary docker backend's unchanged — `docker exec`, the
bind-mounted shared drive at `/workspace`, and the `mo.sandbox=1` label for the
TTL sweep. The first pull is a large image (Chromium, code-server, Jupyter).

## Simple tier (Docker or colima on a laptop)

```bash
MO_SANDBOX_BACKEND=aio mini-ork run ...
# optional: isolate only the agent (scope=agent); tools run on the host
MO_SANDBOX_SCOPE=agent MO_SANDBOX_BACKEND=aio mini-ork run ...
```

That's it: Docker (or colima) pulls the image on first run, the container boots
its own services, and mini-ork waits for `GET /v1/sandbox` before running the
agent.

## Secure tier (shared or cloud use)

- The AIO API is published on **loopback only** (`-p 127.0.0.1::8080` — an
  ephemeral host port, never `0.0.0.0`): whoever reaches that API gets arbitrary
  shell execution, so it is never bound to all interfaces.
- Every box gets a **per-box random key** (`secrets.token_urlsafe(32)`), passed
  by bare `-e SANDBOX_API_KEY` — the value rides the subprocess `env=`, never
  `docker run` argv, a log line, or an exception message.
- `MO_AIO_BROWSER=1` is the **only** path to `--security-opt
  seccomp=unconfined` (Chromium needs it) and is off by default; with the browser
  off, `DISABLE_BROWSER=true` / `DISABLE_VNC=true` are set instead.
- Env crosses into the agent through the shared `_container_env` allowlist —
  never the host shell identity or unrelated secrets.
- Leaked containers are swept by the existing docker TTL reaper (`mo.sandbox=1`
  label): `mini-ork sandbox-gc --backend docker`.
- For scale-out, run the same backend on remote node VMs (see
  [remote-nodes.md](remote-nodes.md)): the backend is name-agnostic, so a remote
  node with Docker installed uses AIO exactly as the laptop does.

## Environment variables

| Variable | Meaning | Default |
|---|---|---|
| `MO_SANDBOX_BACKEND` | select this backend | `aio` (must be set) |
| `MO_SANDBOX_IMAGE` | the AIO image | `ghcr.io/agent-infra/sandbox:1.11.0` |
| `MO_SHARED_DRIVE_ROOT` | host dir bind-mounted at `/workspace` | required (no default) |
| `MO_SANDBOX_CPU` | `--cpus` for the container | unset |
| `MO_SANDBOX_MEMORY` | `--memory` for the container | unset |
| `MO_AIO_BROWSER` | enable Chromium + `seccomp=unconfined` (`1/true/yes/on`) | off |
| `MO_AIO_READY_TIMEOUT` | seconds to wait for `GET /v1/sandbox` → 200 | `120` |

A malformed `MO_AIO_BROWSER` or `MO_AIO_READY_TIMEOUT` fails the run with an
error naming the variable — never a silent fallback.

## What agents see

| Variable | Value |
|---|---|
| `MO_AIO_URL` | `http://127.0.0.1:8080` (the container's own loopback) |
| `MO_AIO_API_KEY` | the per-box API key |

The MCP endpoint is `$MO_AIO_URL/mcp`; the shell API is `POST /v1/bash/exec`;
ports inside the box are reachable at `/proxy/{port}/`.

## Caveats

- The image runs as user `gem` (uid 1000), so bind-mounted files are written as
  uid 1000.
- colima shares `$HOME` into the VM but not `/var/folders` — keep
  `MO_SHARED_DRIVE_ROOT` under a path the VM actually mounts.
- Bare `python3` inside the image is Ubuntu's 3.10; Python 3.11/3.12 are at
  `/usr/local/bin/python3.11` / `/usr/local/bin/python3.12`.
