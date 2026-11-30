# Containerized MCP servers

By default a stdio MCP server granted to a node runs as a host process. It can
read the operator's whole filesystem — `~/.ssh`, `~/.aws`, the vault — reach the
network freely, and inherit every variable the agent CLI passes it. A registry
entry with a `container` block instead runs the server through
`docker run` / `podman run` with a hardened, read-only profile, so the server
sees only the mounts the operator granted and only the environment variables the
entry names.

The translation happens at grant time in
`mini_ork/dispatch/mcp_containers.py`, called from `normalize_entry`. Every path
that reaches a server — node dispatch (`_write_node_mcp_config`, behind the
runtime tool guard), `mini-ork mcp launch`, `mini-ork mcp test` and `mcp scan` —
goes through the same code, so a container entry cannot be resolved one way in
one path and another way in the next.

## The entry

`mini-ork mcp add` writes the block; you can also hand-edit
`<home>/config/mcp_servers.json`:

```json
{
  "mcpServers": {
    "fetch": {
      "container": {"image": "mcp/fetch:1.0", "args": ["--x"]},
      "env": {"TOKEN": "${FETCH_TOKEN}"}
    }
  }
}
```

| key       | meaning                                                             |
| --------- | ------------------------------------------------------------------- |
| `image`   | required; the image reference to run                                |
| `network` | `none` (default) or `bridge`; anything else is refused              |
| `mounts`  | list of `{src, dst, readonly}`; `readonly` defaults to `true`       |
| `memory`  | memory limit, default `512m`                                        |
| `cpus`    | CPU limit, default `1`                                              |
| `user`    | optional uid; the secure tier refuses `0` / `root`                  |
| `args`    | optional arguments passed after the image                           |

`container` is mutually exclusive with `command` / `url`, and an unknown key
inside the block is an error rather than a silently ignored typo. The entry's
`env` keeps its usual meaning and `${NAME}` placeholders expand as before.

## The default profile

A container entry becomes, in this exact order:

```
run --rm -i --init
--network <none|bridge>
--read-only
--tmpfs /tmp:rw,noexec,nosuid,size=64m
--cap-drop ALL
--security-opt no-new-privileges
--pids-limit 256
--memory <memory> --cpus <cpus>
[--user <user>]
[-e NAME ...]
[--mount type=bind,src=<src>,dst=<dst>[,readonly] ...]
<image> [args ...]
```

- `--rm -i` — one-shot, stdin/stdout only: the MCP transport is stdio.
- `--read-only` plus a small `noexec,nosuid` `/tmp` tmpfs — the server cannot
  write to its own image.
- `--cap-drop ALL`, `no-new-privileges`, `--pids-limit 256` — no capabilities,
  no privilege escalation, no fork bomb.
- `--memory` / `--cpus` — bounded resource use.
- `--network none` by default: a server that needs the network asks for
  `bridge` explicitly (`bridge` is allowed in both tiers; `host` never is).
- The image must not start with `-`: docker would parse it as another
  `docker run` flag (`-v`, `--privileged`, …) and the hardened profile would be
  bypassed in either tier.
- `--mount ...readonly` — each granted directory is read-only unless the mount
  says `readonly: false` (simple tier only; the secure tier refuses it).

Mount sources are `~`-expanded, must be absolute, and must exist when the grant
is resolved — a typo fails before the node starts, not midway through a call.
A mount `dst` must also be absolute. Neither `src` nor `dst` may contain a comma
(or quote): docker parses the `--mount` value as a comma-separated field list,
so such a value could smuggle a second `src=` past the checks.

## Secrets

An env value never appears on the command line. Only the name is:

```
-e TOKEN        # the value is copied in by the runtime from its own environment
```

The value stays in the entry's `env` (already expanded from `${NAME}` through the
vault), the agent CLI hands it to the runtime process, and `-e NAME` copies it
into the container. So `ps` and any process listing never show the token. The
same is true of `mini-ork mcp add`: `--env K=V` and `--secret NAME` write the
entry's `env`, never a flag on an argv.

This guarantee holds for `env` only. A `${NAME}` placeholder in
`container.image` or `container.args` is expanded by the grant resolver *into
the argv*, so its value is visible in `ps` next to the image and arguments —
not hidden the way an `env` value is. Keep secrets in `env`; never put them in
`args` or `image`.

## Choosing the runtime and the tier

Both live in `<MINI_ORK_HOME>/config/mcp-containers.yaml` (see
`config/mcp-containers.example.yaml`):

```yaml
runtime: auto      # auto | docker | podman
tier: simple       # simple | secure
```

- `runtime: auto` picks `docker`, else `podman`, from `PATH`. If neither is
  installed, resolving the grant raises an error naming both binaries. There is
  no host-spawn fallback.
- `tier: simple` (the default) allows any image; an unpinned tag prints one
  warning. Read-only is the default but an entry may opt out.
- `tier: secure` refuses, with a registry error:
  - an image that is not pinned as `<name>@sha256:<64 hex>`;
  - any `readonly: false` mount;
  - a mount source whose **resolved** path (symlinks followed) is `/`, the
    user's home directory, an ancestor of the home, a path inside `.ssh`,
    `.aws`, `.gnupg` or `.config/gcloud`, or the mini-ork home or engine root
    (`MINI_ORK_HOME` / `MINI_ORK_ROOT`, default `.mini-ork`) — or any ancestor
    of those. `bin/mini-ork` sets `MINI_ORK_ROOT` to the engine checkout, so a
    mount of a vendored or self-hosted engine (or anything that contains it) is
    refused: grant the narrow directory the server needs instead, not the
    checkout;
  - a `src`/`dst` containing a comma or quote (docker would read it as another
    `--mount` field);
  - a `user` whose uid part is `0` or `root`, in any syntax (`0`, `0:0`,
    `root`, `root:root`).

  An unset `user` becomes `--user 65534:65534`.

`network: bridge` is allowed in both tiers; `host` and any other value are
always refused.

A missing file means the simple tier with runtime auto-detection. A file that
cannot be honoured — bad YAML, an unknown key, an invalid value — fails closed:
an operator who configured `secure` never discovers it was quietly ignored.

## Worked example

```bash
# Run the server in a container, read-only /tmp only, no network.
mini-ork mcp add fetch --container mcp/fetch:1.0 \
    --env FETCH_TOKEN='${FETCH_TOKEN}' --mount "$HOME/data:/data"

# Exercise it before granting it to a node.
mini-ork mcp test fetch --tool fetch --args '{"url": "https://example.com"}'

# Grant it to a workflow node by name.
# nodes:
#   - name: researcher
#     mcp_servers: [fetch]
```

The node's dispatch config then runs:

```
mini-ork mcp guard --server fetch --log ... -- \
  /usr/local/bin/docker run --rm -i --init --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m --cap-drop ALL \
  --security-opt no-new-privileges --pids-limit 256 --memory 512m --cpus 1 \
  -e FETCH_TOKEN --mount type=bind,src=/home/me/data,dst=/data,readonly \
  mcp/fetch:1.0
```

For a shared or audited deployment, pin the image and turn on the secure tier:

```yaml
runtime: auto
tier: secure
```

```bash
mini-ork mcp add fetch \
    --container 'mcp/fetch@sha256:0123…' \
    --env FETCH_TOKEN='${FETCH_TOKEN}'
```

The worked example needs no daemon beyond the docker or podman already on the
machine, no server, and no network round-trip from mini-ork itself.
