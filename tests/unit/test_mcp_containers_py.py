"""Containerized stdio MCP servers: the ``container`` registry block.

Covers the four pieces the kickoff pins: the exact translated argv, the rule
that an env value never reaches the argv, the two tiers' refusals, and runtime
selection. Everything is hermetic — the runtime is a fake executable on a
``tmp_path`` PATH, the config lives under a ``tmp_path`` ``MINI_ORK_HOME``, and
no probe touches a real docker/podman or the network.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mini_ork.dispatch.mcp_registry import (
    McpRegistryError,
    normalize_entry,
    resolve_grant,
    write_entry,
)

# Contract 2 argv for image mcp/fetch:1.0, container args ["--x"], env {TOKEN}
# and every default in place.
CONTRACT2_ARGV = [
    "run", "--rm", "-i", "--init",
    "--network", "none",
    "--read-only",
    "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
    "--cap-drop", "ALL",
    "--security-opt", "no-new-privileges",
    "--pids-limit", "256",
    "--memory", "512m",
    "--cpus", "1",
    "-e", "TOKEN",
    "mcp/fetch:1.0",
    "--x",
]

PINNED_IMAGE = "mcp/fetch@sha256:" + "a" * 64


def _isolate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tag: str,
    *,
    shims: tuple[str, ...] = ("docker",),
    config: str | None = None,
) -> tuple[Path, Path, Path]:
    """Tmp mini-ork home, tmp user home, and a PATH holding only fake runtimes."""
    home = tmp_path / f"orkhome-{tag}"
    home.mkdir(parents=True, exist_ok=True)
    userhome = tmp_path / f"userhome-{tag}"
    userhome.mkdir(parents=True, exist_ok=True)
    bindir = tmp_path / f"bin-{tag}"
    bindir.mkdir(parents=True, exist_ok=True)
    for name in shims:
        shim = bindir / name
        shim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        shim.chmod(0o755)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_ROOT", str(home))
    monkeypatch.delenv("MINI_ORK_RUN_DIR", raising=False)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setenv("HOME", str(userhome))
    if config is not None:
        cfgdir = home / "config"
        cfgdir.mkdir(parents=True, exist_ok=True)
        (cfgdir / "mcp-containers.yaml").write_text(config, encoding="utf-8")
    return home, bindir, userhome


def _argv_of(normalized: dict) -> list[str]:
    return [str(part) for part in normalized.get("args") or []]


def _is_runtime(normalized: dict, binary: Path) -> None:
    assert os.path.realpath(str(normalized.get("command"))) == os.path.realpath(str(binary))


# ── translation and secrets ─────────────────────────────────────────────────


def test_container_argv_is_exact_and_env_value_absent(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path, "a")
    normalized = normalize_entry(
        "fx",
        {"container": {"image": "mcp/fetch:1.0", "args": ["--x"]},
         "env": {"TOKEN": "s3cret"}},
    )
    _is_runtime(normalized, tmp_path / "bin-a" / "docker")
    assert _argv_of(normalized) == CONTRACT2_ARGV
    leaked = json.dumps([normalized["command"], _argv_of(normalized)])
    assert "s3cret" not in leaked


def test_env_values_never_reach_argv_even_after_expansion(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path, "a")
    entry = {
        "container": {"image": "mcp/fetch:1.0"},
        "env": {"TOKEN": "s3cret", "OTHER": "${HUSHED}"},
    }
    normalized = resolve_grant("fx", {"fx": entry}, {"HUSHED": "hushh-value"})
    leaked = json.dumps([normalized["command"], _argv_of(normalized)])
    assert "s3cret" not in leaked
    assert "hushh-value" not in leaked
    argv = _argv_of(normalized)
    emitted = [argv[index + 1] for index, token in enumerate(argv) if token == "-e"]
    assert emitted == ["TOKEN", "OTHER"]
    assert "s3cret" not in argv and "hushh-value" not in argv


# ── mounts ──────────────────────────────────────────────────────────────────


def test_mount_expands_tilde_and_is_readonly_by_default(tmp_path, monkeypatch):
    _home, _bindir, userhome = _isolate(monkeypatch, tmp_path, "a")
    data = userhome / "data"
    data.mkdir()
    argv = _argv_of(normalize_entry(
        "fx",
        {"container": {"image": "mcp/fetch:1.0",
                       "mounts": [{"src": "~/data", "dst": "/data"}]}},
    ))
    assert argv[argv.index("--mount") + 1] == f"type=bind,src={data},dst=/data,readonly"


def test_mount_missing_source_raises_and_writable_drops_suffix(tmp_path, monkeypatch):
    _home, _bindir, userhome = _isolate(monkeypatch, tmp_path, "a")
    data = userhome / "data"
    data.mkdir()

    writable = normalize_entry(
        "fx",
        {"container": {"image": "mcp/fetch:1.0",
                       "mounts": [{"src": str(data), "dst": "/data", "readonly": False}]}},
    )
    argv = _argv_of(writable)
    assert argv[argv.index("--mount") + 1] == f"type=bind,src={data},dst=/data"

    with pytest.raises(McpRegistryError):
        normalize_entry(
            "fx",
            {"container": {"image": "mcp/fetch:1.0",
                           "mounts": [{"src": str(tmp_path / "nope"), "dst": "/data"}]}},
        )


# ── secure tier ─────────────────────────────────────────────────────────────


def _secure(monkeypatch, tmp_path, tag, **extra):
    return _isolate(
        monkeypatch, tmp_path, tag,
        config="runtime: docker\ntier: secure\n", **extra,
    )


def test_secure_tier_requires_a_pinned_image_and_defaults_user(tmp_path, monkeypatch):
    _secure(monkeypatch, tmp_path, "a")
    for image in ("mcp/fetch:1.0", "mcp/fetch"):
        with pytest.raises(McpRegistryError):
            normalize_entry("fx", {"container": {"image": image}})
    argv = _argv_of(normalize_entry("fx", {"container": {"image": PINNED_IMAGE}}))
    assert PINNED_IMAGE in argv
    assert argv[argv.index("--user") + 1] == "65534:65534"
    assert argv.index("--cpus") < argv.index("--user") < argv.index(PINNED_IMAGE)


def test_secure_tier_refuses_writable_and_dangerous_mounts(tmp_path, monkeypatch):
    home, _bindir, userhome = _secure(monkeypatch, tmp_path, "a")
    share = tmp_path / "share"
    share.mkdir()
    with pytest.raises(McpRegistryError):
        normalize_entry("fx", {"container": {
            "image": PINNED_IMAGE,
            "mounts": [{"src": str(share), "dst": "/data", "readonly": False}],
        }})

    for relative in (".ssh", ".aws", ".config/gcloud"):
        (userhome / relative).mkdir(parents=True, exist_ok=True)
    for source in (
        "/",
        str(userhome),
        str(userhome / ".ssh"),
        str(userhome / ".aws"),
        str(userhome / ".config" / "gcloud"),
        str(home),
    ):
        with pytest.raises(McpRegistryError):
            normalize_entry("fx", {"container": {
                "image": PINNED_IMAGE,
                "mounts": [{"src": source, "dst": "/x"}],
            }})


def test_secure_tier_refuses_root_user(tmp_path, monkeypatch):
    _secure(monkeypatch, tmp_path, "a")
    for user in (0, "0", "root", "0:0", "root:root", "0:1000", "00"):
        with pytest.raises(McpRegistryError):
            normalize_entry(
                "fx", {"container": {"image": PINNED_IMAGE, "user": user}}
            )
    argv = _argv_of(normalize_entry(
        "fx", {"container": {"image": PINNED_IMAGE, "user": "1000:1000"}}
    ))
    assert argv[argv.index("--user") + 1] == "1000:1000"


def test_secure_tier_resolves_symlinks_and_ancestors_before_deciding(tmp_path, monkeypatch):
    _home, _bindir, userhome = _secure(monkeypatch, tmp_path, "a")
    (userhome / ".ssh").mkdir()
    (userhome / "innocent").symlink_to(userhome / ".ssh", target_is_directory=True)
    (userhome / "proj").mkdir()
    for source in (
        str(userhome / "innocent"),       # a symlink whose target is ~/.ssh
        "~/proj/..",                      # resolves to the home directory itself
        str(userhome.parent),             # an ancestor of the home / mini-ork home
        str(userhome / "proj" / ".." / ".."),  # same, spelled differently
    ):
        with pytest.raises(McpRegistryError):
            normalize_entry("fx", {"container": {
                "image": PINNED_IMAGE,
                "mounts": [{"src": source, "dst": "/x"}],
            }})

    safe = userhome / "data"
    safe.mkdir()
    argv = _argv_of(normalize_entry("fx", {"container": {
        "image": PINNED_IMAGE,
        "mounts": [{"src": str(safe), "dst": "/data"}],
    }}))
    assert argv[argv.index("--mount") + 1].startswith("type=bind,src=")


def test_mount_fields_cannot_inject_another_docker_field(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path, "a")  # simple tier: still refuses the syntax
    share = tmp_path / "share"
    share.mkdir()
    comma_dir = tmp_path / "a,b"
    comma_dir.mkdir()
    for mount in (
        {"src": str(share), "dst": "/x,src=" + str(tmp_path)},
        {"src": str(share), "dst": '/x,"src=/etc'},
        {"src": str(comma_dir), "dst": "/x"},
        {"src": str(share), "dst": "relative/path"},
    ):
        with pytest.raises(McpRegistryError):
            normalize_entry("fx", {"container": {"image": "mcp/fetch:1.0",
                                                 "mounts": [mount]}})


def test_image_cannot_inject_docker_flags(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path, "a")
    for image, args in (("-v", ["/:/host", "alpine"]), ("--privileged", [])):
        with pytest.raises(McpRegistryError):
            normalize_entry("fx", {"container": {"image": image, "args": args}})


def _secure_home(
    tmp_path: Path,
    tag: str,
    *,
    image: str = "mcp/fetch:1.0",
    vault: str | None = "backends:\n  - type: file\n",
) -> Path:
    """A home configured ``tier: secure`` with a container registry entry."""
    home = tmp_path / f"orkhome-{tag}"
    (home / "config").mkdir(parents=True)
    (home / "config" / "mcp-containers.yaml").write_text(
        "runtime: docker\ntier: secure\n", encoding="utf-8"
    )
    if vault is not None:
        (home / "config" / "vault.yaml").write_text(vault, encoding="utf-8")
    (home / "config" / "mcp_servers.json").write_text(
        json.dumps({"mcpServers": {"fx": {"container": {"image": image}}}}),
        encoding="utf-8",
    )
    return home


def _dispatch_env(home: Path | None) -> dict[str, str]:
    return {
        "MINI_ORK_HOME": "" if home is None else str(home),
        "MINI_ORK_ROOT": "",
        "MINI_ORK_RUN_DIR": "",
        "PATH": os.environ["PATH"],
    }


def test_tier_comes_from_dispatch_env_not_the_secret_chain(
    tmp_path, monkeypatch
):
    # Regression: the secure home is named only in the dispatch env, and a
    # file-only vault.yaml means the secret chain cannot resolve MINI_ORK_HOME
    # at all. Reading the tier from the chain (or from os.environ's configless
    # home) let an unpinned image through as simple; it must come from the
    # dispatch env passed alongside the secret chain.
    _isolate(monkeypatch, tmp_path, "simple")  # os.environ: a configless home
    secure_home = _secure_home(tmp_path, "secure")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # no `.mini-ork` here either
    registry = {"fx": {"container": {"image": "mcp/fetch:1.0"}}}
    with pytest.raises(McpRegistryError):
        resolve_grant(
            "fx", registry, {"UNRELATED": "x"},
            dispatch_env=_dispatch_env(secure_home),
        )


def test_dispatch_env_wins_over_a_secure_os_environ_home(
    tmp_path, monkeypatch
):
    # The inverse: os.environ names the secure home, the dispatch env a simple
    # one with an unpinned image. Honouring the dispatch env means this
    # resolves; reading os.environ would refuse.
    _isolate(monkeypatch, tmp_path, "simple")
    _secure_home(tmp_path, "ossecure")
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path / "orkhome-ossecure"))
    simple_home = tmp_path / "orkhome-simple-target"
    (simple_home / "config").mkdir(parents=True)
    registry = {"fx": {"container": {"image": "mcp/fetch:1.0"}}}
    normalized = resolve_grant(
        "fx", registry, {"UNRELATED": "x"},
        dispatch_env=_dispatch_env(simple_home),
    )
    assert "mcp/fetch:1.0" in _argv_of(normalized)


# ── refusals shared by both tiers ───────────────────────────────────────────


def test_network_command_conflict_and_unknown_key_are_refused(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path, "a")
    for network in ("host", "mynet"):
        with pytest.raises(McpRegistryError):
            normalize_entry("fx", {"container": {"image": PINNED_IMAGE,
                                                 "network": network}})
    bridged = _argv_of(normalize_entry(
        "fx", {"container": {"image": PINNED_IMAGE, "network": "bridge"}}
    ))
    assert bridged[bridged.index("--network") + 1] == "bridge"

    with pytest.raises(McpRegistryError):
        normalize_entry(
            "fx", {"command": "python3", "container": {"image": PINNED_IMAGE}}
        )
    with pytest.raises(McpRegistryError):
        normalize_entry("fx", {"container": {"image": PINNED_IMAGE,
                                             "volumes": ["/x:/y"]}})

    _secure(monkeypatch, tmp_path, "b")
    with pytest.raises(McpRegistryError):
        normalize_entry("fx", {"container": {"image": PINNED_IMAGE,
                                             "network": "host"}})


# ── runtime selection ───────────────────────────────────────────────────────


def test_runtime_fails_closed_naming_both_binaries(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path, "a", shims=())
    with pytest.raises(McpRegistryError) as raised:
        normalize_entry("fx", {"container": {"image": "mcp/fetch:1.0"}})
    assert "docker" in str(raised.value) and "podman" in str(raised.value)


def test_runtime_podman_selected_and_auto_fallback(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path, "a", shims=("docker", "podman"),
             config="runtime: podman\n")
    _is_runtime(
        normalize_entry("fx", {"container": {"image": "mcp/fetch:1.0"}}),
        tmp_path / "bin-a" / "podman",
    )
    _isolate(monkeypatch, tmp_path, "b", shims=("podman",))
    _is_runtime(
        normalize_entry("fx", {"container": {"image": "mcp/fetch:1.0"}}),
        tmp_path / "bin-b" / "podman",
    )


# ── config file ─────────────────────────────────────────────────────────────


def test_container_config_fails_closed(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path, "a", config="runtime: [docker\n")
    with pytest.raises(McpRegistryError):
        normalize_entry("fx", {"container": {"image": "mcp/fetch:1.0"}})
    _isolate(monkeypatch, tmp_path, "b", config="bogus: true\nruntime: docker\n")
    with pytest.raises(McpRegistryError):
        normalize_entry("fx", {"container": {"image": "mcp/fetch:1.0"}})


def test_simple_tier_warns_once_for_an_unpinned_image(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path, "a")
    assert _argv_of(normalize_entry("fx", {"container": {"image": "mcp/fetch:1.0"}}))
    assert len([ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]) == 1

    assert _argv_of(normalize_entry("fx", {"container": {"image": PINNED_IMAGE}}))
    assert not [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]


# ── end to end through a fake runtime ───────────────────────────────────────

ECHO_SERVER = '''#!/usr/bin/env python3
import json
import sys


def send(payload):
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.stdout.flush()


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        message = json.loads(line)
    except ValueError:
        continue
    if not isinstance(message, dict) or "method" not in message:
        continue
    rid = message.get("id")
    method = message["method"]
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "echo-fixture", "version": "1.0"},
        }})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [{
            "name": "echo",
            "description": "Echo the caller's text back.",
            "inputSchema": {"type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"]},
        }]}})
    elif method == "tools/call":
        arguments = (message.get("params") or {}).get("arguments") or {}
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text",
                         "text": "echo: " + str(arguments.get("text", ""))}],
            "isError": False,
        }})
'''


def _cli_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "orkhome"
    (home / "config").mkdir(parents=True, exist_ok=True)
    userhome = tmp_path / "userhome"
    userhome.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_ROOT", str(home))
    monkeypatch.delenv("MINI_ORK_RUN_DIR", raising=False)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("HOME", str(userhome))
    return home, bindir


def test_cli_add_and_test_through_a_docker_shim(tmp_path, monkeypatch, capsys):
    _home, bindir = _cli_home(monkeypatch, tmp_path)
    server = tmp_path / "echo_server.py"
    server.write_text(ECHO_SERVER, encoding="utf-8")
    record = tmp_path / "record.jsonl"
    shim = bindir / "docker"
    shim.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"RECORD = {json.dumps(str(record))}\n"
        f"SERVER = {json.dumps(str(server))}\n"
        "with open(RECORD, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'argv': sys.argv[1:], "
        "'env_names': sorted(os.environ)}) + '\\n')\n"
        "os.execv(sys.executable, [sys.executable, SERVER])\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)

    from mini_ork.cli import mcp_cmd

    assert mcp_cmd.main(
        ["add", "fx", "--container", "fx:1", "--env", "TOKEN=abc"]
    ) == 0
    capsys.readouterr()
    record.unlink(missing_ok=True)

    assert mcp_cmd.main(
        ["test", "fx", "--tool", "echo", "--args", '{"text": "hi"}']
    ) == 0
    assert "echo: hi" in capsys.readouterr().out

    rows = [json.loads(line) for line in record.read_text().splitlines() if line.strip()]
    assert rows
    for row in rows:
        argv = [str(part) for part in row["argv"]]
        assert argv[:3] == ["run", "--rm", "-i"]
        assert argv[argv.index("-e") + 1] == "TOKEN"
        # `-e TOKEN` only carries a value if the runtime process actually has
        # TOKEN in its environment; assert the value reached it.
        assert "TOKEN" in row["env_names"]
        assert "abc" not in " ".join(argv)


def test_node_config_wraps_the_container_argv_after_the_guard(tmp_path, monkeypatch):
    _home, bindir = _cli_home(monkeypatch, tmp_path)
    shim = bindir / "docker"
    shim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    shim.chmod(0o755)

    write_entry("fx", {
        "container": {"image": "mcp/fetch:1.0", "args": ["--x"]},
        "env": {"TOKEN": "s3cret"},
    })
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    from mini_ork.dispatch.providers import _write_node_mcp_config

    out_path = _write_node_mcp_config("fx", str(run_dir))
    assert out_path is not None
    entry = json.loads(Path(out_path).read_text())["mcpServers"]["fx"]
    args = [str(part) for part in entry["args"]]
    # The runtime guard wrapper is `<python> -I -c <bootstrap> --server … --`.
    assert args[0] == "-I" and args[1] == "-c" and "--server" in args
    tail = args[args.index("--", 2) + 1:]
    assert [os.path.realpath(tail[0]), *tail[1:]] == [
        os.path.realpath(str(shim)), *CONTRACT2_ARGV
    ]


def test_list_and_usage_show_the_container_surface(tmp_path, monkeypatch, capsys):
    _home, bindir = _cli_home(monkeypatch, tmp_path)
    shim = bindir / "docker"
    shim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    shim.chmod(0o755)

    from mini_ork.cli import mcp_cmd

    assert mcp_cmd.main(["add", "fx", "--container", "fx:1"]) == 0
    listing = capsys.readouterr().out
    assert "container" in listing.lower()
    assert "fx:1" in listing

    assert mcp_cmd.main(["--help"]) == 0
    usage = capsys.readouterr().out
    for flag in ("--container", "--network", "--mount", "--memory", "--cpus", "--user"):
        assert flag in usage


def test_add_rejects_container_options_without_container(tmp_path, monkeypatch, capsys):
    _cli_home(monkeypatch, tmp_path)
    from mini_ork.cli import mcp_cmd

    # A container-only flag paired with a host transport is an error, not a
    # silently dropped option that leaves the operator believing it is sandboxed.
    assert mcp_cmd.main(
        ["add", "x", "--command", "npx", "--network", "none"]
    ) == 2
    assert "--container" in capsys.readouterr().err
    assert mcp_cmd.main(
        ["add", "y", "--url", "https://example.com", "--mount", "/a:/b"]
    ) == 2
    assert "--container" in capsys.readouterr().err
