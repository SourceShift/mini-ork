"""Manage the MCP server registry and audit what a workflow grants.

Nodes reach MCP servers by name; this command owns the other half of that
reference — the connection definition and its auth — and can tell you, before a
run, whether the servers a recipe grants will actually resolve.

Metadata-only, like ``mini-ork providers``: values enter through a hidden
prompt or standard input and land in the owner-only secret store. The registry
file itself holds ``${NAME}`` references, so it stays committable.
"""

from __future__ import annotations

import getpass
import json
import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

import yaml

from mini_ork.dispatch.mcp_registry import (
    McpRegistryError,
    load_registry,
    node_mcp_grants,
    operator_registry_path,
    registry_paths,
    resolve_grant,
    write_entry,
    remove_entry,
)
from mini_ork.dispatch.mcp_proxy import run_proxy
from mini_ork.dispatch.vault import vault_environment
from mini_ork.dispatch.secrets import (
    SecretStoreError,
    read_secret_exports,
    secret_store_path,
    write_secret_exports,
)


_USAGE = """Usage:
  mini-ork mcp list [--json]
  mini-ork mcp add <name> (--url <url> | --command <cmd> | --container <image>) [options]
  mini-ork mcp rm <name>
  mini-ork mcp check [--workflow <workflow.yaml>]
  mini-ork mcp launch <name>
  mini-ork mcp proxy <name>
  mini-ork mcp import-openapi <name> --spec <file> --base-url <url> [options]
  mini-ork mcp add-kb <name> --template dify|ragflow --base-url <url>
      --auth-env NAME [--dataset ID]... [--replace]
  mini-ork mcp test <name> [--tool <tool> [--args <json>]]
      [--accept-risk RULE[,RULE]] [--json] [--timeout N]
  mini-ork mcp scan <name> [--json] [--timeout N]
  mini-ork mcp guard --server <name> [--log <path>] -- <command> [args...]

Options for `add` (repeatable):
  --header K=V     HTTP header, e.g. --header 'Authorization=Bearer ${ARXIV_TOKEN}'
  --arg V          stdio server argument
  --env K=V        stdio server environment variable
  --secret NAME    prompt for NAME's value and store it owner-only (0600)
  --replace        overwrite an existing entry

Container options for `add` (mutually exclusive with --command/--url):
  --container IMAGE  run a stdio server through docker/podman with a hardened,
                     read-only profile; the image may be a digest pin
  --network none|bridge  container network (default none; host is refused)
  --mount SRC:DST[:rw]   bind mount, read-only unless it ends in :rw (repeatable)
  --memory M       memory limit (default 512m)
  --cpus N         CPU limit (default 1)
  --user U         run as this uid; the secure tier refuses 0/root

A container entry's `env` values reach the server through `-e NAME` only: the
value is copied in from the runtime's environment and never appears in argv.
The `container` block is translated by `mini_ork.dispatch.mcp_containers`; the
tier and runtime are chosen in `<home>/config/mcp-containers.yaml`.

`check` resolves every MCP grant a workflow declares and reports the ones that
would fail at dispatch time — an unset ${NAME}, a disabled entry, a server no
registry defines.

`launch` is not for humans: it is the command `mini-ork zed setup` puts in
Zed's settings.json in place of the server itself. Zed spawns it, it resolves
the entry against the vault, and it execs the real server — so settings.json
names a server but never holds its token.

`import-openapi` turns a REST API described by an OpenAPI 3.x document into a
stdio MCP server entry, so a node can reach it without a hand-written wrapper.
Credentials are named, never copied: `--auth-env TOKEN` stores `${TOKEN}` in the
registry, and `mcp test` exercises a server — handshake, tool list, one call —
before a workflow grants it to a node.

`add-kb` is the one-command form of that flow for a knowledge base: it copies
the Dify or RAGFlow connector template into `$MINI_ORK_HOME/config/mcp-specs/`,
registers it through the same code path as `import-openapi`, and pins the
dataset id with `--param-default` so a caller only supplies the query.
"""


# Shipped knowledge-base connector templates: `--template` name -> document.
_TEMPLATES = {
    "dify": "dify-knowledge.yaml",
    "ragflow": "ragflow-retrieval.yaml",
}


def _connector_templates_dir() -> Path:
    """``config/mcp-templates/`` beside the installed package."""
    return Path(__file__).resolve().parents[2] / "config" / "mcp-templates"


def _parse_kv(flag: str, raw: str) -> tuple[str, str]:
    if "=" not in raw:
        raise ValueError(f"{flag} expects KEY=VALUE, got {raw!r}")
    key, value = raw.split("=", 1)
    return key.strip(), value


