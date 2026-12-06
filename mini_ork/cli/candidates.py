"""Run one kickoff N ways in isolated worktrees, then choose by execution.

``mini-ork run`` produces one candidate patch. This driver produces several:
the same code-fix kickoff is launched as N child runs, each in its own git
worktree and each pinned to a different implementer lane (the "barrel of
monkeys" idea -- mixing model families beats any single member). Once the
children finish, the driver builds the cross-candidate test matrix with
:mod:`mini_ork.verify.candidate_matrix` and ranks the runs with
:mod:`mini_ork.verify.select`.

Selection never lowers the publish bar: ``select.rank`` marks the field
``publish`` only when every required level of the winner is ``PROVEN``.
Applying the winner to the target is explicit (``--apply``) and refuses a
dirty target.

Usage::

    python -m mini_ork.cli.candidates <kickoff.md> --target REPO \\
        [--lanes L1,L2,...] [--n N] [--recipe code-fix] \\
        [--max-parallel P] [--apply] [--json] [--out-dir DIR]

Exit codes: ``0`` publish, ``3`` withhold, ``1`` none, ``2`` usage/refusal.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

from mini_ork.verify.candidate_matrix import build_from_run_dirs
from mini_ork.verify.select import load_candidate, rank

SCHEMA = "mini-ork.candidates/v1"
DEFAULT_LANES = ("minimax", "deepseek_flash", "opus")
DEFAULT_RECIPE = "code-fix"
DEFAULT_MAX_PARALLEL = 2

_EXIT_PUBLISH = 0
_EXIT_NONE = 1
_EXIT_USAGE = 2
_EXIT_WITHHOLD = 3
_EXIT_FOR_DECISION = {"publish": _EXIT_PUBLISH, "withhold": _EXIT_WITHHOLD, "none": _EXIT_NONE}

# How often the scheduler polls the running children before doing another
# round of launches. Small enough to keep the wall clock tight, large enough
# not to burn a core while a candidate run (minutes) is in flight.
_POLL_INTERVAL_S = 0.02


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _repo_root() -> str:
    """The engine repository containing this module (its ``bin/mini-ork``)."""

    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _resolve_home() -> str:
    """Resolve the one absolute ``MINI_ORK_HOME`` shared by driver and children.

    ``MINI_ORK_HOME`` when set is made absolute against the driver's cwd.
    Otherwise the home is ``<git toplevel of the driver's cwd, else the driver's
    cwd>/.mini-ork``: anchoring at the toplevel keeps a driver started from a
    subdirectory on the same home every child run resolves, and the absolute
    value stops a child running with ``cwd=<worktree>`` from re-deriving a home
    the driver never reads.
    """

    configured = os.environ.get("MINI_ORK_HOME")
    if configured:
        return os.path.abspath(configured)
    cwd = os.getcwd()
    proc = _git(["rev-parse", "--show-toplevel"], cwd)
    if proc.returncode == 0:
        toplevel = proc.stdout.strip()
        if toplevel:
            return os.path.join(toplevel, ".mini-ork")
    return os.path.join(os.path.abspath(cwd), ".mini-ork")


def _new_driver_id() -> str:
    """``cand-<UTC yyyymmddHHMMSS>-<4 hex>`` -- the run-local output identity."""

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"cand-{stamp}-{secrets.token_hex(2)}"


def _git(
    args: list[str],
    cwd: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", cwd, *args],
        capture_output=True,
        text=True,
        errors="replace",
        env=env,
    )


def _is_git_repo(path: str) -> bool:
    """Whether ``path`` is itself the root of a git work tree.

    Comparing the reported toplevel with ``path`` (rather than only asking
    ``--is-inside-work-tree``) refuses a plain directory that merely happens to
    live inside some unrelated repository.
    """

    if not os.path.isdir(path):
        return False
    proc = _git(["rev-parse", "--show-toplevel"], path)
    if proc.returncode != 0:
        return False
    toplevel = proc.stdout.strip()
    if not toplevel:
        return False
    return os.path.realpath(toplevel) == os.path.realpath(path)


def _head(path: str) -> str | None:
    proc = _git(["rev-parse", "HEAD"], path)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _is_dirty(path: str) -> bool:
    proc = _git(["status", "--porcelain"], path)
    return bool(proc.stdout.strip())


def _inside_target(path: str, target: str) -> bool:
    """Whether ``path`` lies inside ``target``'s working tree (or is it)."""

    target_real = os.path.realpath(target)
    path_real = os.path.realpath(path)
    try:
        return os.path.commonpath([target_real, path_real]) == target_real
    except ValueError:  # mixed absolute/relative, or different drives
        return False


