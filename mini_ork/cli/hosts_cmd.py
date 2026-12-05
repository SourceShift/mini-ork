"""``mini-ork hosts`` — install the repo-root plugin into the agent harnesses on this machine.

The repository root is a plugin for Claude Code (``.claude-plugin/``), Codex
(``.codex-plugin/`` + ``.agents/plugins/marketplace.json``) and a Gemini CLI
extension (``gemini-extension.json``); ``docs/operator/host-plugins.md`` has the
layout. Each host owns its configuration and ships a CLI that edits it, so this
command never writes a settings file itself: it runs the host's own commands
with the right arguments, in the right order, and reports what each one did.

Four properties the tests pin:

* **Idempotent.** A marketplace or plugin the host already lists is not added
  again; a second ``setup`` is a no-op that says so.
* **Read-only by default.** The plugin ships the read-only ``mcp-context``
  server. Run control (``start_run``, ``stop_run``, ``certify``) is a second
  server, ``mini-ork-control``, added only with ``--control``.
* **Nothing hidden.** ``--dry-run`` prints every argv this command would run,
  one per line, and runs none of them. A host whose CLI is not on ``PATH`` is
  reported as skipped with the exact command to run later, never as done.
* **A local checkout ships only what git would commit.** Claude Code and Codex
  take the whole marketplace directory as the plugin, so a local ``--source``
  is staged first (``stage_local_source``) and the hosts get the staged copy:
  gitignored run state under ``.mini-ork/`` and a dev ``.mcp.json`` never
  reach them.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

#: Hosts this command can drive, in the order they are reported.
HOSTS = ("claude", "codex", "gemini")

MARKETPLACE = "sourceshift"
PLUGIN = "mini-ork"
PLUGIN_ID = f"{PLUGIN}@{MARKETPLACE}"
CONTROL_SERVER = "mini-ork-control"
CONTROL_ARGV = ["mini-ork", "mcp-context", "--control"]

#: Where each host fetches the plugin from when ``--source`` is not given.
DEFAULT_SOURCE = {
    "claude": "SourceShift/mini-ork",
    "codex": "SourceShift/mini-ork",
    "gemini": "https://github.com/SourceShift/mini-ork",
}

#: Hosts whose plugin root is the marketplace directory itself, so a local
#: ``--source`` is staged for them. Gemini CLI links the checkout instead.
STAGED_HOSTS = ("claude", "codex")
#: Overrides where a local ``--source`` is staged (default ``~/.mini-ork/host-source``).
#: Not ``MINI_ORK_HOME``: that is usually the checkout's own ``.mini-ork/``.
STAGE_DIR_ENV = "MINI_ORK_HOST_SOURCE_DIR"
#: Written into a staging dir; an existing directory without it is never wiped.
_STAGE_MARKER = ".mini-ork-host-source"

_USAGE = """Usage:
  mini-ork hosts setup     [--host <list>] [--source <repo|url|path>] [--control] [-y] [--dry-run] [--json]
  mini-ork hosts status    [--host <list>] [--json]
  mini-ork hosts uninstall [--host <list>] [--control] [--dry-run] [--json]

Installs the mini-ork plugin (this repository root) into the agent harnesses on
this machine by running each host's own CLI: Claude Code, Codex, Gemini CLI.

Options:
      --host <list>        Hosts to drive: claude,codex,gemini (default: every one on PATH)
      --source <src>       Marketplace / extension source: owner/repo, a git URL, or a local
                           checkout (default: SourceShift/mini-ork). A local checkout is
                           staged for Claude Code and Codex as the files git would commit
                           (never .mini-ork/ run state) under ~/.mini-ork/host-source, and
                           linked in Gemini CLI so edits show up without reinstalling.
      --control            Also add the run-control MCP server (mini-ork-control:
                           `mini-ork mcp-context --control`) — start_run, stop_run, certify
  -y, --yes                Skip the hosts' confirmation prompts (gemini --consent)
      --dry-run            Print every command, run nothing
      --json               Machine-readable results
  -h, --help               This text