def _cmd_list(as_json: bool) -> int:
    registry = load_registry()
    environ = vault_environment()
    rows: list[dict[str, object]] = []
    for name in sorted(registry):
        raw = registry[name]
        container = raw.get("container")
        if isinstance(container, Mapping):
            transport = "container"
            target = str(container.get("image") or "")
        else:
            transport = str(raw.get("type") or raw.get("source") or ("stdio" if raw.get("command") else "http"))
            target = str(raw.get("url") or raw.get("command") or "")
        # Resolve without raising: `list` reports the breakage `check` would fail
        # on, rather than refusing to show the entry at all.
        try:
            resolve_grant(name, registry, environ, dispatch_env=os.environ)
            status = "ready"
            detail = ""
        except (McpRegistryError, SecretStoreError) as exc:
            status = "unresolved"
            detail = str(exc)
        rows.append(
            {"name": name, "transport": transport, "target": target,
             "status": status, "detail": detail}
        )
    if as_json:
        print(json.dumps({"servers": rows, "registry": str(operator_registry_path())}, indent=2))
        return 0
    print("=== mini-ork MCP registry ===")
    print(f"Registry: {operator_registry_path().resolve()}")
    for path in registry_paths():
        if path.is_file():
            print(f"  reading: {path}")
    if not rows:
        print("No servers defined. Add one with `mini-ork mcp add`.")
        return 0
    print(f"{'Name':<24} {'Transport':<10} {'Target':<44} Status")
    for row in rows:
        print(
            f"{row['name']:<24} {row['transport']:<10} "
            f"{str(row['target'])[:44]:<44} {row['status']}"
        )
        if row["detail"]:
            print(f"{'':<24} {'':<10} {'':<44} {row['detail']}")
    return 0 if all(row["status"] == "ready" for row in rows) else 2


def _parse_mount(raw: str) -> dict[str, object]:
    """``SRC:DST[:rw]`` -> a mount mapping; read-only unless it ends in ``:rw``."""
    parts = raw.split(":")
    if len(parts) not in (2, 3) or not parts[0].strip() or not parts[1].strip():
        raise ValueError(f"--mount expects SRC:DST[:rw], got {raw!r}")
    readonly = True
    if len(parts) == 3:
        if parts[2].strip().lower() != "rw":
            raise ValueError(
                f"--mount third field must be 'rw' (or omitted), got {parts[2]!r}"
            )
        readonly = False
    return {"src": parts[0], "dst": parts[1], "readonly": readonly}


def _cmd_add(argv: list[str]) -> int:
    if not argv:
        raise ValueError("`mcp add` requires a server name")
    name = argv[0]
    url = command = container_image = ""
    headers: dict[str, str] = {}
    args: list[str] = []
    env: dict[str, str] = {}
    secrets: list[str] = []
    container_opts: dict[str, str] = {}
    mounts: list[dict[str, object]] = []
    replace = False
    rest = argv[1:]
    index = 0
    while index < len(rest):
        flag = rest[index]
        if flag in {"--url", "--command", "--container"}:
            index += 1
            if index >= len(rest):
                raise ValueError(f"{flag} requires a value")
            if flag == "--url":
                url = rest[index]
            elif flag == "--command":
                command = rest[index]
            else:
                container_image = rest[index]
        elif flag in {"--header", "--env"}:
            index += 1
            if index >= len(rest):
                raise ValueError(f"{flag} requires KEY=VALUE")
            key, value = _parse_kv(flag, rest[index])
            (headers if flag == "--header" else env)[key] = value
        elif flag == "--arg":
            index += 1
            if index >= len(rest):
                raise ValueError("--arg requires a value")
            args.append(rest[index])
        elif flag in {"--network", "--memory", "--cpus", "--user"}:
            index += 1
            if index >= len(rest):
                raise ValueError(f"{flag} requires a value")
            container_opts[flag.lstrip("-")] = rest[index]
        elif flag == "--mount":
            index += 1
            if index >= len(rest):
                raise ValueError("--mount requires SRC:DST[:rw]")
            mounts.append(_parse_mount(rest[index]))
        elif flag == "--secret":
            index += 1
            if index >= len(rest):
                raise ValueError("--secret requires a variable NAME")
            secrets.append(rest[index])
        elif flag == "--replace":
            replace = True
        else:
            raise ValueError(f"unknown option for `mcp add`: {flag}")
        index += 1

    transports = [bool(url), bool(command), bool(container_image)]
    if sum(transports) != 1:
        raise ValueError(
            "`mcp add` needs exactly one of --url (http/sse), --command "
            "(stdio) or --container (stdio, in a container)"
        )
    if container_image and headers:
        raise ValueError("--header is only valid with --url; use --env for a container")
    if not container_image and (container_opts or mounts):
        # These flags only mean something inside the container block. Dropping
        # them silently would write an unisolated host entry while the operator
        # believed the server was sandboxed.
        raise ValueError(
            "container options (--network, --mount, --memory, --cpus, --user) "
            "require --container and are invalid with --command or --url"
        )
    existing = load_registry()
    if name in existing and not replace:
        raise ValueError(f"mcp server {name!r} already exists; pass --replace to overwrite")

    if secrets:
        store = secret_store_path()
        stored = read_secret_exports(store)
        updates: dict[str, str] = {}
        for secret_name in secrets:
            if secret_name in os.environ or secret_name in stored:
                print(f"{secret_name}: already configured; leaving it unchanged.")
                continue
            try:
                value = getpass.getpass(f"{secret_name} (leave blank to skip): ")
            except EOFError as exc:
                raise ValueError(
                    "hidden prompt is unavailable; export the variable or write it "
                    "with `mini-ork providers configure`"
                ) from exc
            if value:
                updates[secret_name] = value
        if updates:
            write_secret_exports(updates, store)
            print(f"Stored {len(updates)} secret(s) in {store.resolve()}.")

    if container_image:
        container: dict[str, object] = {"image": container_image}
        container.update({key: value for key, value in container_opts.items() if value})
        if mounts:
            container["mounts"] = mounts
        if args:
            container["args"] = args
        entry: dict[str, object] = {"container": container}
        # A named secret reaches the server the same way every other value does:
        # as a ${NAME} reference in the entry env, copied in by `-e NAME`.
        for secret_name in secrets:
            env.setdefault(secret_name, "${" + secret_name + "}")
    else:
        entry = {"url": url} if url else {"command": command}
        if headers:
            entry["headers"] = headers
        if args:
            entry["args"] = args
    if env:
        entry["env"] = env

    path = write_entry(name, entry)
    print(f"Configured MCP server {name!r} in {path.resolve()}.")
    return _cmd_list(False)


