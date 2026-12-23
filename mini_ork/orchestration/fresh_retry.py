"""Retry from a clean tree, or on top of the failed attempt? Measure it.

A revise round normally continues: the implementer keeps its conversation and
its failed edits, and fixes the findings on top of them. Published results
disagree on whether that helps, so ``MO_REVISE_FRESH_TREE=on`` splits runs into
two arms by run id and records which arm each one was in:

- ``continue`` — today's behaviour, unchanged.
- ``fresh`` — the failed attempt is saved, the files it touched go back to how
  they were before it, and the implementer starts a new conversation with the
  full context plus the findings.

Default off. ``mini-ork metrics revise`` compares the arms.

"Before it" is a snapshot of the working tree taken right before the first
implementer dispatch, not ``HEAD``: work that was already there (acceptance
tests an earlier node wrote, uncommitted edits) must survive. Nothing is lost
either way: the failed attempt is kept under ``refs/mini-ork/retry/<run>/`` and
as ``revise/round-<n>/discarded.patch``.

A run that cannot be reset is recorded as not eligible, in both arms, so the
comparison is between runs that could have gone either way.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from mini_ork.context import context_env

BEFORE_FILE = "before-implementer.json"
RECORD_FILE = "revise-fresh-tree.json"

# The run's own state lives here in many targets. Putting it back would undo the
# run record itself, so no snapshot ever includes it.
_NEVER = b".mini-ork/"
_IDENTITY = {"GIT_AUTHOR_NAME": "mini-ork", "GIT_AUTHOR_EMAIL": "mini-ork@localhost",
             "GIT_COMMITTER_NAME": "mini-ork", "GIT_COMMITTER_EMAIL": "mini-ork@localhost"}


class TreeDamaged(Exception):
    """A reset failed and could not be undone: the working tree is neither the
    failed attempt nor the tree before it, so no attempt may build on it."""


def arm(run_id: str) -> str:
    """``off`` (default), ``fresh`` or ``continue``; fixed for a run id."""
    if context_env("MO_REVISE_FRESH_TREE", "off").strip().lower() not in ("on", "1", "true"):
        return "off"
    try:
        holdout = min(max(float(context_env("MO_REVISE_FRESH_TREE_HOLDOUT", "0.5")), 0.0), 1.0)
    except ValueError:
        holdout = 0.5
    digest = hashlib.sha1(f"fresh-tree:{run_id}".encode("utf-8")).hexdigest()[:8]
    return "continue" if int(digest, 16) / 0x100000000 < holdout else "fresh"


def _git(target: str, *args: str, index: str = "", stdin: bytes | None = None) -> bytes:
    env = {**os.environ, **_IDENTITY}
    if index:
        env["GIT_INDEX_FILE"] = index
    return subprocess.run(["git", "-C", target, *args], env=env, input=stdin,
                          capture_output=True, check=True).stdout


def _snapshot(target: str, index: str) -> str:
    """Tree id of the working tree, untracked files included. A scratch index
    keeps the real one, HEAD and every ref untouched. Ignored files, nested
    repositories and mini-ork's own state are left out."""
    root = os.fsencode(target)

    def feed(names: list[bytes], *flags: str) -> None:
        if names:
            _git(target, "update-index", *flags, "-z", "--stdin", index=index,
                 stdin=b"\0".join(names) + b"\0")

    try:
        _git(target, "read-tree", "HEAD", index=index)
        # Listed and filtered here because `git add` refuses an exclude pattern
        # for a folder that is also ignored.
        tracked = [row.split(b"\t", 1) for row in
                   _git(target, "ls-files", "-s", "-z", index=index).split(b"\0") if row]
        names = [name for meta, name in tracked if not meta.startswith(b"160000")]
        names += _git(target, "ls-files", "-z", "--others", "--exclude-standard",
                      index=index).split(b"\0")
        names = [n for n in names
                 if n and not n.endswith(b"/") and not n.startswith(_NEVER)]
        # A tracked file that is a folder now: git wants it dropped by name.
        folders = {n for n in names if os.path.isdir(os.path.join(root, n))
                   and not os.path.islink(os.path.join(root, n))}
        feed(sorted(folders), "--force-remove")
        feed([n for n in names if n not in folders], "--add", "--remove", "--replace")
        return _git(target, "write-tree", index=index).decode().strip()
    finally:
        if os.path.exists(index):
            os.remove(index)