# ---------------------------------------------------------------------------
# Worktrees
# ---------------------------------------------------------------------------


def _reclaim_worktree(target: str, path: str) -> None:
    """Drop whatever occupies ``path`` so a fresh detached worktree can go there.

    A previous driver run into the same ``--out-dir`` may have kept its winner's
    worktree; ``git worktree add`` refuses an existing path. Deregister it
    (ignoring the error when it is not a registered worktree) and remove leftover
    directories.
    """

    _git(["worktree", "remove", "--force", path], target)
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)


def _add_worktree(target: str, path: str, base: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _reclaim_worktree(target, path)
    proc = _git(["worktree", "add", "--detach", path, base], target)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git worktree add failed for {path}: {proc.stderr.strip() or proc.stdout.strip()}"
        )


def _registered_under(target: str, root: str) -> list[str]:
    """Registered worktree paths that live strictly under ``root``."""

    proc = _git(["worktree", "list", "--porcelain"], target)
    root_real = os.path.realpath(root)
    found: list[str] = []
    for line in proc.stdout.splitlines():
        if not line.startswith("worktree "):
            continue
        path = line[len("worktree ") :].strip()
        if not path:
            continue
        try:
            if os.path.commonpath([root_real, os.path.realpath(path)]) == root_real:
                found.append(path)
        except ValueError:
            continue
    return found


def _cleanup(target: str, out_dir: str, winner: str | None) -> None:
    """Remove every worktree under ``<out-dir>/wt`` except the winner's."""

    wt_dir = os.path.join(out_dir, "wt")
    keep = os.path.join(wt_dir, winner) if winner is not None else None
    keep_real = os.path.realpath(keep) if keep is not None else None

    for path in _registered_under(target, wt_dir):
        if keep_real is not None and os.path.realpath(path) == keep_real:
            continue
        _git(["worktree", "remove", "--force", path], target)

    if os.path.isdir(wt_dir):
        for name in os.listdir(wt_dir):
            path = os.path.join(wt_dir, name)
            if keep_real is not None and os.path.realpath(path) == keep_real:
                continue
            shutil.rmtree(path, ignore_errors=True)

    _git(["worktree", "prune"], target)


# ---------------------------------------------------------------------------
# Child launch
# ---------------------------------------------------------------------------


def _write_agents(path: str, lane: str) -> None:
    """Write the per-candidate agent registry the child run reads."""

    with open(path, "w", encoding="utf-8") as handle:
        handle.write(f"lanes:\n  implementer: {lane}\n")


def _child_env(worktree: str, run_id: str, agents_path: str, home: str) -> dict[str, str]:
    """The environment a candidate child run sees.

    Contribution variables are removed outright: a candidate must never be able
    to push or open a pull request, no matter what the operator's shell exports.
    ``MINI_ORK_HOME`` is the driver's one absolute home, so a child running in
    its worktree writes, and the driver later reads, the same run dir.
    ``MO_WORKSPACE_MODE=in-place`` beats an ambient worktree mode that would
    otherwise re-isolate the child and keep its edits out of this worktree.
    """

    env = {key: value for key, value in os.environ.items() if not key.startswith("MO_CONTRIBUTE")}
    env["MINI_ORK_HOME"] = home
    env["MO_TARGET_CWD"] = worktree
    env["MINI_ORK_RUN_ID"] = run_id
    env["MO_ROUTING_POLICY"] = "workflow_default"
    env["MINI_ORK_NONINTERACTIVE"] = "1"
    env["MINI_ORK_PROFILE_GATE"] = "0"
    env["MINI_ORK_AGENTS"] = agents_path
    env["MO_WORKSPACE_MODE"] = "in-place"
    return env


def _substitute(template: str, values: dict[str, str]) -> str:
    """Replace each ``{name}`` placeholder with its value (no ``str.format``).

    Plain textual substitution keeps braces unrelated to the five placeholders
    -- a quirky recipe name, a path with a brace -- from raising ``KeyError``.
    """

    text = template
    for name, value in values.items():
        text = text.replace("{" + name + "}", value)
    return text