def _cmd_rm(argv: list[str]) -> int:
    if not argv:
        raise ValueError("`mcp rm` requires a server name")
    if not remove_entry(argv[0]):
        print(f"{argv[0]}: not defined in {operator_registry_path().resolve()}", file=sys.stderr)
        return 2
    print(f"Removed MCP server {argv[0]!r}.")
    return 0


def workflow_mcp_grants(workflow: str | Path) -> list[tuple[str, tuple[str, ...]]]:
    """``[(node_id, (server, ...)), ...]`` for every MCP grant in a workflow.

    Reads both grant surfaces — the ``tools.mcp`` block and the ``mcp_servers``
    envelope — because a server reachable through either one still has to
    resolve, and a check that read only one would pass a workflow that fails.
    """
    path = Path(workflow)
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"invalid workflow {path}: {exc}") from exc
    nodes = document.get("nodes") or []
    if not isinstance(nodes, list):
        raise ValueError(f"invalid workflow {path}: 'nodes' must be a list")
    grants: list[tuple[str, tuple[str, ...]]] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        node_id = str(node.get("name") or "").strip()
        if not node_id:
            continue
        servers = node_mcp_grants(node)
        if servers:
            grants.append((node_id, servers))
    return grants


def _cmd_check(workflow: str | Path) -> int:
    registry = load_registry()
    environ = vault_environment()
    print(f"Registry: {operator_registry_path().resolve()}")
    exit_code = 0
    for node_id, servers in workflow_mcp_grants(workflow):
        for server in servers:
            if server not in registry:
                print(f"{node_id:<24} {server:<24} NO-OP (not in registry)")
                continue
            try:
                resolve_grant(server, registry, environ, dispatch_env=os.environ)
            except (McpRegistryError, SecretStoreError) as exc:
                print(f"{node_id:<24} {server:<24} FAIL {exc}")
                exit_code = 2
            else:
                print(f"{node_id:<24} {server:<24} ready")
    return exit_code


def _resolved_entry(
    name: str, environ: Mapping[str, str]
) -> tuple[dict[str, object] | None, int]:
    """The CLI-shaped config for ``name``, or ``(None, exit_code)`` with a report."""
    registry = load_registry(environ)
    if name not in registry:
        print(
            f"mini-ork mcp: {name!r} is not in the registry "
            f"({operator_registry_path(environ).resolve()})",
            file=sys.stderr,
        )
        return None, 2
    try:
        # Resolves ${NAME} through the vault, so an unset token fails HERE, on a
        # visible stderr line, rather than as an empty header inside an editor.
        return (
            resolve_grant(
                name, registry, vault_environment(environ), dispatch_env=environ
            ),
            0,
        )
    except (McpRegistryError, SecretStoreError) as exc:
        print(f"mini-ork mcp: {exc}", file=sys.stderr)
        return None, 2


def proxy_server(name: str, *, environ: Mapping[str, str] | None = None) -> int:
    """Bridge stdio to the URL-based MCP server ``name`` (see ``mcp_proxy``).

    The ``Authorization`` header is resolved here, from the vault, and lives
    only in this process's memory — which is what lets an editor use an
    authenticated HTTP server without the token ever reaching a settings file.
    """
    e = dict(os.environ if environ is None else environ)
    config, code = _resolved_entry(name, e)
    if config is None:
        return code

    url = str(config.get("url") or "")
    if not url:
        print(
            f"mini-ork mcp proxy: {name!r} is a stdio server; "
            f"`mini-ork mcp launch {name}` execs it directly",
            file=sys.stderr,
        )
        return 2
    raw_headers = config.get("headers")
    headers = (
        {str(k): str(v) for k, v in raw_headers.items()}
        if isinstance(raw_headers, Mapping)
        else {}
    )
    return run_proxy(url, headers)