The shipped MCP server is read-only; `--control` is the only way this command
adds run control, and `uninstall --control` removes it again.
"""


@dataclass
class Step:
    """One host command: the argv to run and why."""

    host: str
    label: str
    argv: list[str]
    #: ``probe`` steps only read state (their stdout decides a later step);
    #: ``action`` steps change the host and are what ``--dry-run`` prints.
    kind: str = "action"


@dataclass
class HostResult:
    host: str
    status: str  # "ok" | "skipped" | "failed"
    detail: str
    commands: list[list[str]] = field(default_factory=list)


@dataclass
class Hooks:
    """Indirection for the pieces tests replace; nothing here shells out in a test."""

    which: Callable[[str], str | None] = shutil.which
    #: Run an action step with inherited stdio; returns the exit code.
    run: Callable[[list[str]], int] = field(default=None)  # type: ignore[assignment]
    #: Run a probe step capturing stdout; returns (exit code, stdout).
    probe: Callable[[list[str]], tuple[int, str]] = field(default=None)  # type: ignore[assignment]
    #: Stage a local source into a directory; returns the number of files copied.
    stage: Callable[[str, Path], int] = field(default=None)  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.run is None:
            self.run = _run
        if self.probe is None:
            self.probe = _probe
        if self.stage is None:
            self.stage = stage_local_source


def _run(argv: list[str]) -> int:
    return subprocess.run(argv, check=False).returncode


def _probe(argv: list[str]) -> tuple[int, str]:
    """A read-only host command; its stdout decides a later step and is shown by ``status``.

    stderr is appended only on failure: the host CLIs print runtime deprecation
    notices there on every call, and those are not state.
    """
    proc = subprocess.run(argv, check=False, capture_output=True, text=True)
    out = proc.stdout or ""
    if proc.returncode != 0:
        out += proc.stderr or ""
    return proc.returncode, out


# --------------------------------------------------------------------------
# Plans
# --------------------------------------------------------------------------


def _is_local_source(source: str) -> bool:
    return os.path.isdir(os.path.expanduser(source))


def stage_dir() -> Path:
    """Where ``setup`` stages a local ``--source`` for the hosts in ``STAGED_HOSTS``."""
    return Path(os.environ.get(STAGE_DIR_ENV) or "~/.mini-ork/host-source").expanduser()


def stage_local_source(source: str, dest: Path) -> int:
    """Copy the files git would commit from ``source`` into ``dest``; returns how many.

    A working checkout carries gitignored state the plugin must not ship:
    ``.mini-ork/`` run artifacts (12-17 GB per install on a dev machine, which
    is what looked like ``codex plugin add`` hanging on a local-path
    marketplace) and a dev ``.mcp.json`` that Claude Code would load, tokens
    and all. ``git ls-files --cached --others --exclude-standard`` is the
    tracked files plus the untracked ones not ignored, so uncommitted edits
    still reach the host. Raises ``ValueError`` for a source that is not a git
    checkout, a ``dest`` that overlaps it, or an existing ``dest`` this
    function did not create.
    """
    src = Path(source).expanduser().resolve()
    dest = dest.expanduser().resolve()
    if src.is_relative_to(dest) or dest.is_relative_to(src):
        raise ValueError(f"staging dir {dest} overlaps --source {src}; point {STAGE_DIR_ENV} elsewhere")
    proc = subprocess.run(
        ["git", "-C", str(src), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        check=False, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise ValueError(f"--source {source} is not a git checkout, so its gitignored run state "
                         "cannot be left out; install from GitHub (omit --source)")
    if dest.exists():
        if any(dest.iterdir()) and not (dest / _STAGE_MARKER).is_file():
            raise ValueError(f"refusing to replace {dest}: it is not a mini-ork staging dir")
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    copied = 0
    for rel in filter(None, proc.stdout.split("\0")):
        path, target = src / rel, dest / rel
        if path.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(os.readlink(path), target)
        elif path.is_file():  # skips files deleted in the working tree and submodule dirs
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        else:
            continue
        copied += 1
    (dest / _STAGE_MARKER).write_text(f"{src}\n", encoding="utf-8")
    return copied


def plan_setup(host: str, *, source: str | None, control: bool, yes: bool) -> list[Step]:
    """The steps ``setup`` runs for one host, probes first."""
    src = source or DEFAULT_SOURCE[host]
    steps: list[Step] = []
    if host == "claude":
        steps += [
            Step(host, "marketplaces", ["claude", "plugin", "marketplace", "list"], kind="probe"),
            Step(host, "add marketplace", ["claude", "plugin", "marketplace", "add", src]),
            Step(host, "plugins", ["claude", "plugin", "list"], kind="probe"),
            # `-y` accepts the marketplace-declared command; claude requires it
            # when stdin or stdout is not a TTY, else the install hangs.
            Step(host, "install plugin", ["claude", "plugin", "install", PLUGIN_ID, *(["-y"] if yes else [])]),
        ]
        if control:
            steps.append(Step(host, "add control server",
                              ["claude", "mcp", "add", "--scope", "user", CONTROL_SERVER, "--", *CONTROL_ARGV]))
    elif host == "codex":
        steps += [
            Step(host, "marketplaces", ["codex", "plugin", "marketplace", "list"], kind="probe"),
            Step(host, "add marketplace", ["codex", "plugin", "marketplace", "add", src]),
            Step(host, "plugins", ["codex", "plugin", "list"], kind="probe"),
            Step(host, "install plugin", ["codex", "plugin", "add", PLUGIN_ID]),
        ]
        if control:
            steps.append(Step(host, "add control server",
                              ["codex", "mcp", "add", CONTROL_SERVER, "--", *CONTROL_ARGV]))
    elif host == "gemini":
        steps.append(Step(host, "extensions", ["gemini", "extensions", "list"], kind="probe"))
        consent = ["--consent"] if yes else []
        if _is_local_source(src):
            steps.append(Step(host, "link extension",
                              ["gemini", "extensions", "link", str(Path(src).expanduser().resolve()), *consent]))
        else:
            steps.append(Step(host, "install extension", ["gemini", "extensions", "install", src, *consent]))
        if control:
            steps.append(Step(host, "add control server",
                              ["gemini", "mcp", "add", "-s", "user", CONTROL_SERVER, *CONTROL_ARGV]))
    else:  # pragma: no cover - guarded by _parse_hosts
        raise ValueError(host)
    return steps


def plan_uninstall(host: str, *, control: bool) -> list[Step]:
    steps: list[Step] = []
    if host == "claude":
        steps += [
            Step(host, "uninstall plugin", ["claude", "plugin", "uninstall", PLUGIN_ID]),
            Step(host, "remove marketplace", ["claude", "plugin", "marketplace", "remove", MARKETPLACE]),
        ]
        if control:
            steps.append(Step(host, "remove control server",
                              ["claude", "mcp", "remove", "--scope", "user", CONTROL_SERVER]))
    elif host == "codex":
        steps += [
            Step(host, "uninstall plugin", ["codex", "plugin", "remove", PLUGIN_ID]),
            Step(host, "remove marketplace", ["codex", "plugin", "marketplace", "remove", MARKETPLACE]),
        ]
        if control:
            steps.append(Step(host, "remove control server", ["codex", "mcp", "remove", CONTROL_SERVER]))
    elif host == "gemini":
        steps.append(Step(host, "uninstall extension", ["gemini", "extensions", "uninstall", PLUGIN]))
        if control:
            steps.append(Step(host, "remove control server",
                              ["gemini", "mcp", "remove", "-s", "user", CONTROL_SERVER]))
    else:  # pragma: no cover
        raise ValueError(host)
    return steps


def plan_status(host: str) -> list[Step]:
    if host == "claude":
        return [Step(host, "plugins", ["claude", "plugin", "list"], kind="probe")]
    if host == "codex":
        return [Step(host, "plugins", ["codex", "plugin", "list"], kind="probe")]
    if host == "gemini":
        return [Step(host, "extensions", ["gemini", "extensions", "list"], kind="probe")]
    raise ValueError(host)  # pragma: no cover


#: What a probe's stdout must contain for the action that follows it to be
#: skipped as already done. Keyed by the action step's label.
_ALREADY_DONE = {
    "add marketplace": MARKETPLACE,
    "install plugin": PLUGIN_ID,
    "install extension": PLUGIN,
    "link extension": PLUGIN,
}

def _already_done(step: Step, probe_out: str) -> bool:
    """Did the probe before ``step`` show its work already present?

    ``codex plugin list`` lists every plugin a marketplace *offers* with an
    install-state column, so the plugin id alone proves nothing there: the
    line must say installed and not "not installed". The other hosts list
    only what is installed.
    """
    marker = _ALREADY_DONE.get(step.label)
    if not marker or not probe_out:
        return False
    lines = [line for line in probe_out.splitlines() if marker in line]
    if not lines:
        return False
    if step.host == "codex" and step.label == "install plugin":
        return any("installed" in line and "not installed" not in line for line in lines)
    return True


_INSTALL_HINT = {
    "claude": "install Claude Code (https://claude.com/claude-code)",
    "codex": "install Codex (https://github.com/openai/codex)",
    "gemini": "install Gemini CLI (https://github.com/google-gemini/gemini-cli)",
}


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------


def _skipped(host: str, verb: str) -> HostResult:
    return HostResult(
        host, "skipped",
        f"{host} is not on PATH — {_INSTALL_HINT[host]}, then run `mini-ork hosts {verb} --host {host}`",
    )


def run_host(host: str, steps: Sequence[Step], hooks: Hooks, *, dry_run: bool, verb: str) -> HostResult:
    """Run one host's steps; a probe's output decides whether the next action runs."""
    commands = [s.argv for s in steps if s.kind == "action"]
    if not hooks.which(host):
        result = _skipped(host, verb)
        if dry_run:
            result.detail += f"; would run {len(commands)} command(s) once it is"
            result.commands = commands
        return result

    if dry_run:
        return HostResult(host, "ok", f"would run {len(commands)} command(s) (dry run)", commands)

    done: list[str] = []
    skipped: list[str] = []
    last_probe = ""
    for step in steps:
        if step.kind == "probe":
            rc, out = hooks.probe(step.argv)
            last_probe = out if rc == 0 else ""
            if verb == "status":
                done.append(out.strip() or f"{step.label}: (empty)")
            continue
        if _already_done(step, last_probe):
            skipped.append(step.label)
            last_probe = ""
            continue
        last_probe = ""
        rc = hooks.run(step.argv)
        if rc != 0:
            return HostResult(
                host, "failed",
                f"`{' '.join(step.argv)}` exited {rc}" + (f" (after: {', '.join(done)})" if done else ""),
                commands,
            )
        done.append(step.label)

    if verb == "status":
        return HostResult(host, "ok", "\n".join(done), commands)
    parts = []
    if done:
        parts.append(", ".join(done))
    if skipped:
        parts.append("already done: " + ", ".join(skipped))
    return HostResult(host, "ok", "; ".join(parts) or "nothing to do", commands)


def _render(results: Sequence[HostResult], *, dry_run: bool) -> str:
    lines = ["mini-ork hosts", ""]
    for r in results:
        mark = {"ok": "[ok]     ", "skipped": "[skip]   ", "failed": "[FAILED] "}[r.status]
        first, *rest = (r.detail or "").split("\n")
        lines.append(f"  {mark}{r.host:<8} {first}")
        for extra in rest:
            lines.append(f"  {'':9}{'':8} {extra}")
        if dry_run:
            for argv in r.commands:
                lines.append(f"  {'':9}{'':8} $ {' '.join(argv)}")
    return "\n".join(lines)


def _results_json(results: Sequence[HostResult]) -> str:
    return json.dumps(
        {"hosts": [
            {"host": r.host, "status": r.status, "detail": r.detail, "commands": r.commands}
            for r in results
        ]},
        indent=2,
    )


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _parse_hosts(raw: str | None, hooks: Hooks) -> list[str]:
    if not raw:
        return [h for h in HOSTS if hooks.which(h)]
    wanted: list[str] = []
    for part in raw.replace(" ", ",").split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name not in HOSTS:
            raise ValueError(f"unknown host {name!r}; choose from {', '.join(HOSTS)}")
        if name not in wanted:
            wanted.append(name)
    return wanted


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mini-ork hosts", add_help=False)
    sub = parser.add_subparsers(dest="verb")
    for verb in ("setup", "status", "uninstall"):
        p = sub.add_parser(verb, add_help=False)
        p.add_argument("--host", default=None)
        p.add_argument("--json", action="store_true")
        if verb != "status":
            p.add_argument("--control", action="store_true")
            p.add_argument("--dry-run", action="store_true")
        if verb == "setup":
            p.add_argument("--source", default=None)
            p.add_argument("-y", "--yes", action="store_true")
    return parser


def run(argv: Sequence[str], hooks: Hooks | None = None) -> tuple[list[HostResult], argparse.Namespace]:
    """Parse ``argv`` and run it; returns the per-host results. Raises ``ValueError`` on bad input."""
    hooks = hooks or Hooks()
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exc:  # argparse reports its own message; keep our exit codes
        raise ValueError("bad arguments") from exc
    if not args.verb:
        raise ValueError("a verb is required: setup, status or uninstall")

    hosts = _parse_hosts(args.host, hooks)
    dry_run = bool(getattr(args, "dry_run", False))
    control = bool(getattr(args, "control", False))
    source = getattr(args, "source", None)
    local = source if args.verb == "setup" and source and _is_local_source(source) else ""
    staged = str(stage_dir()) if local else ""
    stage_note = ""
    if local:
        if dry_run:
            stage_note = f"would stage the files git would commit from {local} into {staged}"
        elif any(h in STAGED_HOSTS and hooks.which(h) for h in hosts):
            copied = hooks.stage(local, Path(staged))
            stage_note = f"staged {copied} files from {local} into {staged}"
    results: list[HostResult] = []
    for host in hosts:
        if args.verb == "setup":
            host_source = staged if staged and host in STAGED_HOSTS else source
            steps = plan_setup(host, source=host_source, control=control, yes=args.yes)
        elif args.verb == "uninstall":
            steps = plan_uninstall(host, control=control)
        else:
            steps = plan_status(host)
        result = run_host(host, steps, hooks, dry_run=dry_run, verb=args.verb)
        if stage_note and host in STAGED_HOSTS and result.status == "ok":
            result.detail += "\n" + stage_note
        results.append(result)
    if not hosts:
        results.append(HostResult(
            "-", "skipped",
            "no supported host on PATH (claude, codex, gemini); install one, or name it with --host",
        ))
    return results, args


def main(rest: list[str], root: str = "") -> int:
    """Entry point invoked by ``mini-ork hosts ...``."""
    del root  # the hosts fetch the plugin from --source, not from this checkout
    if not rest or rest[0] in ("--help", "-h", "help"):
        sys.stdout.write(_USAGE)
        return 0 if rest else 2
    try:
        results, args = run(rest)
    except ValueError as exc:
        sys.stderr.write(f"mini-ork hosts: {exc}\n{_USAGE}")
        return 2
    if args.json:
        print(_results_json(results))
    else:
        print(_render(results, dry_run=bool(getattr(args, "dry_run", False))))
    return 1 if any(r.status == "failed" for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], os.environ.get("MINI_ORK_ROOT", "")))
