"""Run every candidate's proving tests in every tree and record the matrix.

Selection among candidate patches is stronger when the *tests themselves* are
run across candidate trees: a test some candidates pass and others fail is
evidence, while a test everybody passes (or nobody runs) is not. This module
builds that evidence deterministically, with the standard library only and no
model:

* :func:`overlap_tests` reads the pytest ids a candidate run replayed
  (``replay.overlap`` in its ``verifier_test.json``);
* :func:`run_tests` runs one pytest process over the requested ids in one tree
  and maps each id to ``passed``/``failed``/``error``/``skipped``/``missing``;
* :func:`build` runs the sorted union of every candidate's ids on the base tree
  and on every candidate tree, then reports the matrix plus the
  discriminating / distinguishability / base-failing / toxic statistics;
* :func:`build_from_run_dirs` is the convenience wrapper that reads each run
  directory's overlap first.

The ``matrix`` field is exactly the shape
``mini_ork.verify.select.rank(..., matrix=...)`` consumes:
``{test_id: {candidate_id: status}}``.

Statuses are never fabricated as passes: a test pytest did not report is
``missing`` (its file may not exist in that tree), and a timeout or a pytest
exit code other than 0/1/5 marks every requested id ``error``.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from mini_ork.verify.select import read_tolerant_json

SCHEMA = "mini-ork.candidate-matrix/v1"
DEFAULT_TIMEOUT_S = 300.0
STATUSES = ("passed", "failed", "error", "skipped", "missing")

# One command per tree; ``-rA`` prints a short-summary line for every test so
# statuses can be recovered from the node id. ``-p no:cacheprovider`` and the
# caller's PYTHONDONTWRITEBYTECODE keep the tree read-only.
_PYTEST_ARGV = ("-m", "pytest", "-rA", "-p", "no:cacheprovider", "-q")
_TOKEN_STATUS = {
    "PASSED": "passed",
    "FAILED": "failed",
    "ERROR": "error",
    "SKIPPED": "skipped",
}
# pytest appends " - <reason>" to FAILED/ERROR short-summary lines.
_REASON_SEPARATOR = " - "


# ---------------------------------------------------------------------------
# Reading a candidate run directory
# ---------------------------------------------------------------------------


def overlap_tests(run_dir: str) -> list[str]:
    """The sorted, de-duplicated ``replay.overlap`` ids for one run directory.

    A missing or unreadable ``verifier_test.json``, or a document without a
    list under ``replay.overlap``, degrades to ``[]`` (tolerant parse via
    :func:`mini_ork.verify.select.read_tolerant_json`).
    """

    document = read_tolerant_json(os.path.join(os.fspath(run_dir), "verifier_test.json"))
    if not isinstance(document, dict):
        return []
    replay = document.get("replay")
    if not isinstance(replay, dict):
        return []
    overlap = replay.get("overlap")
    if not isinstance(overlap, list):
        return []
    return sorted({item for item in overlap if isinstance(item, str)})


# ---------------------------------------------------------------------------
# Running pytest in one tree
# ---------------------------------------------------------------------------


def _test_file(test_id: str) -> str:
    """The file portion of a pytest node id (``path.py::test_name`` -> path)."""

    return test_id.split("::", 1)[0]


def _file_exists(tree: str, test_id: str) -> bool:
    """Whether ``test_id``'s file exists in ``tree``.

    A test file that is absent from a tree must be kept out of the pytest
    command: pytest exits 4 and runs *nothing* when one argument names a
    missing file, which would turn an honest per-id ``missing`` into a run-wide
    ``error``.
    """

    path = _test_file(test_id)
    if not path:
        return False
    return os.path.isfile(os.path.join(tree, path))


def _parse_short_summary(text: str, requested: list[str]) -> dict[str, str]:
    """Map ``-rA`` short-summary lines onto the requested ids.

    The id after the status token is taken verbatim: a whitespace split would
    corrupt parametrised ids such as ``test_v[a b]``. ``FAILED``/``ERROR``
    lines carry a `` - <reason>`` suffix, so an id matches the line's remainder
    when it is exact or when the remainder starts with ``<id> - ``. The longest
    matching id wins when one requested id is a prefix of another.
    """

    wanted = set(requested)
    statuses: dict[str, str] = {}
    for raw in text.splitlines():
        token, separator, rest = raw.strip().partition(" ")
        status = _TOKEN_STATUS.get(token)
        if not separator or status is None:
            continue
        rest = rest.lstrip()
        if rest in wanted:
            statuses[rest] = status
            continue
        matches = [test_id for test_id in wanted if rest.startswith(test_id + _REASON_SEPARATOR)]
        if matches:
            statuses[max(matches, key=len)] = status
    return statuses


def run_tests(
    tree: str,
    test_ids: list[str],
    *,
    python: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, str]:
    """Run ``test_ids`` in ``tree`` and return one status per requested id.

    Ids whose file is absent from ``tree`` are not passed to pytest and come
    back ``missing``; the rest travel in a single invocation and a status is
    read from the ``-rA`` short summary. A timeout, an OS error launching
    pytest, or a pytest exit code outside 0/1/5 marks every requested id
    ``error`` -- never ``passed``.

    ``python`` defaults to :data:`sys.executable`. Nothing is written inside
    ``tree`` beyond pytest's own behaviour under ``-p no:cacheprovider`` and
    ``PYTHONDONTWRITEBYTECODE=1``.
    """

    requested = list(dict.fromkeys(test_ids))
    if not requested:
        return {}

    runnable = [test_id for test_id in requested if _file_exists(tree, test_id)]
    statuses = {test_id: "missing" for test_id in requested if test_id not in set(runnable)}
    if not runnable:
        return {test_id: statuses.get(test_id, "missing") for test_id in requested}

    executable = os.fspath(python) if python is not None else sys.executable
    argv = [executable, *_PYTEST_ARGV, *runnable]
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        completed = subprocess.run(
            argv,
            cwd=os.fspath(tree),
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return {test_id: "error" for test_id in requested}
    except OSError:
        return {test_id: "error" for test_id in requested}

    if completed.returncode not in (0, 1, 5):
        return {test_id: "error" for test_id in requested}

    reported = _parse_short_summary(completed.stdout, runnable)
    for test_id in runnable:
        statuses[test_id] = reported.get(test_id, "missing")
    return {test_id: statuses[test_id] for test_id in requested}


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def _normalize_origin(origin: dict) -> dict[str, list[str]]:
    """Sorted, de-duplicated candidate ids per test, in deterministic key order."""

    normalized: dict[str, list[str]] = {}
    for test_id in sorted(origin):
        candidates = origin[test_id]
        if isinstance(candidates, str) or not isinstance(candidates, (list, tuple, set)):
            normalized[test_id] = []
            continue
        normalized[test_id] = sorted({cid for cid in candidates if isinstance(cid, str)})
    return normalized


def _stats(base: dict[str, str], matrix: dict[str, dict[str, str]], origin: dict) -> dict:
    """Compute the matrix statistics from status dicts alone.

    * ``discriminating`` -- passed by >=1 candidate and failed by >=1 candidate
      (only ``passed``/``failed`` count, so an ``error``/``skipped``/``missing``
      cell neither separates nor is separated against);
    * ``distinguishability`` -- discriminating / tests, ``None`` with no tests;
    * ``base_failing`` -- the tests that fail on the base (fail-to-pass anchor);
    * ``toxic`` -- tests that PASS on the base but FAIL on every candidate that
      ran them (a candidate-run cell of ``missing`` means it did not run there);
    * ``origin`` -- normalized candidate contributions.
    """

    tests = sorted(matrix)
    discriminating: list[str] = []
    base_failing: list[str] = []
    toxic: list[str] = []
    for test_id in tests:
        row = matrix.get(test_id)
        if not isinstance(row, dict):
            row = {}
        passed = [cid for cid, status in row.items() if status == "passed"]
        failed = [cid for cid, status in row.items() if status == "failed"]
        if passed and failed:
            discriminating.append(test_id)
        if base.get(test_id) == "failed":
            base_failing.append(test_id)
        if base.get(test_id) == "passed":
            ran = [status for status in row.values() if status != "missing"]
            if ran and all(status == "failed" for status in ran):
                toxic.append(test_id)
    return {
        "discriminating": discriminating,
        "distinguishability": (len(discriminating) / len(tests)) if tests else None,
        "base_failing": base_failing,
        "toxic": toxic,
        "origin": _normalize_origin(origin),
    }


# ---------------------------------------------------------------------------
# Building the matrix
# ---------------------------------------------------------------------------


def build(
    base_tree: str,
    candidates: dict[str, tuple[str, list[str]]],
    *,
    python: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Run the union of every candidate's ids on the base and every candidate tree.

    ``candidates`` maps candidate id -> (tree path, its overlap test ids).
    Returns the ``mini-ork.candidate-matrix/v1`` document.
    """

    tests = sorted({test_id for _tree, test_ids in candidates.values() for test_id in test_ids})

    origin: dict[str, list[str]] = {}
    for cid in sorted(candidates):
        _tree, test_ids = candidates[cid]
        for test_id in sorted(set(test_ids)):
            origin.setdefault(test_id, []).append(cid)

    matrix: dict[str, dict[str, str]] = {}
    if tests:
        base_statuses = run_tests(base_tree, tests, python=python, timeout_s=timeout_s)
        base = {test_id: base_statuses.get(test_id, "missing") for test_id in tests}
        for cid in sorted(candidates):
            tree, _test_ids = candidates[cid]
            statuses = run_tests(tree, tests, python=python, timeout_s=timeout_s)
            for test_id in tests:
                matrix.setdefault(test_id, {})[cid] = statuses.get(test_id, "missing")
    else:
        base = {}

    stats = _stats(base, matrix, origin)
    return {
        "schema": SCHEMA,
        "tests": tests,
        "base": base,
        "matrix": matrix,
        "discriminating": stats["discriminating"],
        "distinguishability": stats["distinguishability"],
        "base_failing": stats["base_failing"],
        "toxic": stats["toxic"],
        "origin": stats["origin"],
    }