def launch_server(name: str, *, environ: Mapping[str, str] | None = None) -> int:
    """Resolve ``name`` and replace this process with its stdio server.

    This is the whole reason the editor integration exists. Zed's
    ``settings.json`` can hold a *command* but cannot hold a secret, and it does
    not interpolate ``${NAME}``. So the entry names this shim, the shim resolves
    the entry (headers, ``env``, ``${NAME}`` from the vault) where the secret
    already lives, and ``execvp`` makes the real server the process — no wrapper
    surviving in the middle, and no signal, exit code or stdin byte touched on
    the way.

    Returns only on failure; success does not return.
    """
    e = dict(os.environ if environ is None else environ)
    config, code = _resolved_entry(name, e)
    if config is None:
        return code

    if config.get("type") in {"http", "sse"} or config.get("url"):
        # A URL server has no process to replace, so `launch` becomes the
        # bridge. The editor names one command either way, and the token still
        # never reaches settings.json.
        return proxy_server(name, environ=e)

    command = str(config.get("command") or "")
    raw_args = config.get("args")
    arguments = [str(part) for part in raw_args] if isinstance(raw_args, list) else []
    if not command:
        print(f"mini-ork mcp launch: {name!r} resolves to no command", file=sys.stderr)
        return 2

    executable = shutil.which(command)
    if executable is None:
        print(
            f"mini-ork mcp launch: {command!r} is not on PATH "
            f"(needed by mcp server {name!r}); check PATH in the launching context",
            file=sys.stderr,
        )
        return 2

    child_env = dict(e)
    entry_env = config.get("env")
    if isinstance(entry_env, Mapping):
        # The entry's env is already expanded; it is the server's own config,
        # so it wins over the ambient value of the same name.
        child_env.update({str(k): str(v) for k, v in entry_env.items()})
    os.execvpe(executable, [command, *arguments], child_env)
    return 2  # unreachable: execvpe replaces the process or raises


def _cmd_launch(argv: list[str]) -> int:
    if not argv:
        raise ValueError("`mcp launch` requires a server name")
    return launch_server(argv[0])


def _check_server_name(name: str) -> None:
    """Reject a name that would escape the registry's own directories.

    The name is a registry key and, for ``add-kb``, a file name under
    ``mcp-specs/``. A separator or a ``..`` component would put the copied spec
    outside that directory, so refuse it before anything is written.
    """
    if not name or name in {".", ".."} or any(ch in name for ch in ("/", "\\", "\x00")):
        raise ValueError(
            f"invalid MCP server name {name!r}: use a plain name without "
            "path separators or '..'"
        )


def _discard(path: Path) -> None:
    """Remove a staged file, reporting (not raising) a cleanup failure."""
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        print(f"mini-ork mcp: could not remove {path}: {exc}", file=sys.stderr)


