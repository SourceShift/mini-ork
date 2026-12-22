"""Node package-manager resolution for verifiers and reuse checks.

Verifiers and reuse predicates run inside the **target repo**, so the correct
package manager is a property of *that repo* — never of the engine host.
Hardcoding one is a real defect in both directions:

* ``npx eslint`` / ``npm run …`` against a repo declaring
  ``devEngines.packageManager = pnpm`` makes **npm refuse to start** — ``npm
  error code EBADDEVENGINES  Invalid name "pnpm" does not match "npm" for
  "packageManager"`` — before the tool runs at all. Observed live 2026-10-11 in
  ``recursive-validate-impl``: ``tier1_compile`` wrote ``lint_rc=1`` against
  ``tsc_rc=0``, and that **toolchain** failure was read as a **code** failure —
  cascading into 10 failed nodes and a rollback of a correct implementation.
* ``pnpm --dir …`` against an npm/yarn repo fails the mirror-image way.

Resolution order — the declaration is authoritative:

1. ``devEngines.packageManager.name`` — the repo's own statement of intent.
   ``onFail: "error"`` makes it a hard requirement, which is why nothing below
   ever substitutes a *different* manager: running npm against a pnpm-only repo
   IS the bug this module exists to prevent. If the declared manager is not
   installed, the command fails loudly rather than silently changing manager.
2. ``packageManager`` (``"pnpm@11.0.9"``).
3. The lockfile present (``pnpm-lock.yaml`` / ``yarn.lock`` / ``bun.lock*`` /
   ``package-lock.json``).
4. First of pnpm/yarn/bun/npm on ``PATH``; finally ``"npm"``.

``exec_argv`` prefers the repo's own installed ``node_modules/.bin/<tool>``.
That is the most robust choice and not a manager substitution: it is the exact
binary the repo pinned, it is what every manager's install produces, it cannot
trip a ``devEngines`` guard, and it is independent of the caller's cwd. The
same technique already backs ``recipes/code-fix/verifiers/typecheck.py``'s
``./node_modules/.bin/tsc``.

``run_argv`` and ``exec_argv`` always return an argv. A caller using either to
*detect* whether the repo has a usable node runner must gate on
``runnable_manager`` instead — otherwise a polyglot repo whose ``package.json``
exists but whose manager is not installed stops falling through to
pytest/cargo/go.

Verifiers are standalone scripts. The executor exports ``PYTHONPATH``
(``mini_ork/cli/execute.py``, ``_run_verifier_ref``) so this import resolves,
but each caller also bootstraps ``sys.path`` by walking up to the engine root —
so a verifier run by hand, or by a future caller that forgets, still imports.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time

MANAGERS = ("pnpm", "yarn", "bun", "npm")

# Literal argv heads a verifier must never hardcode. The four managers, plus
# `npx` — a *runner*, not a manager, which impersonates the ambient npm and
# trips the same `devEngines` guard. `npx` is the head the production defect
# actually used, so a guard over MANAGERS alone would miss its own bug.
DISALLOWED_ARGV_HEADS = (*MANAGERS, "npx", "npx.cmd")

_LOCKFILES = (
    ("pnpm-lock.yaml", "pnpm"),
    ("yarn.lock", "yarn"),
    ("bun.lockb", "bun"),
    ("bun.lock", "bun"),
    ("package-lock.json", "npm"),
)


def _package_json(root: str = ".") -> dict:
    """The repo's parsed ``package.json``, or ``{}`` when absent/unreadable."""
    try:
        with open(os.path.join(root, "package.json"), encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def declared_manager(root: str = ".") -> str:
    """The manager the repo *declares*, or ``""`` when it declares none."""
    pkg = _package_json(root)
    dev = pkg.get("devEngines")
    if isinstance(dev, dict):
        pm = dev.get("packageManager")
        if isinstance(pm, dict):
            name = str(pm.get("name") or "").strip().lower()
            if name in MANAGERS:
                return name
    field = str(pkg.get("packageManager") or "").strip().lower()
    if field:
        name = field.split("@", 1)[0].strip()
        if name in MANAGERS:
            return name
    return ""


def lockfile_manager(root: str = ".") -> str:
    """The manager implied by a lockfile in ``root``, or ``""``."""
    for name, manager in _LOCKFILES:
        if os.path.isfile(os.path.join(root, name)):
            return manager
    return ""


def package_manager(root: str = ".") -> str:
    """Resolve the manager for ``root``: declaration, then lockfile, then PATH."""
    declared = declared_manager(root)
    if declared:
        return declared
    locked = lockfile_manager(root)
    if locked:
        return locked
    for candidate in MANAGERS:
        if shutil.which(candidate):
            return candidate
    return "npm"


def runnable_manager(root: str = ".") -> str:
    """The resolved manager **iff it is actually executable**, else ``""``.

    ``run_argv`` always returns an argv; a caller that uses it to *detect*
    whether the repo has a usable node runner must gate on this instead, or it
    will stop falling through to pytest/cargo/go on a polyglot repo whose
    ``package.json`` exists but whose manager is not installed.
    """
    manager = package_manager(root)
    return manager if shutil.which(manager) else ""


def local_bin(root: str, tool: str) -> str:
    """Absolute path to the repo's own installed ``<tool>``, or ``""``."""
    path = os.path.join(root, "node_modules", ".bin", tool)
    return path if os.access(path, os.X_OK) else ""


def exec_argv(root: str, tool: str, *extra: str) -> list[str]:
    """argv that runs an installed TOOL (eslint, jest, vitest, stryker, playwright…)."""
    binary = local_bin(root, tool)
    if binary:
        return [binary, *extra]
    manager = package_manager(root)
    if shutil.which(manager):
        if manager == "bun":
            return [manager, "x", tool, *extra]
        return [manager, "exec", tool, *extra]
    return [tool, *extra]


def run_argv(root: str, script: str, *extra: str) -> list[str]:
    """argv that runs a ``package.json`` SCRIPT via the repo's own manager."""
    manager = package_manager(root)
    if manager == "npm" and extra:
        # npm needs the separator to forward args to the script; pnpm/yarn/bun
        # forward them directly. Without it npm swallows them as its own flags.
        return [manager, "run", script, "--", *extra]
    return [manager, "run", script, *extra]


def describe(root: str = ".") -> str:
    """One-line resolution summary, for a verifier's evidence log."""
    return (f"package manager: declared={declared_manager(root) or '-'} "
            f"lockfile={lockfile_manager(root) or '-'} resolved={package_manager(root)}")


# ── spawn-failure provenance (audit 2026-10-11) ──────────────────────────────
# A shell-out verifier that fails must say WHY, or the engine reads "the tool
# could not run" as "the code is wrong": one npm refusal on a pnpm repo
# (EBADDEVENGINES) cascaded into 10 failed nodes and a rollback of code no tool
# had checked. A verifier emits the return value as `failure_kind`; `toolchain`
# turns its verdict into an abstention (UNVERIFIED) instead of a refutation.
_SPAWN_FAILURES = (
    "command not found",                                    # sh
    "No such file or directory",                            # execve ENOENT
    "ENOENT",                                               # node spawn
    "EBADDEVENGINES",                                       # npm refuses the wrong manager
    "not recognized as an internal or external command",    # cmd.exe
    "could not determine executable to run",               # npx, no local install
)

# A TYPE-AWARE lint reads types through ``parserOptions.project``, a property of
# the TARGET repo's tsconfig. A touched file outside the project that option
# names — a new ``server/**`` tree the config never covered — makes eslint abort
# BEFORE it lints anything, exactly like a spawn that never started. Read as a
# code failure it refutes code nothing examined (the EBADDEVENGINES defect one
# layer up, 2026-11-04 audit `fix-eslint-project-paths`), so these markers join
# the abstention set. Verbatim from the tools: eslint 8/9's "does not include
# this file", the flat-config project service, and the typed-rule complaint.
_PROJECT_SCOPE_FAILURES = (
    "However, that TSConfig does not include this file",
    "was not found by the project service",
    "requires parserOptions.project",
    "parserOptions.projectService",
)


def project_scope_error(output: str) -> bool:
    """True when a type-aware lint refused to run because the repo's
    ``parserOptions.project`` does not cover the linted files.

    That is a CONFIGURATION fact about the target repo, not a finding about the
    change — no rule ever saw the file. Callers use it both to abstain
    (:func:`classify_spawn`) and to retry over a scoped project.
    """
    text = output or ""
    return any(needle in text for needle in _PROJECT_SCOPE_FAILURES)


def classify_spawn(argv, rc, output):  # noqa: ARG001 — argv is part of the contract
    """``"toolchain"`` when a shell-out never started its tool, else ``""``.

    A verifier emits this as ``failure_kind``: ``toolchain`` makes its verdict an
    abstention — the checks it would have made say nothing about the code — so a
    single bad runner call stops cascading into a rollback (audit 2026-10-11).
    ``""`` is the fail-closed default: the caller keeps today's behaviour, which
    for a failed shell-out means a plain refutation.

    LOGIC HAND-OFF: ``_SPAWN_FAILURES`` is a conservative seed. Which pattern (or
    rc) separates "the tool never started" from "the tool ran and rejected the
    input" is domain knowledge about the runners — refine it here. Every
    shell-out verifier calls this one function, so a fix here is a fix everywhere.
    """
    if rc in (126, 127):
        # 127 is the shell's own "command not found"; 126 is "found but not
        # executable" (wrong permissions, a directory, a corrupt shebang). Both
        # mean the tool never produced a verdict, which is the definition here.
        return "toolchain"
    # A negative rc is a tool killed by a signal before it finished: it never
    # reached a verdict on the code. m3b-activity-feed-backend-removal
    # (2026-10-15) had its type-aware eslint SIGTERMed mid-run (lint_rc -15);
    # labelled `code`, it bought an implementer revise round for code nothing
    # had rejected. As an abstention the verifier is simply re-run.
    if isinstance(rc, int) and rc < 0:
        return "toolchain"
    text = output or ""
    if project_scope_error(text):
        return "toolchain"
    for needle in _SPAWN_FAILURES:
        if needle in text:
            return "toolchain"
    return ""


# A test or typecheck SUITE log is not a bare spawn: a test that raises
# FileNotFoundError prints "No such file or directory" while the tool ran fine.
# Only the unambiguous "the tool never started" signals count for a suite, and only
# in the head of its log, before any test output.
_SUITE_SPAWN_FAILURES = (
    "command not found",
    "EBADDEVENGINES",
    "not recognized as an internal or external command",
    "could not determine executable to run",
)
_SUITE_HEAD_LINES = 20


def classify_suite_spawn(argv, rc, output):  # noqa: ARG001 — argv mirrors classify_spawn
    """``"toolchain"`` when a test/typecheck SUITE never started its tool, else ``""``.

    Stricter than :func:`classify_spawn`: only :data:`_SUITE_SPAWN_FAILURES` count,
    and only in the first :data:`_SUITE_HEAD_LINES` lines. ``""`` keeps today's
    verdict (fail-closed).

    The rc rules match :func:`classify_spawn` but stop short of 127: a suite
    REPORTS a missing binary as rc 1 and a missing *test file* as rc 4/5, so 127
    is still the shell saying the runner itself is not installed.
    """
    if rc in (126, 127):
        return "toolchain"
    if isinstance(rc, int) and rc < 0:
        return "toolchain"
    head = "\n".join((output or "").splitlines()[:_SUITE_HEAD_LINES])
    for needle in _SUITE_SPAWN_FAILURES:
        if needle in head:
            return "toolchain"
    return ""


_TAIL_CHARS = 16384


def run_logged(argv, evidence, *, cwd=None, env=None, shell=False, stream=None):
    """Run ARGV with its output appended to EVIDENCE; return ``(rc, tail)``.

    Verifiers send a spawn's output straight to their evidence file, which left
    them classifying on ``""`` — and the failures this contract exists for are
    exactly the ones whose only signal is that text. A manager refusing the
    wrong repo (``EBADDEVENGINES``), ``npx`` finding no local install
    (``could not determine executable to run``) and a shell's ``command not
    found`` all exit non-zero *after* running, so rc alone says "the tool
    rejected the code" when nothing judged it at all. The tail is the part of
    the evidence this call wrote, bounded to :data:`_TAIL_CHARS`.

    ``stream`` is the caller's own open handle on EVIDENCE. Pass it when the
    caller also writes to that file: the child must share the same descriptor,
    or the parent's buffered offset goes stale and its next write lands on top
    of the child's output. Omit it and this opens an append handle itself.

    A binary that does not exist raises ``FileNotFoundError`` instead of
    returning rc 127 — the same state, reported as ``(127, "command not
    found: …")`` so a caller needs one branch, not two.

    ``TimeoutExpired`` is deliberately NOT swallowed: whether a killed suite is
    an abstention or a refutation is the caller's call.
    """
    try:
        start = os.path.getsize(evidence)
    except OSError:
        start = 0

    def _spawn(target):
        return subprocess.run(argv, cwd=cwd, env=env, shell=shell,
                              stdout=target, stderr=subprocess.STDOUT).returncode

    try:
        if stream is not None:
            stream.flush()
            rc = _spawn(stream)
        else:
            with open(evidence, "ab") as fh:
                rc = _spawn(fh)
    except FileNotFoundError as exc:
        return 127, f"command not found: {exc}"
    except OSError as exc:  # e.g. PermissionError on a non-executable path
        return 127, f"{type(exc).__name__}: {exc}"
    try:
        with open(evidence, "rb") as fh:
            end = fh.seek(0, os.SEEK_END)
            fh.seek(max(start, end - _TAIL_CHARS))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        tail = ""
    return rc, tail


# ── ram-slot aware suite runner (2026-12-04) ─────────────────────────────────
# ram-sentinel (the macOS memory watchdog) admits jest through a slot gate and
# reports the outcome on the suite's captured output, never via the exit code:
# the usual command is a wrapper (`pnpm test`) that rewrites jest's 75/143 to 1,
# so an rc of 1 says nothing about whether a test ran. A DENIED run never
# started and a KILLED run grew past the memory cap, so neither is a verdict
# about the code — it must never refute a patch. `run_with_ram_slot` is a drop-in
# replacement for a bare ``subprocess.run(cmd, stdout=log)``: it scans the log for
# the markers, waits out a denial within a bounded budget, retries once with the
# suggested args after a memory kill, and reports ``slot_kind="infra"`` when it
# gives up. Callers emit that as ``failure_kind``; ``levels.ABSTAINING_KINDS``
# turns it into an abstention instead of a refutation.
_RAM_SLOT_HEAD_LINES = 200
_RAM_SLOT_TAIL_BYTES = 64 * 1024
_RAM_SLOT_MAX_ATTEMPTS = 50
_RAM_SLOT_WAIT_BUDGET_DEFAULT_S = 600.0
_RAM_SLOT_RETRY_RE = re.compile(r"^RAM_SLOT_RETRY_AFTER=(\d+)\s*$", re.MULTILINE)
_RAM_SLOT_TICKET_RE = re.compile(r"^RAM_SLOT_TICKET=(\S+)\s*$", re.MULTILINE)
_RAM_SLOT_KILLED_RE = re.compile(r"^RAM_SLOT_KILLED=overrun\s*$", re.MULTILINE)
_RAM_SLOT_SUGGESTED_RE = re.compile(r"^RAM_SLOT_SUGGESTED_ARGS=(.*)$", re.MULTILINE)


def _ram_slot_wait_budget():
    """Total wall budget for denial waits (default 600 s).

    Same parsing as ``_certify_budget()`` in the code-fix verifier: a malformed
    or non-positive value falls back to the default rather than raising, so a
    typo in the environment can never break a suite run.
    """
    raw = os.environ.get("MO_RAM_SLOT_WAIT_BUDGET_S", "").strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _RAM_SLOT_WAIT_BUDGET_DEFAULT_S
    return value if value > 0 else _RAM_SLOT_WAIT_BUDGET_DEFAULT_S


def _read_ram_slot_markers(path):
    """The actionable ram-slot markers in ``path``, or ``{}``.

    Scans the first :data:`_RAM_SLOT_HEAD_LINES` lines and the last
    :data:`_RAM_SLOT_TAIL_BYTES` bytes, matching line-anchored markers only. A
    mid-line imitation is noise, not a signal. Detection is marker-based on
    purpose: a wrapper can rewrite jest's exit code, never its output.
    """
    head_parts = []
    try:
        with open(path, "rb") as fh:
            for _ in range(_RAM_SLOT_HEAD_LINES):
                line = fh.readline()
                if not line:
                    break
                head_parts.append(line)
            fh.seek(0, os.SEEK_END)
            end = fh.tell()
            fh.seek(max(0, end - _RAM_SLOT_TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return {}
    head = b"".join(head_parts).decode("utf-8", "replace")
    text = head + "\n" + tail.decode("utf-8", "replace")

    if _RAM_SLOT_KILLED_RE.search(text):
        suggested = _RAM_SLOT_SUGGESTED_RE.search(text)
        return {
            "killed": True,
            "suggested_args": suggested.group(1).strip() if suggested else "",
        }
    retry = _RAM_SLOT_RETRY_RE.search(text)
    if retry:
        ticket = _RAM_SLOT_TICKET_RE.search(text)
        return {
            "retry_after": int(retry.group(1)),
            "ticket": ticket.group(1) if ticket else "",
        }
    return {}


def _init_ram_slot(slot, log):
    """Populate ``slot`` on the first marker seen; no marker ever leaves it ``{}``."""
    if not slot:
        slot.update({
            "waits": 0,
            "waited_s": 0.0,
            "killed": 0,
            "extra_args": None,
            "slot_kind": "",
            "events_path": log + ".ram-slot.jsonl",
        })
    return slot


def _append_ram_slot_event(path, event):
    """Append one JSON event line; bookkeeping must never break the suite run."""
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True) + "\n")
    except OSError:
        pass


def run_with_ram_slot(cmd, log, *, cwd=None, env=None, shell=True,
                      budget_s=None, sleep=time.sleep, clock=time.monotonic):
    """Run CMD into LOG, honouring ram-slot DENIED/KILLED markers. -> (rc, slot)

    Spawns exactly like the code-fix verifier's ``run_suite()`` — stdout+stderr
    into LOG opened ``"wb"`` — and never raises: an ``OSError`` on spawn returns
    ``rc == -1``, as ``_per_test_outcomes()`` does.

    With no marker ever seen, returns ``(rc, {})`` after exactly one attempt:
    byte-identical to a bare spawn, the compatibility guarantee for callers.

    A ``RAM_SLOT_RETRY_AFTER`` denial appends a ``denied`` event to
    ``LOG + ".ram-slot.jsonl"`` and sleeps, while the remaining budget allows.
    ``RAM_SLOT_KILLED=overrun`` appends a ``killed`` event and reruns once with
    ``RAM_SLOT_EXTRA_ARGS`` set to the suggested args (after any inherited
    value). A second kill, an over-budget denial, or the attempt cap reports
    ``slot_kind = "infra"`` — an abstention, not a refutation.

    ``budget_s`` defaults to ``MO_RAM_SLOT_WAIT_BUDGET_S`` (600.0 on a malformed
    or non-positive value). ``sleep``/``clock`` are injectable so tests never
    wait on the wall clock.
    """
    rc = -1
    slot = {}
    try:
        budget = _ram_slot_wait_budget() if budget_s is None else float(budget_s)
    except (TypeError, ValueError):
        budget = _RAM_SLOT_WAIT_BUDGET_DEFAULT_S
    start = clock()
    attempt_env = env

    try:
        for attempt in range(1, _RAM_SLOT_MAX_ATTEMPTS + 1):
            try:
                with open(log, "wb") as fh:
                    rc = subprocess.run(
                        cmd, shell=shell, cwd=cwd, env=attempt_env,
                        stdout=fh, stderr=subprocess.STDOUT,
                    ).returncode
            except OSError:
                return -1, slot

            markers = _read_ram_slot_markers(log)
            if not markers:
                return rc, slot

            _init_ram_slot(slot, log)

            if markers.get("killed"):
                slot["killed"] += 1
                suggested = markers.get("suggested_args") or ""
                _append_ram_slot_event(slot["events_path"], {
                    "ts": time.time(), "event": "killed", "rc": rc,
                    "suggested_args": suggested,
                })
                if slot["killed"] > 1:
                    slot["slot_kind"] = "infra"
                    return rc, slot
                # Copy: mutating the caller's env in place would leak the flag
                # into every later run in the same process.
                base = dict(env) if env is not None else dict(os.environ)
                inherited = str(base.get("RAM_SLOT_EXTRA_ARGS") or "").strip()
                merged = f"{inherited} {suggested}".strip() if inherited else suggested
                base["RAM_SLOT_EXTRA_ARGS"] = merged
                attempt_env = base
                slot["extra_args"] = merged
                continue

            retry_after = markers["retry_after"]
            ticket = markers.get("ticket") or ""
            _append_ram_slot_event(slot["events_path"], {
                "ts": time.time(), "event": "denied", "rc": rc,
                "retry_after_s": retry_after, "ticket": ticket,
            })
            remaining = budget - (clock() - start)
            if retry_after > remaining:
                # Do not sleep past the budget: report infra instead.
                slot["slot_kind"] = "infra"
                return rc, slot
            sys.stderr.write(
                f"[ram-slot] denied, waiting {retry_after}s (ticket {ticket})\n")
            slot["waits"] += 1
            slot["waited_s"] += retry_after
            sleep(retry_after)
            if attempt >= _RAM_SLOT_MAX_ATTEMPTS:
                slot["slot_kind"] = "infra"
                return rc, slot
    except Exception:  # noqa: BLE001 — hard contract: never raise at a verifier
        return (rc if isinstance(rc, int) else -1), slot

    return rc, slot
