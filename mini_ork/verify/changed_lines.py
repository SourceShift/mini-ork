"""Changed-line coverage: which patch lines ran, and which tests ran them.

mini-ork's ``target`` level is proven from per-test outcome overlap (the test
passes on the candidate and fails on the base). Nothing in that proof checks
that the test *executed* the lines the patch changed, so a test that fails on
the base for an unrelated reason can stand in as evidence. TDD-Bench scores a
reproduction test as fail-to-pass times coverage of the changed lines;
DeFlaker flags a failing test that executed no changed line as likely flaky.

This module is the instrument only. Given a repo, a base ref and pytest test
ids it reports which changed Python lines are executable statements, which of
them ran, and which tests ran them. It never reports a vacuous 100%:
``diff-cover`` returns 100% when no changed line has coverage data, and that is
exactly the trap this module exists to avoid. Every "could not measure" path is
``UNVERIFIED``, and a change holding no executable statement is
``NOT_APPLICABLE`` — neither is ever a pass with a ratio.

Standard library only at import time. ``coverage`` is used exclusively as a
subprocess in the target interpreter (``<python> -m coverage ...``); it is never
imported here. No network, no model.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCHEMA = "mini-ork.changed-lines/v1"
MEASURED, UNVERIFIED, NOT_APPLICABLE = "MEASURED", "UNVERIFIED", "NOT_APPLICABLE"
DEFAULT_TIMEOUT_S = 300.0

_GIT_TIMEOUT_S = 120
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_PARAM_SUFFIX_RE = re.compile(r"\[.*\]$")
_NO_MODULE_RE = re.compile(r"No module named '?([\w.]+)'?")


class ChangedLinesError(Exception):
    """A git invocation needed to derive the change surface failed."""


# ---------------------------------------------------------------------------
# change surface
# ---------------------------------------------------------------------------


def _git(repo: str, *args: str) -> str:
    """Run git in ``repo`` and return stdout; raise ChangedLinesError on failure."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ChangedLinesError("git %s failed: %s" % (" ".join(args), exc))
    if proc.returncode != 0:
        raise ChangedLinesError(
            "git %s exited %d: %s"
            % (" ".join(args), proc.returncode, (proc.stderr or "").strip())
        )
    return proc.stdout or ""