def child_command(
    kickoff: str,
    recipe: str,
    env: dict[str, str],
    *,
    worktree: str | None = None,
    run_id: str | None = None,
    run_dir: str | None = None,
) -> list[str]:
    """Build the argv that launches one candidate child run.

    ``MO_CANDIDATES_RUN_CMD`` (when set) is a shell-free argv template that is
    split with :func:`shlex.split` FIRST, then ``{kickoff}``, ``{recipe}``,
    ``{worktree}``, ``{run_id}`` and ``{run_dir}`` are substituted in each
    token, so a substituted value is always exactly one argv element even when
    it contains a space. Otherwise the default is
    ``<engine>/bin/mini-ork run --placement local <recipe> --workspace in-place
    <kickoff>`` where the engine root is ``MINI_ORK_ENGINE_ROOT``, else
    ``MINI_ORK_ROOT``, else the repository containing this module.
    """

    template = env.get("MO_CANDIDATES_RUN_CMD") or ""
    if template.strip():
        values = {
            "kickoff": os.path.abspath(kickoff),
            "recipe": recipe,
            "worktree": worktree if worktree is not None else env.get("MO_TARGET_CWD", ""),
            "run_id": run_id if run_id is not None else env.get("MINI_ORK_RUN_ID", ""),
            "run_dir": run_dir if run_dir is not None else "",
        }
        return [_substitute(token, values) for token in shlex.split(template)]

    engine = env.get("MINI_ORK_ENGINE_ROOT") or env.get("MINI_ORK_ROOT") or _repo_root()
    return [
        os.path.join(engine, "bin", "mini-ork"),
        "run",
        "--placement",
        "local",
        recipe,
        "--workspace",
        "in-place",
        os.path.abspath(kickoff),
    ]