def _staged(target: str) -> str:
    return hashlib.sha1(_git(target, "ls-files", "-s")).hexdigest()


def remember(target: str, run_dir: str, run_id: str) -> None:
    """Record the tree before the run's first implementer attempt, once.

    Never raises: without the record the run is not eligible and continues as
    it does today.
    """
    path = os.path.join(run_dir, BEFORE_FILE) if run_dir else ""
    if not path or arm(run_id) == "off" or os.path.exists(path):
        return
    try:
        target = _git(target, "rev-parse", "--show-toplevel").decode().strip()
        before = {"target": target,
                  "head": _git(target, "rev-parse", "HEAD").decode().strip(),
                  "tree": _snapshot(target, os.path.abspath(path + ".index")),
                  "staged": _staged(target),
                  "staged_tree": _git(target, "write-tree").decode().strip()}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(before, fh)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"  [warn] fresh-retry: no snapshot before the first attempt: {exc}",
              file=sys.stderr)


def forget(run_dir: str) -> None:
    """Drop the snapshot: a node before the implementer is about to run again,
    so putting the old tree back would undo its new work. The run is not
    eligible from here on, because the next implementer attempt would be
    recorded on top of the failed one."""
    path = os.path.join(run_dir, BEFORE_FILE) if run_dir else ""
    if not path or not os.path.exists(path):
        return
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"unusable": "an earlier node was sent back after the first attempt"}, fh)


def _write_tree_over(target: str, have: str, want: str, index: str) -> None:
    """Make the working files that differ between two snapshots match ``want``."""
    raw = _git(target, "diff", "--name-status", "--no-renames", "-z", have, want)
    parts = [p for p in raw.split(b"\0") if p]
    changes = list(zip(parts[0::2], parts[1::2]))
    for status, name in changes:
        # A path that turns from a file into a folder must be gone first.
        if status in (b"D", b"T"):
            path = os.path.join(os.fsencode(target), name)
            if os.path.lexists(path) and not (os.path.isdir(path) and not os.path.islink(path)):
                os.remove(path)
            # As git does: an empty folder left behind would still be importable.
            parent = os.path.dirname(name)
            while parent and not os.listdir(os.path.join(os.fsencode(target), parent)):
                os.rmdir(os.path.join(os.fsencode(target), parent))
                parent = os.path.dirname(parent)
    write = [name for status, name in changes if status != b"D"]
    if not write:
        return
    try:
        _git(target, "read-tree", want, index=index)
        _git(target, "checkout-index", "-f", "-z", "--stdin", index=index,
             stdin=b"\0".join(write) + b"\0")
    finally:
        if os.path.exists(index):
            os.remove(index)


def _not_eligible(before: dict | None, alone: bool) -> str:
    if not alone:
        return "another node beside the implementer may write to the tree"
    if context_env("MO_PLACEMENT", "").strip().lower() == "remote":
        return "the tree is on a remote node"
    if (context_env("MINI_ORK_RECOVERY_CLOSURE").strip()
            or context_env("MINI_ORK_RECOVERY_FROM").strip()):
        return "a recovered run: the tree may hold edits made since the first attempt"
    if not before:
        return "no snapshot before the first attempt"
    if before.get("unusable"):
        return str(before["unusable"])
    if _git(before["target"], "rev-parse", "HEAD").decode().strip() != before["head"]:
        return "commits were made since the first attempt"
    return ""


def _record(run_dir: str, entry: dict) -> None:
    path = os.path.join(run_dir, RECORD_FILE)
    entries = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            entries = json.load(fh)
        if not isinstance(entries, list):
            raise ValueError(f"{RECORD_FILE} is not a list")
    entries.append(entry)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(entries, fh)