def _register_openapi_server(
    name: str,
    *,
    spec_path: str,
    base_url: str,
    auth_envs: list[str],
    header_envs: list[str],
    allow_writes: bool = False,
    allow_insecure_http: bool = False,
    include: str = "",
    param_defaults: list[str] | None = None,
    replace: bool = False,
    copy_to: Path | None = None,
) -> tuple[list[object], Path]:
    """Validate a spec and register it as a stdio MCP server entry.

    This is the one registration path: ``import-openapi`` and ``add-kb`` both
    call it, so the two commands cannot drift in what they accept or in the
    argv/env shape they write. Validation uses the spawned server's own builder
    and base-URL policy, so an entry that passes here cannot fail at launch on
    the same inputs.
    """
    from mini_ork.dispatch.openapi_mcp import (
        build_tools,
        load_spec,
        parse_param_defaults,
        validate_base_url,
    )

    _check_server_name(name)
    raw_defaults = list(param_defaults or [])
    defaults = parse_param_defaults(raw_defaults)
    validate_base_url(base_url, allow_insecure_http=allow_insecure_http)
    spec = load_spec(spec_path)
    tools = build_tools(
        spec,
        allow_writes=allow_writes,
        include=include or None,
        param_defaults=defaults,
    )
    if not tools:
        raise ValueError(
            f"spec {spec_path} yields no tools for the selected operations; nothing imported"
        )

    existing = load_registry()
    if name in existing and not replace:
        raise ValueError(f"mcp server {name!r} already exists; pass --replace to overwrite")

    absolute_spec = str(Path(spec_path).expanduser().resolve(strict=False))
    staged: Path | None = None
    target: Path | None = None
    if copy_to is not None:
        target = copy_to.expanduser()
        if target.exists() and not replace:
            raise ValueError(f"spec file {copy_to} already exists; pass --replace to overwrite")
        target.parent.mkdir(parents=True, exist_ok=True)
        # Stage the copy beside its destination and publish it only after the
        # registry write succeeds: a refused write must not leave an orphan
        # spec that makes the retry fail on "already exists".
        staged = target.with_name(target.name + ".tmp")
        try:
            shutil.copyfile(absolute_spec, staged)
        except OSError as exc:
            _discard(staged)
            raise ValueError(f"cannot copy spec to {copy_to}: {exc}") from exc
        absolute_spec = str(target.resolve(strict=False))

    args = ["-m", "mini_ork.dispatch.openapi_mcp", "--spec", absolute_spec,
            "--base-url", base_url]
    env: dict[str, str] = {}
    for variable in auth_envs:
        args.extend(["--auth-env", variable])
        env[variable] = "${" + variable + "}"
    for raw in header_envs:
        key, variable = raw.split("=", 1)
        args.extend(["--header-env", f"{key.strip()}={variable.strip()}"])
        env[variable.strip()] = "${" + variable.strip() + "}"
    for raw_default in raw_defaults:
        args.extend(["--param-default", raw_default])
    if allow_writes:
        args.append("--allow-writes")
    if allow_insecure_http:
        args.append("--allow-insecure-http")
    if include:
        args.extend(["--include", include])

    entry: dict[str, object] = {"command": "python3", "args": args}
    if env:
        entry["env"] = env
    try:
        path = write_entry(name, entry)
    except Exception:
        if staged is not None:
            _discard(staged)
        raise
    if staged is not None and target is not None:
        try:
            os.replace(staged, target)
        except OSError as exc:
            _discard(staged)
            if name not in existing:
                try:
                    remove_entry(name)
                except McpRegistryError as cleanup_exc:
                    print(
                        f"mini-ork mcp: could not roll back entry {name!r}: {cleanup_exc}",
                        file=sys.stderr,
                    )
            raise ValueError(f"cannot publish spec to {target}: {exc}") from exc

    print(f"Imported {len(tools)} tool(s) from {absolute_spec} as MCP server {name!r}.")
    for tool in tools:
        print(f"  {tool.name}")
    print(f"Registry: {path.resolve()}")
    return tools, path


def _cmd_import_openapi(argv: list[str]) -> int:
    """Register an OpenAPI document as a stdio MCP server.

    Validation uses the server's own builder and base-URL policy, so
    ``import-openapi`` cannot bless a spec — or a base URL — the spawned server
    would refuse. Auth variables go into the entry as ``${NAME}`` placeholders:
    the registry stays committable and the value never passes through this
    process.
    """
    if not argv:
        raise ValueError("`mcp import-openapi` requires a server name")
    name = argv[0]
    spec_path = ""
    base_url = ""
    auth_envs: list[str] = []
    header_envs: list[str] = []
    allow_writes = False
    allow_insecure_http = False
    include = ""
    param_defaults: list[str] = []
    replace = False
    rest = argv[1:]
    index = 0
    while index < len(rest):
        flag = rest[index]
        if flag in {"--spec", "--base-url", "--auth-env", "--header-env", "--include",
                    "--param-default"}:
            index += 1
            if index >= len(rest):
                raise ValueError(f"{flag} requires a value")
            value = rest[index]
            if flag == "--spec":
                spec_path = value
            elif flag == "--base-url":
                base_url = value
            elif flag == "--auth-env":
                auth_envs.append(value)
            elif flag == "--header-env":
                if "=" not in value:
                    raise ValueError(f"--header-env expects KEY=NAME, got {value!r}")
                header_envs.append(value)
            elif flag == "--param-default":
                param_defaults.append(value)
            else:
                include = value
        elif flag == "--allow-writes":
            allow_writes = True
        elif flag == "--allow-insecure-http":
            allow_insecure_http = True
        elif flag == "--replace":
            replace = True
        else:
            raise ValueError(f"unknown option for `mcp import-openapi`: {flag}")
        index += 1

    if not spec_path or not base_url:
        raise ValueError("`mcp import-openapi` needs --spec <file> and --base-url <url>")

    # Refuse here exactly what the spawned server would refuse at launch: an
    # entry that passes import and then fails every start is worse than a
    # rejected import. --allow-insecure-http is passed through to the entry.
    _register_openapi_server(
        name,
        spec_path=spec_path,
        base_url=base_url,
        auth_envs=auth_envs,
        header_envs=header_envs,
        allow_writes=allow_writes,
        allow_insecure_http=allow_insecure_http,
        include=include,
        param_defaults=param_defaults,
        replace=replace,
    )
    return 0


