"""Contracts for ``mini-ork hosts`` — the plugin installer for agent harnesses.

The command's value is that it is predictable: it runs the hosts' own CLIs and
nothing else, adds run control only when asked, skips what is already there,
and prints every command before running it under ``--dry-run``. None of these
tests shell out.
"""
from __future__ import annotations

import json

import pytest

from mini_ork.cli import hosts_cmd


def _hooks(present=("claude", "codex", "gemini"), probe_out: dict | None = None, rc: int = 0):
    calls: list[list[str]] = []
    probes: list[list[str]] = []
    probe_out = probe_out or {}

    def which(name):
        return f"/usr/bin/{name}" if name in present else None

    def run(argv):
        calls.append(list(argv))
        return rc

    def probe(argv):
        probes.append(list(argv))
        return 0, probe_out.get(" ".join(argv), "")

    return hosts_cmd.Hooks(which=which, run=run, probe=probe), calls, probes


# --------------------------------------------------------------------------
# Plans: exactly the hosts' own commands
# --------------------------------------------------------------------------


def test_setup_runs_the_hosts_own_cli_in_order():
    hooks, calls, _ = _hooks()
    results, _ = hosts_cmd.run(["setup"], hooks)
    assert [r.status for r in results] == ["ok", "ok", "ok"]
    assert calls == [
        ["claude", "plugin", "marketplace", "add", "SourceShift/mini-ork"],
        ["claude", "plugin", "install", "mini-ork@sourceshift"],
        ["codex", "plugin", "marketplace", "add", "SourceShift/mini-ork"],
        ["codex", "plugin", "add", "mini-ork@sourceshift"],
        ["gemini", "extensions", "install", "https://github.com/SourceShift/mini-ork"],
    ]


def test_setup_without_control_never_mentions_the_control_server():
    hooks, calls, _ = _hooks()
    hosts_cmd.run(["setup"], hooks)
    flat = " ".join(" ".join(c) for c in calls)
    assert "--control" not in flat
    assert hosts_cmd.CONTROL_SERVER not in flat


def test_control_adds_one_named_server_per_host_and_nothing_else_changes():
    hooks, calls, _ = _hooks()
    hosts_cmd.run(["setup", "--control"], hooks)
    control = [c for c in calls if hosts_cmd.CONTROL_SERVER in c]
    assert control == [
        ["claude", "mcp", "add", "--scope", "user", "mini-ork-control", "--",
         "mini-ork", "mcp-context", "--control"],
        ["codex", "mcp", "add", "mini-ork-control", "--", "mini-ork", "mcp-context", "--control"],
        ["gemini", "mcp", "add", "-s", "user", "mini-ork-control", "mini-ork", "mcp-context", "--control"],
    ]
    # The plugin steps are unchanged by --control.
    assert len(calls) == 5 + 3


def test_yes_adds_each_hosts_non_interactive_flag():
    hooks, calls, _ = _hooks()
    hosts_cmd.run(["setup", "--yes"], hooks)
    assert ["claude", "plugin", "install", "mini-ork@sourceshift", "-y"] in calls
    assert ["gemini", "extensions", "install", "https://github.com/SourceShift/mini-ork", "--consent"] in calls
    # codex has no confirmation flag; its argv is unchanged
    assert ["codex", "plugin", "add", "mini-ork@sourceshift"] in calls


def test_local_source_links_gemini_with_consent_under_yes(tmp_path):
    hooks, calls, _ = _hooks(present=("gemini",))
    hosts_cmd.run(["setup", "--yes", "--source", str(tmp_path)], hooks)
    assert calls == [["gemini", "extensions", "link", str(tmp_path.resolve()), "--consent"]]


def test_local_source_is_linked_in_gemini_and_added_as_a_path_marketplace(tmp_path):
    hooks, calls, _ = _hooks()
    hosts_cmd.run(["setup", "--source", str(tmp_path)], hooks)
    assert ["claude", "plugin", "marketplace", "add", str(tmp_path)] in calls
    assert ["codex", "plugin", "marketplace", "add", str(tmp_path)] in calls
    assert ["gemini", "extensions", "link", str(tmp_path.resolve())] in calls
    assert not any("install" in c and c[0] == "gemini" for c in calls)