def build_from_run_dirs(
    base_tree: str,
    run_dirs: dict[str, tuple[str, str]],
    **kwargs,
) -> dict:
    """Like :func:`build`, but read each candidate's overlap from its run directory.

    ``run_dirs`` maps candidate id -> (tree path, run directory); ``kwargs`` are
    forwarded to :func:`build` (``python``, ``timeout_s``).
    """

    candidates = {
        cid: (tree, overlap_tests(run_dir))
        for cid, (tree, run_dir) in run_dirs.items()
    }
    return build(base_tree, candidates, **kwargs)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_candidate_arg(value: str) -> tuple[str, str, str]:
    """Parse ``ID=TREE:RUN_DIR`` into ``(id, tree, run_dir)``; raise on bad shape."""

    cid, separator, remainder = value.partition("=")
    if not separator or not cid or not remainder:
        raise ValueError(f"--candidate must be ID=TREE:RUN_DIR, got {value!r}")
    tree, separator, run_dir = remainder.rpartition(":")
    if not separator or not tree or not run_dir:
        raise ValueError(f"--candidate must be ID=TREE:RUN_DIR, got {value!r}")
    return cid, tree, run_dir


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m mini_ork.verify.candidate_matrix``."""

    parser = argparse.ArgumentParser(
        prog="mini_ork.verify.candidate_matrix",
        description=(
            "Run the union of every candidate's proving pytest ids on the base "
            "tree and on every candidate tree, then print the selection matrix "
            "and its distinguishability statistics."
        ),
    )
    parser.add_argument("--base", required=True, metavar="TREE", help="the base tree")
    parser.add_argument(
        "--candidate",
        action="append",
        required=True,
        metavar="ID=TREE:RUN_DIR",
        help="a candidate id, its tree, and its run directory (repeat per candidate)",
    )
    parser.add_argument("--python", default=None, metavar="PY", help="python executable for pytest")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        metavar="S",
        help=f"per-tree pytest timeout in seconds (default {DEFAULT_TIMEOUT_S})",
    )
    parser.add_argument("--out", default=None, metavar="FILE", help="also write the document to FILE")
    args = parser.parse_args(argv)

    run_dirs: dict[str, tuple[str, str]] = {}
    for value in args.candidate:
        try:
            cid, tree, run_dir = _parse_candidate_arg(value)
        except ValueError as exc:
            parser.error(str(exc))
        if cid in run_dirs:
            parser.error(f"duplicate candidate id {cid!r}")
        run_dirs[cid] = (tree, run_dir)

    document = build_from_run_dirs(
        args.base, run_dirs, python=args.python, timeout_s=args.timeout
    )
    payload = json.dumps(document, indent=2, allow_nan=False)
    print(payload)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
        except OSError as exc:
            parser.error(f"cannot write --out file {args.out}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