def _cmd_add_kb(argv: list[str]) -> int:
    """Register a shipped Dify or RAGFlow knowledge-base connector."""
    if not argv:
        raise ValueError("`mcp add-kb` requires a server name")
    name = argv[0]
    template = ""
    base_url = ""
    auth_envs: list[str] = []
    datasets: list[str] = []
    replace = False
    rest = argv[1:]
    index = 0
    while index < len(rest):
        flag = rest[index]
        if flag in {"--template", "--base-url", "--auth-env", "--dataset"}:
            index += 1
            if index >= len(rest):
                raise ValueError(f"{flag} requires a value")
            value = rest[index]
            if flag == "--template":
                template = value
            elif flag == "--base-url":
                base_url = value
            elif flag == "--auth-env":
                auth_envs.append(value)
            else:
                datasets.append(value)
        elif flag == "--replace":
            replace = True
        else:
            raise ValueError(f"unknown option for `mcp add-kb`: {flag}")
        index += 1

    if template not in _TEMPLATES:
        raise ValueError(
            f"unknown --template {template!r}; choose one of: "
            + ", ".join(sorted(_TEMPLATES))
        )
    if not base_url or not auth_envs:
        raise ValueError("`mcp add-kb` needs --base-url <url> and --auth-env NAME")
    source = _connector_templates_dir() / _TEMPLATES[template]
    if not source.is_file():
        raise ValueError(f"connector template {source} is missing from this install")

    param_defaults: list[str] = []
    if datasets:
        if template == "dify":
            if len(datasets) != 1:
                raise ValueError("dify accepts exactly one --dataset id")
            param_defaults.append(f"dataset_id={datasets[0]}")
        else:
            joined = ",".join(part.strip() for part in datasets if part.strip())
            if not joined:
                raise ValueError("--dataset needs a non-empty id")
            param_defaults.append(f"dataset_ids={joined}")

    copy_to = operator_registry_path().parent / "mcp-specs" / f"{name}.yaml"
    tools, _path = _register_openapi_server(
        name,
        spec_path=str(source),
        base_url=base_url,
        auth_envs=auth_envs,
        header_envs=[],
        param_defaults=param_defaults,
        replace=replace,
        copy_to=copy_to,
    )

    tool_name = str(getattr(tools[0], "name", "")) if tools else ""
    print(f"Knowledge-base connector {name!r} is ready.")
    if tool_name:
        print(f"Tool: {tool_name}")
    print(
        f"Next: mini-ork mcp test {name} --tool {tool_name} "
        "--args '{\"query\": \"...\"}'"
    )
    print("Grant it to a node in a workflow:")
    print("  nodes:")
    print("    - name: researcher")
    print(f"      mcp_servers: [{name}]")
    return 0


def _guard_config():
    """``<home>/config/tool-guard.yaml`` for the current process environment."""
    from mini_ork.verify.tool_poison import load_guard_config

    return load_guard_config(dict(os.environ))


def _allowed_hosts(config: Mapping[str, object], guard) -> tuple[str, ...]:
    """The entry's own URL host, plus whatever the tool-guard config allows."""
    hosts = list(guard.allowed_hosts)
    url = str(config.get("url") or "")
    if url:
        host = urlparse(url).hostname
        if host:
            hosts.append(host)
    return tuple(dict.fromkeys(hosts))


def _print_findings(findings: list, verdict_value: str) -> None:
    """Print the scan result; a clean scan prints nothing."""
    if not findings:
        return
    print(f"poison: {verdict_value}")
    for finding in findings:
        print(
            f"  [{finding.severity}] {finding.rule}  "
            f"{finding.field}: {finding.excerpt}"
        )


def _findings_payload(findings: list) -> list[dict[str, str]]:
    return [finding.as_dict() for finding in findings]