def test_uninstall_reverses_setup_and_removes_control_only_when_asked():
    hooks, calls, _ = _hooks()
    hosts_cmd.run(["uninstall"], hooks)
    assert calls == [
        ["claude", "plugin", "uninstall", "mini-ork@sourceshift"],
        ["claude", "plugin", "marketplace", "remove", "sourceshift"],
        ["codex", "plugin", "remove", "mini-ork@sourceshift"],
        ["codex", "plugin", "marketplace", "remove", "sourceshift"],
        ["gemini", "extensions", "uninstall", "mini-ork"],
    ]
    hooks, calls, _ = _hooks()
    hosts_cmd.run(["uninstall", "--control"], hooks)
    assert ["claude", "mcp", "remove", "--scope", "user", "mini-ork-control"] in calls
    assert ["codex", "mcp", "remove", "mini-ork-control"] in calls
    assert ["gemini", "mcp", "remove", "-s", "user", "mini-ork-control"] in calls


# --------------------------------------------------------------------------
# Idempotence, skips, failures
# --------------------------------------------------------------------------


def test_already_configured_marketplace_and_plugin_are_not_added_twice():
    hooks, calls, probes = _hooks(
        present=("claude",),
        probe_out={
            "claude plugin marketplace list": "sourceshift  https://github.com/SourceShift/mini-ork",
            "claude plugin list": "mini-ork@sourceshift  0.11.0  enabled",
        },
    )
    results, _ = hosts_cmd.run(["setup"], hooks)
    assert calls == []
    assert results[0].status == "ok"
    assert "already done" in results[0].detail
    assert probes == [["claude", "plugin", "marketplace", "list"], ["claude", "plugin", "list"]]


def test_codex_listing_an_available_but_uninstalled_plugin_does_not_skip_the_install():
    listing = "Marketplace `sourceshift`\nmini-ork@sourceshift  not installed  /path\n"
    hooks, calls, _ = _hooks(present=("codex",), probe_out={
        "codex plugin marketplace list": "sourceshift  /path",
        "codex plugin list": listing,
    })
    results, _ = hosts_cmd.run(["setup"], hooks)
    assert calls == [["codex", "plugin", "add", "mini-ork@sourceshift"]]
    assert "already done: add marketplace" in results[0].detail
    hooks, calls, _ = _hooks(present=("codex",), probe_out={
        "codex plugin marketplace list": "sourceshift  /path",
        "codex plugin list": "mini-ork@sourceshift  installed, enabled  0.12.0",
    })
    hosts_cmd.run(["setup"], hooks)
    assert calls == []


def test_dry_run_lists_commands_even_for_a_host_not_on_path(capsys):
    hooks, calls, _ = _hooks(present=())
    rc = _main(["setup", "--host", "codex", "--dry-run"], hooks)
    assert rc == 0 and calls == []
    out = capsys.readouterr().out
    assert "[skip]" in out and "$ codex plugin marketplace add SourceShift/mini-ork" in out


def test_local_source_with_a_dev_mcp_json_is_called_out_for_claude(tmp_path):
    (tmp_path / ".mcp.json").write_text("{}", encoding="utf-8")
    hooks, _, _ = _hooks(present=("claude",))
    results, _ = hosts_cmd.run(["setup", "--source", str(tmp_path)], hooks)
    assert results[0].status == "ok"
    assert ".mcp.json" in results[0].detail and "install from GitHub" in results[0].detail
    hooks, _, _ = _hooks(present=("claude",))
    results, _ = hosts_cmd.run(["setup"], hooks)
    assert ".mcp.json" not in results[0].detail


def test_installed_gemini_extension_is_not_reinstalled():
    hooks, calls, _ = _hooks(present=("gemini",), probe_out={"gemini extensions list": "mini-ork (0.11.0)"})
    results, _ = hosts_cmd.run(["setup"], hooks)
    assert calls == []
    assert "already done: install extension" in results[0].detail