def start_round(run_dir: str, run_id: str, round_no: int, *,
                node: str = "", alone: bool = True) -> bool:
    """Prepare a revise round. True when the tree was put back for a fresh start.

    ``alone`` says that every other node runs strictly before or after ``node``,
    so putting the tree back cannot undo work that nothing would redo.

    Any problem means False with the failed attempt still in place, which is
    exactly the round that runs today. The one exception is a reset that failed
    and could not be undone: ``TreeDamaged``, and the round must not run.
    """
    which = arm(run_id)
    if which == "off" or not run_dir:
        return False
    entry = {"arm": which, "node": node, "round": round_no, "eligible": False,
             "reset": False, "why": ""}
    damaged = None
    try:
        before = None
        path = os.path.join(run_dir, BEFORE_FILE)
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                before = json.load(fh)
            if not isinstance(before, dict):
                raise ValueError(f"{BEFORE_FILE} is not an object")
        entry["why"] = _not_eligible(before, alone)
        if not entry["why"]:
            entry["eligible"] = True
            if which == "fresh":
                entry["saved"] = _reset(before, run_dir, run_id, round_no)
                entry["reset"] = True
    except TreeDamaged as exc:
        damaged, entry["why"] = exc, str(exc)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError,
            subprocess.CalledProcessError) as exc:
        entry["why"] = f"{type(exc).__name__}: {exc}"[:300]
        print(f"  [warn] fresh-retry: round {round_no} continues on the failed "
              f"attempt: {entry['why']}", file=sys.stderr)
    try:
        _record(run_dir, entry)
    except (OSError, ValueError) as exc:
        print(f"  [warn] fresh-retry: arm not recorded: {exc}", file=sys.stderr)
    if damaged:
        raise damaged
    return entry["reset"]


def _reset(before: dict, run_dir: str, run_id: str, round_no: int) -> str:
    """Save the failed attempt, put the tree back, and prove it is back."""
    target, staged, staged_tree = before["target"], before["staged"], before["staged_tree"]
    scratch = os.path.abspath(os.path.join(run_dir, ".fresh-retry.index"))
    round_dir = os.path.join(run_dir, "revise", f"round-{round_no}")
    os.makedirs(round_dir, exist_ok=True)

    failed = _snapshot(target, scratch)
    commit = _git(target, "commit-tree", failed, "-p", before["head"], "-m",
                  f"mini-ork: attempt discarded before round {round_no} of {run_id}"
                  ).decode().strip()
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "-", run_id) or "run"
    ref = f"refs/mini-ork/retry/{safe_id}/round-{round_no}"
    _git(target, "update-ref", ref, commit)
    with open(os.path.join(round_dir, "discarded.patch"), "wb") as fh:
        fh.write(_git(target, "diff", "--binary", before["tree"], failed))

    summary = os.path.join(run_dir, "implementer-summary.json")
    kept = os.path.join(round_dir, "implementer-summary.json")
    has_summary = os.path.isfile(summary)
    if has_summary:
        shutil.copy2(summary, kept)

    try:
        _write_tree_over(target, failed, before["tree"], scratch)
        if _snapshot(target, scratch) != before["tree"]:
            raise RuntimeError("a second snapshot differs")
        if has_summary:
            # It lists files that are gone now; the next attempt writes its own.
            os.remove(summary)
        # Last: git replaces the index in one step, so nothing can fail after it.
        if _staged(target) != staged:
            _git(target, "read-tree", staged_tree)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        # Half a reset is worse than none: the implementer would be told to
        # build on work that is partly gone.
        try:
            _write_tree_over(target, _snapshot(target, scratch), failed, scratch)
            if has_summary:
                shutil.copy2(kept, summary)
        except (OSError, subprocess.CalledProcessError) as worse:
            raise TreeDamaged(
                f"the reset failed ({exc}) and so did undoing it ({worse}); the "
                f"rejected attempt is saved as {ref} in {target}") from worse
        raise RuntimeError(f"the tree did not come back ({exc}); kept the failed attempt") from exc
    return ref