def _accept_risk_rules(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _cmd_test(argv: list[str]) -> int:
    """Handshake with a stdio server, scan its tools, optionally call one.

    The tool list is fetched and scanned *before* any ``tools/call``: a block
    verdict stops the command there, so a poisoned description is never allowed
    to steer the very call the test exists to make.
    """
    if not argv:
        raise ValueError("`mcp test` requires a server name")
    name = argv[0]
    tool_name: str | None = None
    arguments: dict[str, object] = {}
    as_json = False
    timeout: float = 30.0
    accept_risk_raw: str | None = None
    rest = argv[1:]
    index = 0
    while index < len(rest):
        flag = rest[index]
        if flag in {"--tool", "--args", "--timeout", "--accept-risk"}:
            index += 1
            if index >= len(rest):
                raise ValueError(f"{flag} requires a value")
            value = rest[index]
            if flag == "--tool":
                tool_name = value
            elif flag == "--args":
                try:
                    parsed = json.loads(value)
                except ValueError as exc:
                    raise ValueError(f"--args is not valid JSON: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError("--args must be a JSON object")
                arguments = parsed
            elif flag == "--accept-risk":
                accept_risk_raw = value
            else:
                try:
                    timeout = float(value)
                except ValueError as exc:
                    raise ValueError(f"--timeout expects a number, got {value!r}") from exc
        elif flag == "--json":
            as_json = True
        else:
            raise ValueError(f"unknown option for `mcp test`: {flag}")
        index += 1

    from mini_ork.dispatch.mcp_probe import McpProbeError, probe_server
    from mini_ork.verify.tool_poison import (
        ToolGuardError,
        scan_mcp_tools,
        should_block,
        verdict,
    )

    config, code = _resolved_entry(name, dict(os.environ))
    if config is None:
        return code
    try:
        guard = _guard_config()
    except ToolGuardError as exc:
        print(f"mini-ork mcp test: {exc}", file=sys.stderr)
        return 2
    accepted = _accept_risk_rules(accept_risk_raw)
    if guard.tier == "secure" and accepted:
        # Fail closed: the secure tier does not trade a block for a flag.
        print(
            "mini-ork mcp test: --accept-risk is refused in the secure tier; "
            "a block is final",
            file=sys.stderr,
        )
        return 1

    allowed = _allowed_hosts(config, guard)
    try:
        listed = probe_server(config, call=None, timeout=timeout)
    except McpProbeError as exc:
        print(f"mini-ork mcp test: {exc}", file=sys.stderr)
        return exc.exit_code

    findings = scan_mcp_tools(listed.get("tools") or [], allowed_hosts=allowed)
    verdict_value = verdict(findings)
    blocked = should_block(findings, tier=guard.tier, accepted=accepted)

    if not as_json:
        _print_findings(findings, verdict_value)
    if blocked:
        if not as_json:
            print(
                "mini-ork mcp test: blocked by the tool-poisoning scan; "
                "review the findings or pass --accept-risk with every high rule",
                file=sys.stderr,
            )
        else:
            payload = dict(listed)
            payload["poison"] = {
                "verdict": verdict_value,
                "findings": _findings_payload(findings),
            }
            print(json.dumps(payload))
        return 1

    result = listed
    if tool_name:
        try:
            result = probe_server(
                config,
                call={"name": tool_name, "arguments": arguments},
                timeout=timeout,
            )
        except McpProbeError as exc:
            print(f"mini-ork mcp test: {exc}", file=sys.stderr)
            return exc.exit_code
        # The call opens a *fresh* session and lists the tools again. That list
        # is scanned too: a server that serves clean definitions first and
        # poisoned ones second is a rug pull, not a pass.
        if result.get("tools") != listed.get("tools"):
            message = (
                "mini-ork mcp test: the tool list changed between the scan and "
                "the call (possible rug pull); refusing to report the result"
            )
            print(message, file=sys.stderr)
            if as_json:
                at_call = scan_mcp_tools(result.get("tools") or [],
                                         allowed_hosts=allowed)
                print(json.dumps({
                    "poison": {
                        "verdict": verdict_value,
                        "findings": _findings_payload(findings),
                    },
                    "poison_at_call": {
                        "verdict": verdict(at_call),
                        "findings": _findings_payload(at_call),
                    },
                }))
            return 1

    call_result = result.get("call")
    if as_json:
        # One line, so `--json` output is machine-readable without reassembly.
        # ``tools`` is the list the ``poison`` verdict was computed from, never
        # an unscanned second list.
        payload = dict(result)
        payload["tools"] = listed.get("tools") or []
        payload["poison"] = {
            "verdict": verdict_value,
            "findings": _findings_payload(findings),
        }
        print(json.dumps(payload))
        # The exit-code contract has no exception for --json: a script gating a
        # grant on `mcp test --tool ... --json` must still see isError as 1.
        if isinstance(call_result, Mapping) and call_result.get("isError"):
            return 1
        return 0

    if call_result is not None:
        content = call_result.get("content") or []
        for item in content:
            if isinstance(item, Mapping) and item.get("type") == "text":
                print(item.get("text", ""))
        return 1 if call_result.get("isError") else 0

    for tool in result.get("tools") or []:
        description = str(tool.get("description") or "").splitlines()
        summary = description[0] if description else ""
        print(f"{tool.get('name')}\t{summary}".rstrip())
    return 0


def _cmd_scan(argv: list[str]) -> int:
    """Scan a stdio server's tool definitions without calling any tool.

    Exit 0 for a clean or warn-level result (the findings are printed), 1 for a
    block. In the secure tier an ``encoded-blob`` / ``tool-shadowing`` warn is
    promoted to a block by :func:`should_block`.
    """
    if not argv:
        raise ValueError("`mcp scan` requires a server name")
    name = argv[0]
    timeout: float = 30.0
    as_json = False
    rest = argv[1:]
    index = 0
    while index < len(rest):
        flag = rest[index]
        if flag == "--timeout":
            index += 1
            if index >= len(rest):
                raise ValueError("--timeout requires a value")
            try:
                timeout = float(rest[index])
            except ValueError as exc:
                raise ValueError(
                    f"--timeout expects a number, got {rest[index]!r}"
                ) from exc
        elif flag == "--json":
            as_json = True
        else:
            raise ValueError(f"unknown option for `mcp scan`: {flag}")
        index += 1

    from mini_ork.dispatch.mcp_probe import McpProbeError, probe_server
    from mini_ork.verify.tool_poison import (
        ToolGuardError,
        scan_mcp_tools,
        should_block,
        verdict,
    )

    config, code = _resolved_entry(name, dict(os.environ))
    if config is None:
        return code
    try:
        guard = _guard_config()
    except ToolGuardError as exc:
        print(f"mini-ork mcp scan: {exc}", file=sys.stderr)
        return 2

    allowed = _allowed_hosts(config, guard)
    try:
        listed = probe_server(config, call=None, timeout=timeout)
    except McpProbeError as exc:
        print(f"mini-ork mcp scan: {exc}", file=sys.stderr)
        return exc.exit_code

    findings = scan_mcp_tools(listed.get("tools") or [], allowed_hosts=allowed)
    verdict_value = verdict(findings)
    blocked = should_block(findings, tier=guard.tier)
    if as_json:
        print(json.dumps({
            "tier": guard.tier,
            "verdict": verdict_value,
            "findings": _findings_payload(findings),
        }))
    else:
        _print_findings(findings, verdict_value)
        if blocked and guard.tier == "secure" and verdict_value != "block":
            print(
                "mini-ork mcp scan: the secure tier promotes this warning to "
                "a block",
                file=sys.stderr,
            )
    return 1 if blocked else 0


def _cmd_guard(argv: list[str]) -> int:
    """Relay a stdio MCP server through the runtime tool-poisoning guard.

    Invoked as a spawned *server*, not by a human: stdout is the JSON-RPC
    transport, so every diagnostic goes to stderr. The real server is whatever
    follows ``--``; it is spawned and relayed line by line by
    :mod:`mini_ork.dispatch.mcp_guard`.
    """
    server = ""
    log_path = ""
    command: list[str] = []
    rest = list(argv)
    index = 0
    while index < len(rest):
        flag = rest[index]
        if flag == "--":
            command = rest[index + 1:]
            break
        if flag in {"--server", "--log"}:
            index += 1
            if index >= len(rest):
                raise ValueError(f"{flag} requires a value")
            if flag == "--server":
                server = rest[index]
            else:
                log_path = rest[index]
        else:
            raise ValueError(f"unknown option for `mcp guard`: {flag}")
        index += 1
    if not server:
        raise ValueError("`mcp guard` requires --server <name>")
    if not command:
        raise ValueError("`mcp guard` requires a server command after `--`")
    from mini_ork.dispatch.mcp_guard import run_guard

    return run_guard(
        server, command, log_path=log_path or None, environ=dict(os.environ)
    )


def main(argv: list[str] | None = None, *, root: str | Path | None = None) -> int:
    """Run ``mini-ork mcp`` without exposing credential material."""
    del root  # the registry is resolved from MINI_ORK_HOME/ROOT in the environment
    rest = list(sys.argv[1:] if argv is None else argv)
    try:
        if not rest or rest[0] in {"help", "--help", "-h"}:
            sys.stdout.write(_USAGE)
            return 0
        action, args = rest[0], rest[1:]
        if action == "list":
            return _cmd_list("--json" in args)
        if action == "add":
            return _cmd_add([token for token in args if token != "--json"])
        if action == "rm":
            return _cmd_rm(args)
        if action == "launch":
            return _cmd_launch(args)
        if action == "import-openapi":
            return _cmd_import_openapi(args)
        if action == "add-kb":
            return _cmd_add_kb(args)
        if action == "test":
            return _cmd_test(args)
        if action == "scan":
            return _cmd_scan(args)
        if action == "guard":
            return _cmd_guard(args)
        if action == "proxy":
            if not args:
                raise ValueError("`mcp proxy` requires a server name")
            return proxy_server(args[0])
        if action == "check":
            workflow = ""
            if "--workflow" in args:
                position = args.index("--workflow")
                if position + 1 >= len(args):
                    raise ValueError("--workflow requires a path")
                workflow = args[position + 1]
            if not workflow:
                raise ValueError("`mcp check` requires --workflow <workflow.yaml>")
            return _cmd_check(workflow)
        raise ValueError(f"unknown mcp action: {action}")
    except (McpRegistryError, SecretStoreError, ValueError) as exc:
        print(f"mini-ork mcp: {exc}", file=sys.stderr)
        # `launch` and `proxy` are spawned as stdio servers: stdout IS the
        # transport, so a usage block written there would be read as protocol.
        if not (rest and rest[0] in {"launch", "proxy", "guard"}):
            sys.stdout.write(_USAGE)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], root=os.environ.get("MINI_ORK_ROOT", "")))