def test_missing_cli_is_skipped_with_the_exact_next_command():
    hooks, calls, _ = _hooks(present=("claude",))
    results, _ = hosts_cmd.run(["setup", "--host", "claude,codex"], hooks)
    assert [r.host for r in results] == ["claude", "codex"]
    assert results[1].status == "skipped"
    assert "mini-ork hosts setup --host codex" in results[1].detail
    assert all(c[0] == "claude" for c in calls)


def test_no_host_on_path_is_reported_not_silent():
    hooks, calls, _ = _hooks(present=())
    results, _ = hosts_cmd.run(["setup"], hooks)
    assert calls == []
    assert results[0].status == "skipped"
    assert "--host" in results[0].detail


def test_a_failing_command_stops_that_host_and_names_the_command():
    hooks, calls, _ = _hooks(present=("codex",), rc=3)
    results, _ = hosts_cmd.run(["setup"], hooks)
    assert results[0].status == "failed"
    assert "codex plugin marketplace add SourceShift/mini-ork" in results[0].detail
    assert "exited 3" in results[0].detail
    assert calls == [["codex", "plugin", "marketplace", "add", "SourceShift/mini-ork"]]


def test_dry_run_prints_every_command_and_runs_none(capsys):
    hooks, calls, probes = _hooks()
    rc = _main(["setup", "--control", "--dry-run"], hooks)
    assert rc == 0
    assert calls == [] and probes == []
    out = capsys.readouterr().out
    assert "$ claude plugin marketplace add SourceShift/mini-ork" in out
    assert "$ gemini mcp add -s user mini-ork-control mini-ork mcp-context --control" in out
    assert "(dry run)" in out


def test_status_returns_each_hosts_listing():
    hooks, calls, _ = _hooks(probe_out={"codex plugin list": "mini-ork@sourceshift"})
    results, _ = hosts_cmd.run(["status", "--host", "codex"], hooks)
    assert calls == []
    assert results[0].status == "ok"
    assert "mini-ork@sourceshift" in results[0].detail


# --------------------------------------------------------------------------
# CLI surface
# --------------------------------------------------------------------------


def _main(argv, hooks):
    """``main`` with injected hooks: route ``run`` through the test's hooks."""
    import mini_ork.cli.hosts_cmd as mod

    original = mod.Hooks
    mod.Hooks = lambda: hooks  # type: ignore[assignment]
    try:
        return mod.main(list(argv))
    finally:
        mod.Hooks = original


def test_unknown_host_or_verb_exits_two(capsys):
    hooks, _, _ = _hooks()
    assert _main(["setup", "--host", "cursor"], hooks) == 2
    assert "unknown host" in capsys.readouterr().err
    assert _main(["frobnicate"], hooks) == 2
    assert _main([], hooks) == 2


def test_help_exits_zero_and_names_control(capsys):
    hooks, _, _ = _hooks()
    assert _main(["--help"], hooks) == 0
    out = capsys.readouterr().out
    assert "--control" in out and "read-only" in out


def test_json_output_is_machine_readable(capsys):
    hooks, _, _ = _hooks(present=("claude",))
    assert _main(["setup", "--dry-run", "--json"], hooks) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["hosts"][0]["host"] == "claude"
    assert data["hosts"][0]["commands"][0] == ["claude", "plugin", "marketplace", "add", "SourceShift/mini-ork"]


def test_failure_exits_one(capsys):
    hooks, _, _ = _hooks(present=("gemini",), rc=1)
    assert _main(["setup"], hooks) == 1
    assert "[FAILED]" in capsys.readouterr().out


@pytest.mark.parametrize("host", hosts_cmd.HOSTS)
def test_every_host_has_a_default_source_and_an_install_hint(host):
    assert hosts_cmd.DEFAULT_SOURCE[host]
    assert hosts_cmd._INSTALL_HINT[host]


def test_local_source_warns_codex_about_the_hang(tmp_path):
    hooks, _, _ = _hooks(present=("codex",))
    results, _ = hosts_cmd.run(["setup", "--source", str(tmp_path)], hooks)
    assert "GitHub source" in results[0].detail
    hooks, _, _ = _hooks(present=("codex",))
    results, _ = hosts_cmd.run(["setup"], hooks)
    assert "GitHub source" not in results[0].detail
