"""The host-plugin manifests at the repo root are a contract four harnesses read.

Claude Code reads ``.claude-plugin/plugin.json``; Codex reads
``.codex-plugin/plugin.json`` (and falls back to the Claude and Cursor
manifests); Cursor reads ``.cursor-plugin/plugin.json``; Gemini CLI reads
``gemini-extension.json``. A path that does not resolve, a version that drifts
from ``mini_ork/version.py``, or a hook script that is not executable fails at
install time on the user's machine, where no test runs. So the checks are here.

Two invariants are policy, not plumbing, and are pinned on purpose:

* the shipped MCP server is **read-only** (`mcp-context` without `--control`);
  run control is a separately named server the operator enables by hand;
* no manifest carries a credential-shaped value — a manifest names a command,
  never a token.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from mini_ork.dispatch.skill_registry import load_skills  # noqa: E402
from mini_ork.version import __version__  # noqa: E402

MANIFESTS = {
    "claude": REPO / ".claude-plugin" / "plugin.json",
    "codex": REPO / ".codex-plugin" / "plugin.json",
    "cursor": REPO / ".cursor-plugin" / "plugin.json",
    "gemini": REPO / "gemini-extension.json",
}
MARKETPLACES = {
    "claude": REPO / ".claude-plugin" / "marketplace.json",
    "codex": REPO / ".agents" / "plugins" / "marketplace.json",
}
HOOKS_FILE = REPO / "hooks" / "agent-hooks.json"
MCP_FILE = REPO / "mcp.json"

#: Hook events Claude Code and Codex both dispatch to a plugin's hooks file.
_HOOK_EVENTS = {
    "PreToolUse",
    "PostToolUse",
    "UserPromptSubmit",
    "SubagentStop",
    "Stop",
    "SessionStart",
    "SessionEnd",
    "Notification",
    "PreCompact",
}
_PLUGIN_ROOT_PREFIX = '"${CLAUDE_PLUGIN_ROOT}"/'
_SECRET_RE = re.compile(r"(?i)(bearer|token|api[_-]?key|secret|password)")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _relative_paths(value) -> list[str]:
    """Every ``./…`` string anywhere in a manifest, the paths a host resolves."""
    found: list[str] = []
    if isinstance(value, str):
        if value.startswith("./"):
            found.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            found.extend(_relative_paths(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_relative_paths(item))
    return found


@pytest.mark.parametrize("host", sorted(MANIFESTS))
def test_manifest_names_the_plugin_and_the_engine_version(host: str) -> None:
    data = _load(MANIFESTS[host])
    assert data["name"] == "mini-ork", host
    assert data["version"] == __version__, (
        f"{MANIFESTS[host].relative_to(REPO)} says {data['version']!r} but "
        f"mini_ork/version.py says {__version__!r}; bump both at release"
    )
    assert data["description"].strip(), host


@pytest.mark.parametrize("host", sorted(MANIFESTS))
def test_every_manifest_path_resolves_inside_the_repo(host: str) -> None:
    data = _load(MANIFESTS[host])
    paths = _relative_paths(data)
    # Cursor discovers skills/ and mcp.json by convention; Gemini names its
    # context file without a ./ prefix (checked in its own test below).
    if host in ("claude", "codex"):
        assert paths, f"{host} manifest names no paths; it would ship nothing"
    for rel in paths:
        target = (REPO / rel).resolve()
        assert target.exists(), f"{host}: {rel} does not exist"
        assert REPO.resolve() in target.parents or target == REPO.resolve(), (
            f"{host}: {rel} escapes the plugin root"
        )


def test_hooks_file_wraps_the_event_map_and_names_executable_scripts() -> None:
    data = _load(HOOKS_FILE)
    # A hooks *file* carries the "hooks" wrapper; a file with only the event
    # map fails to load in Claude Code.
    assert set(data) == {"hooks"}
    events = data["hooks"]
    assert events, "no hook events declared"
    assert set(events) <= _HOOK_EVENTS, set(events) - _HOOK_EVENTS
    seen: list[str] = []
    for event, groups in events.items():
        assert isinstance(groups, list) and groups, event
        for group in groups:
            assert isinstance(group.get("hooks"), list) and group["hooks"], event
            for hook in group["hooks"]:
                assert hook["type"] == "command", (event, hook)
                command = hook["command"]
                # Shell form (no ``args``): the expanded root must stay one
                # word, so the placeholder is double-quoted.
                assert "args" not in hook, (event, hook)
                assert command.startswith(_PLUGIN_ROOT_PREFIX), (event, command)
                rel = command[len(_PLUGIN_ROOT_PREFIX):]
                script = REPO / rel
                assert script.is_file(), (event, rel)
                assert os.access(script, os.X_OK), (
                    f"{rel} is not executable; the host runs it as a command"
                )
                assert hook.get("timeout", 0) > 0, (event, rel)
                seen.append(rel)
    # Every shipped hook script is wired, and nothing is wired twice.
    shipped = sorted(p.relative_to(REPO).as_posix() for p in (REPO / "hooks").glob("*.sh"))
    assert sorted(seen) == shipped, (sorted(seen), shipped)


def test_shipped_mcp_server_is_read_only_and_carries_no_secret() -> None:
    servers = _load(MCP_FILE)["mcpServers"]
    assert set(servers) == {"mini-ork"}, "exactly one server ships: the read-only context server"
    server = servers["mini-ork"]
    assert server["command"] == "mini-ork", "the engine on PATH, not a path into this checkout"
    assert server["args"] == ["mcp-context"]
    assert "--control" not in server["args"]
    assert not server.get("env"), "no env in a shipped manifest (MO_MCP_CONTROL stays off)"
    assert not server.get("headers")
    assert not _SECRET_RE.search(json.dumps(server)), server


def test_gemini_extension_declares_the_same_server_and_a_context_file() -> None:
    data = _load(MANIFESTS["gemini"])
    assert data["mcpServers"] == _load(MCP_FILE)["mcpServers"], (
        "gemini-extension.json must carry the same server as mcp.json"
    )
    context = REPO / data["contextFileName"]
    assert context.is_file(), data["contextFileName"]
    text = context.read_text(encoding="utf-8")
    assert "mcp-context --control" in text, "the context file must say how control is enabled"
    assert not _SECRET_RE.search(json.dumps(data)), data


@pytest.mark.parametrize("host", sorted(MANIFESTS) + sorted(f"{k}-marketplace" for k in MARKETPLACES))
def test_no_manifest_mentions_the_control_flag(host: str) -> None:
    path = MARKETPLACES[host.removesuffix("-marketplace")] if host.endswith("-marketplace") else MANIFESTS[host]
    assert "--control" not in path.read_text(encoding="utf-8"), path


def test_claude_marketplace_publishes_this_repo_root_as_the_plugin() -> None:
    data = _load(MARKETPLACES["claude"])
    assert data["name"] == "sourceshift"
    assert data["owner"]["name"]
    plugins = data["plugins"]
    assert [p["name"] for p in plugins] == ["mini-ork"]
    assert plugins[0]["source"] == "./"
    # The marketplace's plugin name must equal plugin.json's name.
    assert plugins[0]["name"] == _load(MANIFESTS["claude"])["name"]


def test_codex_marketplace_points_at_the_repo_root() -> None:
    data = _load(MARKETPLACES["codex"])
    assert data["name"] == "sourceshift"
    plugins = data["plugins"]
    assert [p["name"] for p in plugins] == ["mini-ork"]
    assert plugins[0]["source"] == {"source": "local", "path": "."}
    assert plugins[0]["name"] == _load(MANIFESTS["codex"])["name"]


def test_codex_manifest_points_skills_hooks_and_servers_at_the_shared_files() -> None:
    data = _load(MANIFESTS["codex"])
    assert data["skills"] == "./skills"
    assert data["mcpServers"] == "./mcp.json"
    assert data["hooks"] == "./hooks/agent-hooks.json"


def test_claude_manifest_points_skills_hooks_and_servers_at_the_shared_files() -> None:
    data = _load(MANIFESTS["claude"])
    assert data["skills"] == ["./skills"]
    assert data["mcpServers"] == "./mcp.json"
    assert data["hooks"] == "./hooks/agent-hooks.json"
    assert data["license"] == "Apache-2.0"


def test_shipped_skills_are_real_skill_directories() -> None:
    skills = sorted(p.name for p in (REPO / "skills").iterdir() if p.is_dir())
    assert skills, "skills/ is empty"
    for name in skills:
        assert (REPO / "skills" / name / "SKILL.md").is_file(), name


def test_engine_skill_root_links_to_the_shipped_skills() -> None:
    """``skill_source_dirs`` reads ``<root>/.agents/skills``; the plugin ships ``skills/``.

    The links make one directory serve the engine's lanes, Zed, Codex's
    repo-scoped skill root and every host plugin.
    """
    for name in ("mini-ork", "wizard"):
        link = REPO / ".agents" / "skills" / name
        assert link.is_symlink(), f".agents/skills/{name} must be a symlink into skills/"
        assert link.resolve() == (REPO / "skills" / name).resolve(), name
        assert (link / "SKILL.md").is_file(), name
    found = load_skills({"MINI_ORK_ROOT": str(REPO)})
    assert {"mini-ork", "wizard"} <= set(found), sorted(found)


@pytest.mark.parametrize("doc", ["README.md", "docs/PYTHON-SDK.md"])
def test_the_docs_install_the_wheel_of_this_version(doc: str) -> None:
    """The download link carries the version twice and nothing else reminds the
    releaser of it, so a release would leave readers installing the old one."""
    links = re.findall(r"releases/download/v([\d.]+)/mini_ork-([\d.]+)-py3",
                       (REPO / doc).read_text(encoding="utf-8"))
    assert links and set(links) == {(__version__, __version__)}, (
        f"{doc} installs {links}; bump it with mini_ork/version.py")