def _untracked_python_lines(repo: str) -> dict[str, list[int]]:
    """Every untracked ``.py`` file, mapped to all of its physical lines."""
    out = _git(repo, "ls-files", "--others", "--exclude-standard", "--", "*.py")
    found: dict[str, list[int]] = {}
    for raw in out.splitlines():
        rel = raw.strip()
        if not rel:
            continue
        try:
            text = Path(repo, rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        count = len(text.splitlines())
        if count:
            found[rel] = list(range(1, count + 1))
    return found


def changed_python_lines(repo: str, base: str) -> dict[str, list[int]]:
    """Changed Python lines of ``repo`` against ``base``, plus untracked files.

    Parses ``git diff -U0`` hunks: the added lines of a file are
    ``c .. c+d-1`` (``d`` defaults to 1; ``d == 0`` adds nothing). Deleted files
    (``+++ /dev/null``) contribute nothing. Every untracked ``.py`` file
    contributes all of its lines. Paths are repo-relative POSIX strings; lines
    are sorted and de-duplicated.
    """
    out = _git(
        repo,
        "diff",
        "-U0",
        "--no-color",
        "--no-renames",
        base,
        "--",
        "*.py",
    )
    changed: dict[str, set[int]] = {}
    current: str | None = None
    for line in out.splitlines():
        if line.startswith("+++ "):
            # ``+++ b/<path>``; ``+++ /dev/null`` marks a deleted file.
            target = line[4:].split("\t", 1)[0].strip()
            if target == "/dev/null":
                current = None
                continue
            if target.startswith("b/"):
                target = target[2:]
            current = target
            changed.setdefault(current, set())
            continue
        match = _HUNK_RE.match(line)
        if match is not None and current is not None:
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            if count > 0:
                changed[current].update(range(start, start + count))

    for rel, lines in _untracked_python_lines(repo).items():
        changed.setdefault(rel, set()).update(lines)

    return {
        path: sorted(lines)
        for path, lines in sorted(changed.items())
        if lines
    }


# ---------------------------------------------------------------------------
# report shaping (steps 6-8) — pure, so it is unit-testable off a canned payload
# ---------------------------------------------------------------------------


def _norm_path(path: str) -> str:
    """A coverage/diff path in repo-relative POSIX form, with no ``./`` prefix."""
    posix = str(path).replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    return posix


def _lookup_file(
    files: dict, index: dict[str, str], rel_path: str
) -> dict | None:
    """Find a coverage entry for ``rel_path``.

    Coverage may key files by an absolute path while the diff yields a
    repo-relative one (and vice versa), so an exact match is tried first, then
    a unique suffix match on ``/``-delimited path components.
    """
    direct = index.get(rel_path)
    if direct is not None:
        return files[direct]
    best: str | None = None
    for norm in index:
        if norm.endswith("/" + rel_path):
            if best is None or len(norm) < len(best):
                best = norm
    if best is not None:
        return files[index[best]]
    return None


def _final_component(test_id: str) -> str:
    """The test function name of a pytest id, with any ``[param]`` suffix gone."""
    component = test_id.rsplit("::", 1)[-1]
    return _PARAM_SUFFIX_RE.sub("", component)


def _shape(
    changed: dict[str, list[int]], cov_json: dict, test_ids: list[str]
) -> dict:
    """Classify each changed line from a coverage payload; map contexts to ids.

    A line in ``executed_lines`` is EXECUTED; a line in ``missing_lines`` is a
    statement that did NOT run; anything else (blank, comment, docstring
    continuation, file absent from the data) is not a statement and is excluded
    from the denominator. A test touches the change when its context appears on
    at least one executed changed line; a context is mapped back to a requested
    id when the id's final ``::`` component (minus any ``[param]`` suffix)
    equals the context's last dotted component, and is otherwise kept raw.
    """
    files = cov_json.get("files") or {}
    index: dict[str, str] = {}
    for key in files:
        index.setdefault(_norm_path(key), key)

    executed: dict[str, list[int]] = {}
    not_executed: dict[str, list[int]] = {}
    contexts_on_executed: set[str] = set()

    for rel_path in sorted(changed):
        data = _lookup_file(files, index, _norm_path(rel_path))
        if not data:
            continue
        executed_lines = {int(n) for n in data.get("executed_lines") or []}
        missing_lines = {int(n) for n in data.get("missing_lines") or []}
        contexts = data.get("contexts") or {}
        ran: list[int] = []
        missed: list[int] = []
        for line in sorted(set(changed[rel_path])):
            if line in executed_lines:
                ran.append(line)
                for context in contexts.get(str(line), []) or []:
                    if context:
                        contexts_on_executed.add(context)
            elif line in missing_lines:
                missed.append(line)
        if ran:
            executed[rel_path] = ran
        if missed:
            not_executed[rel_path] = missed

    id_index: dict[str, list[str]] = {}
    for test_id in test_ids:
        id_index.setdefault(_final_component(test_id), []).append(test_id)

    touching: set[str] = set()
    for context in contexts_on_executed:
        matches = id_index.get(context.split(".")[-1])
        if matches:
            touching.update(matches)
        else:
            # Unmapped contexts are kept under their raw name, never dropped.
            touching.add(context)

    statements_changed = sum(len(v) for v in executed.values()) + sum(
        len(v) for v in not_executed.values()
    )
    executed_changed = sum(len(v) for v in executed.values())
    return {
        "executed": executed,
        "not_executed": not_executed,
        "statements_changed": statements_changed,
        "executed_changed": executed_changed,
        "tests_touching_change": sorted(touching),
        "tests_not_touching_change": sorted(
            test_id for test_id in test_ids if test_id not in touching
        ),
    }


# ---------------------------------------------------------------------------
# measurement
# ---------------------------------------------------------------------------


def _report(
    status: str,
    reason: str,
    *,
    base: str,
    tool: dict,
    changed: dict[str, list[int]] | None = None,
    failure_kind: str | None = None,
    statements_changed: int | None = None,
    executed_changed: int | None = None,
    executed: dict[str, list[int]] | None = None,
    not_executed: dict[str, list[int]] | None = None,
    tests_touching_change: list[str] | None = None,
    tests_not_touching_change: list[str] | None = None,
) -> dict:
    """Build a report dict carrying every schema key, ``None`` where unmeasured."""
    ratio = None
    if status == MEASURED and statements_changed:
        ratio = round(executed_changed / statements_changed, 3)
    return {
        "schema": SCHEMA,
        "status": status,
        "reason": reason,
        "failure_kind": failure_kind,
        "base": base,
        "changed": changed or {},
        "statements_changed": statements_changed,
        "executed_changed": executed_changed,
        "coverage_ratio": ratio,
        "executed": executed or {},
        "not_executed": not_executed or {},
        "tests_touching_change": tests_touching_change or [],
        "tests_not_touching_change": tests_not_touching_change or [],
        "tool": tool,
    }


def _tool(python: str, coverage_version: str | None = None) -> dict:
    return {"python": python, "coverage": coverage_version}


def _probe(python: str, timeout_s: float) -> str | None:
    """Return a toolchain-failure reason, or ``None`` when coverage+pytest exist."""
    try:
        proc = subprocess.run(
            [python, "-c", "import coverage, pytest"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return "toolchain probe timed out"
    except OSError as exc:
        return "toolchain not available: %s" % exc
    if proc.returncode == 0:
        return None
    detail = (proc.stderr or proc.stdout or "").strip()
    match = _NO_MODULE_RE.search(detail)
    if match:
        return "toolchain missing module: %s" % match.group(1)
    return "toolchain probe exited %d: %s" % (
        proc.returncode,
        detail or "no output",
    )


def _write_rc(path: str, repo: str, data_file: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(
            "[run]\n"
            "source = %s\n"
            "dynamic_context = test_function\n"
            "data_file = %s\n" % (os.path.abspath(repo), data_file)
        )


def _load_json(path: str):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _run_measurement(
    repo: str, python: str, test_ids: list[str], rc: str, data_file: str, timeout_s: float
):
    """Run coverage+pytest, then coverage json. Returns ``(cov_json, reason)``."""
    env = dict(os.environ)
    env["COVERAGE_RCFILE"] = rc
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    run_cmd = [
        python,
        "-m",
        "coverage",
        "run",
        "--rcfile=" + rc,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        *test_ids,
    ]
    try:
        run = subprocess.run(
            run_cmd, cwd=repo, env=env, capture_output=True, text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError as exc:
        return None, "toolchain execution failed: %s" % exc
    # 0 = all passed, 1 = some failed. Both prove the tests EXECUTED; pass/fail
    # is not what this instrument measures. Anything else (notably 5, no tests
    # collected) means there is no execution evidence.
    if run.returncode not in (0, 1):
        return None, "pytest exited with code %d" % run.returncode

    cov_path = os.path.join(os.path.dirname(data_file), "cov.json")
    json_cmd = [
        python,
        "-m",
        "coverage",
        "json",
        "--rcfile=" + rc,
        "--show-contexts",
        "-o",
        cov_path,
    ]
    try:
        jrun = subprocess.run(
            json_cmd, cwd=repo, env=env, capture_output=True, text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return None, "timeout generating coverage json"
    except OSError as exc:
        return None, "toolchain execution failed: %s" % exc
    if jrun.returncode != 0:
        return None, "coverage json exited with code %d" % jrun.returncode
    cov_json = _load_json(cov_path)
    if not isinstance(cov_json, dict):
        return None, "coverage json missing or unparsable"
    return cov_json, ""


def measure(
    repo: str,
    base: str,
    test_ids: list[str],
    *,
    python: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Measure changed-line execution for ``test_ids`` in ``repo`` against ``base``.

    Returns the report dict described by :data:`SCHEMA`. Every path that cannot
    produce trustworthy data yields ``UNVERIFIED`` (never a ratio); a change with
    no executable statement yields ``NOT_APPLICABLE``.
    """
    python = python or sys.executable
    test_ids = list(test_ids or [])

    changed = changed_python_lines(repo, base)
    if not changed:
        return _report(
            NOT_APPLICABLE,
            "no Python line changed",
            base=base,
            changed=changed,
            tool=_tool(python),
        )
    if not test_ids:
        return _report(
            UNVERIFIED,
            "no test ids to measure",
            base=base,
            changed=changed,
            tool=_tool(python),
        )

    probe_reason = _probe(python, timeout_s)
    if probe_reason is not None:
        return _report(
            UNVERIFIED,
            probe_reason,
            base=base,
            changed=changed,
            failure_kind="toolchain",
            tool=_tool(python),
        )

    tmp = tempfile.mkdtemp(prefix="mini-ork-changed-lines-")
    try:
        rc = os.path.join(tmp, "coverage.rc")
        data_file = os.path.join(tmp, ".coverage")
        _write_rc(rc, repo, data_file)
        cov_json, reason = _run_measurement(
            repo, python, test_ids, rc, data_file, timeout_s
        )
        if cov_json is None:
            return _report(
                UNVERIFIED,
                reason,
                base=base,
                changed=changed,
                tool=_tool(python),
            )

        coverage_version = (cov_json.get("meta") or {}).get("version")
        tool = _tool(python, coverage_version)

        # The vacuity guard runs BEFORE shaping: a payload that recorded no
        # statements at all is "not measured", never a vacuous 100%.
        totals = cov_json.get("totals") or {}
        if int(totals.get("num_statements", 0) or 0) == 0:
            return _report(
                UNVERIFIED,
                "coverage recorded no statements",
                base=base,
                changed=changed,
                tool=tool,
            )

        shaped = _shape(changed, cov_json, test_ids)
        if shaped["statements_changed"] == 0:
            return _report(
                NOT_APPLICABLE,
                "no changed line is an executable statement",
                base=base,
                changed=changed,
                tool=tool,
                statements_changed=0,
                executed_changed=0,
                executed=shaped["executed"],
                not_executed=shaped["not_executed"],
                tests_touching_change=shaped["tests_touching_change"],
                tests_not_touching_change=shaped["tests_not_touching_change"],
            )
        return _report(
            MEASURED,
            "",
            base=base,
            changed=changed,
            tool=tool,
            statements_changed=shaped["statements_changed"],
            executed_changed=shaped["executed_changed"],
            executed=shaped["executed"],
            not_executed=shaped["not_executed"],
            tests_touching_change=shaped["tests_touching_change"],
            tests_not_touching_change=shaped["tests_not_touching_change"],
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mini_ork.verify.changed_lines",
        description=(
            "Report which changed Python lines executed and which pytest test "
            "ids ran them. Never reports a vacuous 100%."
        ),
    )
    parser.add_argument("--repo", required=True, metavar="DIR")
    parser.add_argument("--base", required=True, metavar="REF")
    parser.add_argument(
        "--test", action="append", dest="tests", metavar="ID",
        help="pytest node id to measure (repeatable)",
    )
    parser.add_argument(
        "--python", default=None, metavar="PY",
        help="interpreter that owns coverage+pytest (default: this interpreter)",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT_S, metavar="S",
    )
    parser.add_argument("--out", default=None, metavar="FILE")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = measure(
            args.repo,
            args.base,
            args.tests or [],
            python=args.python,
            timeout_s=args.timeout,
        )
    except ChangedLinesError as exc:
        sys.stderr.write("changed-lines: %s\n" % exc)
        return 2

    text = json.dumps(report)
    sys.stdout.write(text + "\n")
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text + "\n")
        except OSError as exc:
            sys.stderr.write("changed-lines: cannot write --out: %s\n" % exc)
            return 2

    return 3 if report["status"] == UNVERIFIED else 0


if __name__ == "__main__":
    sys.exit(main())