def _run_children(specs: list[dict], max_parallel: int) -> dict[str, int]:
    """Launch ``specs`` at most ``max_parallel`` at a time; return id -> rc.

    A launch that fails (missing interpreter, unreadable script) is recorded as
    ``127`` rather than aborting the driver: a child that could not start is
    still a candidate whose (empty) evidence the ranking can read.
    """

    limit = max(1, int(max_parallel))
    pending = list(specs)
    running: list[dict] = []
    results: dict[str, int] = {}

    while pending or running:
        while pending and len(running) < limit:
            spec = pending.pop(0)
            log = open(spec["log"], "w", encoding="utf-8")
            try:
                proc = subprocess.Popen(
                    spec["argv"],
                    cwd=spec["cwd"],
                    env=spec["env"],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            except OSError as exc:
                log.write(f"failed to launch candidate {spec['idx']}: {exc}\n")
                log.close()
                results[spec["idx"]] = 127
                continue
            running.append({"idx": spec["idx"], "proc": proc, "log": log})

        if running:
            time.sleep(_POLL_INTERVAL_S)
            for entry in list(running):
                code = entry["proc"].poll()
                if code is not None:
                    entry["log"].close()
                    results[entry["idx"]] = code
                    running.remove(entry)

    return results


# ---------------------------------------------------------------------------
# Apply the winner
# ---------------------------------------------------------------------------


def _excluded_from_apply(path: str) -> bool:
    """Whether an untracked path must stay out of the winner's applied patch.

    Child-run state (``.mini-ork/**``), bytecode (``__pycache__/**``, ``*.pyc``)
    are never source; a gitignored file is already dropped by
    ``--exclude-standard`` and is not in this list.
    """

    parts = path.split("/")
    if any(part == "__pycache__" for part in parts):
        return True
    if path.endswith(".pyc"):
        return True
    if path == ".mini-ork" or path.startswith(".mini-ork/"):
        return True
    return False


def _winner_patch(base: str, winner_wt: str) -> tuple[str, list[str]]:
    """The winner's tracked changes plus its real untracked source files.

    ``git add -N`` records intent-to-add so files the candidate created appear
    in ``git diff <base>``. It runs against a throwaway index seeded from
    ``base`` and pointed at by ``GIT_INDEX_FILE`` in a temp dir, never the
    winner worktree's real index: marking intent-to-add on the real index would
    mutate the candidate being inspected. Run state, bytecode and gitignored
    files are filtered from the untracked list only -- tracked paths keep
    whatever the candidate legitimately changed.
    """

    scratch = tempfile.mkdtemp(prefix="mini-ork-candidates-index-")
    try:
        env = {**os.environ, "GIT_INDEX_FILE": os.path.join(scratch, "index")}
        seeded = _git(["read-tree", base], winner_wt, env=env)
        if seeded.returncode != 0:
            raise RuntimeError(f"git read-tree failed: {seeded.stderr.strip()}")

        listing = _git(
            ["ls-files", "--others", "--exclude-standard", "-z"], winner_wt, env=env
        )
        if listing.returncode != 0:
            raise RuntimeError(f"git ls-files failed: {listing.stderr.strip()}")
        untracked = [
            path
            for path in listing.stdout.split("\0")
            if path and not _excluded_from_apply(path)
        ]
        if untracked:
            added = subprocess.run(
                [
                    "git",
                    "-C",
                    winner_wt,
                    "add",
                    "-N",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                ],
                input="\0".join(untracked) + "\0",
                capture_output=True,
                text=True,
                errors="replace",
                env=env,
            )
            if added.returncode != 0:
                raise RuntimeError(
                    f"git add -N failed: {added.stderr.strip() or added.stdout.strip()}"
                )

        diff = _git(["diff", "--binary", base], winner_wt, env=env)
        if diff.returncode != 0:
            raise RuntimeError(f"git diff failed: {diff.stderr.strip()}")
        names = _git(["diff", "--name-only", base], winner_wt, env=env)
        if names.returncode != 0:
            raise RuntimeError(f"git diff --name-only failed: {names.stderr.strip()}")
        applied = [line for line in names.stdout.splitlines() if line.strip()]
        return diff.stdout, applied
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _apply_winner(target: str, base: str, winner_wt: str) -> list[str]:
    """Apply the winner's change to ``target`` (working tree only, no commit).

    Returns the list of files the patch carried.
    """

    patch, applied = _winner_patch(base, winner_wt)
    if not patch.strip():
        return applied
    proc = subprocess.run(
        ["git", "-C", target, "apply", "--3way"],
        input=patch,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git apply --3way failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return applied


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini_ork.cli.candidates",
        description=(
            "Run one kickoff as N isolated code-fix child runs (one git worktree "
            "and one implementer lane each), build the cross-candidate test "
            "matrix, and rank the candidates execution-first. Exit 0 publish, "
            "3 withhold, 1 none, 2 usage/refusal."
        ),
    )
    parser.add_argument("kickoff", metavar="KICKOFF", help="the kickoff markdown file")
    parser.add_argument("--target", required=True, metavar="REPO", help="the target git repository")
    parser.add_argument(
        "--lanes",
        default=",".join(DEFAULT_LANES),
        metavar="L1,L2,...",
        help=f"comma-separated implementer lanes (default {','.join(DEFAULT_LANES)})",
    )
    parser.add_argument(
        "--n",
        type=int,
        default=None,
        metavar="N",
        help="number of candidates (default: number of lanes; lanes repeat round-robin)",
    )
    parser.add_argument(
        "--recipe",
        default=DEFAULT_RECIPE,
        metavar="RECIPE",
        help=f"recipe each child run executes (default {DEFAULT_RECIPE})",
    )
    parser.add_argument(
        "--max-parallel",
        type=int,
        default=DEFAULT_MAX_PARALLEL,
        metavar="P",
        help=f"maximum children running at once (default {DEFAULT_MAX_PARALLEL})",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="apply the winner to the target when the decision is publish and the target is clean",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="also print the selection document to stdout",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        metavar="DIR",
        help="driver output directory (default $MINI_ORK_HOME/candidates/<driver-id>)",
    )
    return parser


def _parse_lanes(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def _refuse(message: str) -> int:
    """Print a usage/refusal error and return the documented exit code."""

    print(f"mini_ork.cli.candidates: error: {message}", file=sys.stderr)
    return _EXIT_USAGE


def _write_selection(out_dir: str, document: dict) -> None:
    path = os.path.join(out_dir, "selection.json")
    payload = json.dumps(document, indent=2, allow_nan=False)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(payload + "\n")


def _child_doc(children: dict[str, dict], idx: str) -> dict:
    child = children[idx]
    return {
        "run_id": child["run_id"],
        "run_dir": child["run_dir"],
        "worktree": child["worktree"],
        "rc": child["rc"],
        "log": child["log"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    lanes = _parse_lanes(args.lanes)
    if not lanes:
        return _refuse("--lanes must name at least one lane")
    count = len(lanes) if args.n is None else args.n
    # The kickoff refuses `--n 1` because one candidate is plain `mini-ork run`.
    # That refusal targets the explicit flag: a caller who names a single lane
    # and omits --n gets the documented default (n = number of lanes = 1), which
    # is a degenerate but valid field -- the matrix and ranking still run, and
    # refusing it would make a one-lane invocation impossible to express.
    if args.n is not None and count < 2:
        return _refuse("--n must be at least 2; one candidate is plain `mini-ork run`")
    if args.max_parallel < 1:
        return _refuse("--max-parallel must be at least 1")

    kickoff = os.path.abspath(args.kickoff)
    if not os.path.isfile(kickoff):
        return _refuse(f"kickoff file not found: {args.kickoff}")

    target = os.path.abspath(args.target)
    if not _is_git_repo(target):
        return _refuse(f"--target is not a git repository: {args.target}")
    base = _head(target)
    if base is None:
        return _refuse(f"--target has no HEAD commit: {args.target}")

    home = _resolve_home()
    driver_id = _new_driver_id()
    out_dir = (
        os.path.abspath(args.out_dir)
        if args.out_dir
        else os.path.join(home, "candidates", driver_id)
    )
    # An out-dir inside the target would put the driver's own worktrees in the
    # target's working tree: it dirties the repo, blocks `--apply`, and can
    # leave run state behind. Refuse before any filesystem effect at all.
    if _inside_target(out_dir, target):
        return _refuse(
            f"--out-dir {args.out_dir or out_dir} would lie inside the target repo {target}"
        )

    use_template = bool((os.environ.get("MO_CANDIDATES_RUN_CMD") or "").strip())
    lanes_by_idx = {f"c{i}": lanes[i % len(lanes)] for i in range(count)}

    os.makedirs(out_dir, exist_ok=True)
    wt_dir = os.path.join(out_dir, "wt")
    os.makedirs(wt_dir, exist_ok=True)

    base_wt = os.path.join(wt_dir, "base")
    children: dict[str, dict] = {}
    specs: list[dict] = []
    try:
        _add_worktree(target, base_wt, base)
        for idx, lane in lanes_by_idx.items():
            worktree = os.path.join(wt_dir, idx)
            _add_worktree(target, worktree, base)
            agents_path = os.path.join(out_dir, f"agents-{idx}.yaml")
            _write_agents(agents_path, lane)
            run_id = f"{driver_id}-{idx}"
            run_dir = (
                os.path.join(out_dir, "runs", run_id)
                if use_template
                else os.path.join(home, "runs", run_id)
            )
            env = _child_env(worktree, run_id, agents_path, home)
            argv = child_command(
                kickoff,
                args.recipe,
                env,
                worktree=worktree,
                run_id=run_id,
                run_dir=run_dir,
            )
            log_path = os.path.join(out_dir, f"{idx}.log")
            children[idx] = {
                "run_id": run_id,
                "run_dir": run_dir,
                "worktree": worktree,
                "rc": None,
                "log": log_path,
            }
            specs.append({"idx": idx, "argv": argv, "cwd": worktree, "env": env, "log": log_path})
    except (RuntimeError, OSError) as exc:
        print(f"candidates: {exc}", file=sys.stderr)
        _cleanup(target, out_dir, None)
        return _EXIT_USAGE

    results = _run_children(specs, args.max_parallel)
    for idx in children:
        children[idx]["rc"] = results.get(idx)

    matrix_doc = None
    matrix_error = None
    try:
        matrix_doc = build_from_run_dirs(
            base_wt,
            {idx: (children[idx]["worktree"], children[idx]["run_dir"]) for idx in children},
        )
    except Exception as exc:  # a matrix failure must not kill the run
        matrix_doc = None
        matrix_error = f"{type(exc).__name__}: {exc}"

    rank_matrix = None
    if isinstance(matrix_doc, dict):
        rank_matrix = matrix_doc.get("matrix") or None

    candidates = [load_candidate(children[idx]["run_dir"], cid=idx) for idx in children]
    selection = rank(candidates, matrix=rank_matrix)

    document = {
        "schema": SCHEMA,
        "driver_id": driver_id,
        "kickoff": kickoff,
        "target": target,
        "base": base,
        "lanes": dict(lanes_by_idx),
        "children": {idx: _child_doc(children, idx) for idx in children},
        "matrix": matrix_doc,
        "matrix_error": matrix_error,
        "selection": selection,
        "applied": False,
        "applied_files": [],
    }
    _write_selection(out_dir, document)

    decision = selection["decision"]
    winner = selection["winner"]
    exit_code = _EXIT_FOR_DECISION.get(decision, _EXIT_USAGE)

    if args.apply and (decision != "publish" or winner is None):
        # `--apply` is only valid for a publish decision (kickoff step 9). Asking
        # to apply anything else is a refusal, not a plain withhold: selection.json
        # was already written above, so the ranking evidence is preserved.
        print(
            "mini_ork.cli.candidates: error: --apply requires a publish decision "
            f"(decision={decision})",
            file=sys.stderr,
        )
        exit_code = _EXIT_USAGE
    elif args.apply:
        if _is_dirty(target):
            exit_code = _EXIT_USAGE
        else:
            try:
                document["applied_files"] = _apply_winner(
                    target, base, children[winner]["worktree"]
                )
                document["applied"] = True
            except RuntimeError as exc:
                document["apply_error"] = str(exc)
                exit_code = _EXIT_USAGE
            _write_selection(out_dir, document)

    _cleanup(target, out_dir, winner)

    if args.as_json:
        print(json.dumps(document, indent=2, allow_nan=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
