"""Run every candidate's proving tests in every tree and record the matrix.

Selection among candidate patches is stronger when the *tests themselves* are
run across candidate trees: a test some candidates pass and others fail is
evidence, while a test everybody passes (or nobody runs) is not. This module
builds that evidence deterministically, with the standard library only and no
model:

* :func:`overlap_tests` reads the pytest ids a candidate run replayed
  (``replay.overlap`` in its ``verifier_test.json``);
* :func:`run_tests` runs pytest over the requested ids in one tree and maps
  each id to ``passed``/``failed``/``error``/``skipped``/``missing`` (plus
  ``invalid``, ``xfail`` and ``xpass``);
* :func:`build` runs the sorted union of every candidate's ids on the base tree
  and on every candidate tree, then reports the matrix plus the
  discriminating / distinguishability / base-failing / toxic statistics;
* :func:`build_from_run_dirs` is the convenience wrapper that reads each run
  directory's overlap first.

The ``matrix`` field is exactly the shape
``mini_ork.verify.select.rank(..., matrix=...)`` consumes:
``{test_id: {candidate_id: status}}``.

Candidate trees contain MODEL-WRITTEN code, so every pytest child is treated as
untrusted:

* its environment is :func:`mini_ork.verify.test_env.scrubbed_test_env` with
  every ``MO_*``/``MINI_ORK_*`` variable removed as well;
* an id whose file part is absolute, contains a ``..`` segment, or resolves
  (symlinks included) outside the tree is ``invalid`` and is never executed;
* statuses are read ONLY from pytest's JUnit XML (``junit_family=xunit1``),
  never from stdout, so a candidate test that prints ``PASSED other.py::t``
  cannot fabricate a status;
* ids are grouped per file, and a file whose run fails to collect is re-run one
  id at a time, so one uncollectible id cannot poison a whole tree's row.

Statuses are never fabricated as passes: a test pytest did not report is
``missing`` when pytest exits 4/5 (it never found the id) and ``error``
otherwise; a timeout or launch failure is ``error``; a readable artifact that
carries a file-level collection error is ``error``. An unreadable artifact is
``error`` too unless the exit was 4/5, where the honest reading is that pytest
never found the id.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

from mini_ork.verify.select import read_tolerant_json
from mini_ork.verify.test_env import scrubbed_test_env

SCHEMA = "mini-ork.candidate-matrix/v1"
DEFAULT_TIMEOUT_S = 300.0
STATUSES = (
    "passed",
    "failed",
    "error",
    "skipped",
    "missing",
    # Additive values (VF-K17b2): an id that escapes its tree is never run;
    # pytest's xfail/xpass markers are mapped instead of collapsing to
    # skipped/passed. Consumers read the status as an opaque string.
    "invalid",
    "xfail",
    "xpass",
)

# The JUnit artifact lives in a caller-owned temp directory outside the tree.
# ``-p no:cacheprovider`` keeps pytest from writing ``.pytest_cache`` inside
# the candidate tree; ``PYTHONDONTWRITEBYTECODE=1`` (set in the child env)
# keeps ``__pycache__`` out. ``junit_family=xunit1`` yields the ``file``
# attribute the id mapping relies on.
_PYTEST_BASE_ARGV = (
    "-m",
    "pytest",
    "-p",
    "no:cacheprovider",
    "-q",
    "-o",
    "junit_family=xunit1",
)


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
# Ids and their confinement to the tree
# ---------------------------------------------------------------------------


def _test_file(test_id: str) -> str:
    """The file portion of a pytest node id (``path.py::test_name`` -> path)."""

    return test_id.split("::", 1)[0]


def _split_id(test_id: str) -> tuple[str, tuple[str, ...], str]:
    """Split an id into ``(file, class segments, name)``.

    ``pkg/test_x.py::test_a`` -> ``("pkg/test_x.py", (), "test_a")`` and
    ``pkg/test_x.py::TestK::test_a`` -> ``("pkg/test_x.py", ("TestK",),
    "test_a")``. The parameter suffix is peeled off before ``::`` is split --
    pytest's own :func:`_pytest.nodes.mangle_test_address` does the same -- so
    a parameter that contains ``::`` (the real id
    ``test_k.py::TestK::test_m[a::b]``) cannot be mistaken for a class
    separator.
    """

    file_part, separator, remainder = test_id.partition("::")
    if not separator:
        return file_part, (), ""
    path_part, bracket, params = remainder.partition("[")
    names = path_part.split("::")
    if bracket:
        names[-1] = names[-1] + "[" + params
    if len(names) == 1:
        return file_part, (), names[0]
    return file_part, tuple(names[:-1]), names[-1]


def _id_confined_to_tree(tree: str, test_id: str) -> bool:
    """Whether ``test_id``'s file is a relative path that stays inside ``tree``.

    Rejects a file part whose first character is ``-`` (pytest would parse it
    as an option -- ``--basetemp=`` would delete and write outside the tree),
    an absolute file part, any ``..`` segment, and a path whose ``realpath``
    (so symlinks are resolved) lies outside the tree's ``realpath``.
    ``commonpath`` -- not a string prefix test -- is what keeps ``tree`` and
    ``tree-other`` from being confused.
    """

    file_part = _test_file(test_id)
    if not file_part:
        return False
    if file_part.startswith("-"):
        return False
    if os.path.isabs(file_part):
        return False
    if any(segment == ".." for segment in file_part.replace("\\", "/").split("/")):
        return False
    tree_real = os.path.realpath(os.fspath(tree))
    target_real = os.path.realpath(os.path.join(tree_real, file_part))
    try:
        return os.path.commonpath([tree_real, target_real]) == tree_real
    except ValueError:
        # Different drives / a mix of absolute and relative components on a
        # platform where ``commonpath`` refuses: cannot prove confinement.
        return False


def _file_exists(tree: str, test_id: str) -> bool:
    """Whether ``test_id``'s file exists in ``tree``.

    A test file that is absent from a tree must be kept out of the pytest
    command: pytest exits 4 and runs *nothing* when one argument names a
    missing file, which would turn an honest per-id ``missing`` into a costly
    round of single-id reruns that can only report ``missing`` again.
    """

    path = _test_file(test_id)
    if not path:
        return False
    return os.path.isfile(os.path.join(tree, path))


# ---------------------------------------------------------------------------
# The child environment
# ---------------------------------------------------------------------------


def _child_env() -> dict[str, str]:
    """The environment a candidate's test process may see.

    ``scrubbed_test_env`` already removes provider credentials and mini-ork
    state pointers; the blanket ``MO_*``/``MINI_ORK_*`` removal catches the
    knobs it deliberately preserves (``MINI_ORK_TEST_CMD``, ``MO_*``). The
    scrub is selective: ``PATH``/``HOME`` survive so the interpreter can run.
    """

    env = scrubbed_test_env()
    for key in list(env):
        if key.startswith("MO_") or key.startswith("MINI_ORK_"):
            del env[key]
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


# ---------------------------------------------------------------------------
# JUnit XML: the only source of statuses
# ---------------------------------------------------------------------------


def _read_cases(xml_path: str) -> list[ET.Element] | None:
    """Every ``<testcase>`` element in the JUnit artifact, or ``None``.

    ``None`` means the artifact is absent or unparseable -- distinct from an
    empty list, which is a readable run that reported nothing.
    """

    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError):
        return None
    return list(root.iter("testcase"))


def _module_dotted(file_part: str) -> str:
    """``tests/unit/test_x.py`` -> ``tests.unit.test_x`` (pytest's classname)."""

    normalized = file_part.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized.endswith(".py"):
        normalized = normalized[:-3]
    return normalized.replace("/", ".")


def _case_file_matches(case_file: str, id_file: str, tree: str) -> bool:
    """Whether a testcase's ``file`` attribute names the requested id's file.

    Both sides are normalized. The ``endswith`` fallback covers a pytest
    ``rootdir`` above the candidate tree, where the ``file`` attribute carries
    the rootdir-relative path while the id does not -- and a single pytest call
    only ever contains the ids of one file, so it cannot mis-attribute another
    file's testcase.
    """

    if not case_file:
        return False
    if os.path.isabs(case_file):
        try:
            case_file = os.path.relpath(
                os.path.realpath(case_file), os.path.realpath(os.fspath(tree))
            )
        except ValueError:
            return False
    cf = posixpath.normpath(case_file.replace("\\", "/"))
    idf = posixpath.normpath(id_file.replace("\\", "/"))
    if cf == idf:
        return True
    return cf.endswith("/" + idf) or idf.endswith("/" + cf)


def _classname_matches(classname: str, file_part: str, class_parts: tuple[str, ...]) -> bool:
    """Whether a testcase's ``classname`` belongs to the id's class/module.

    The ``classname.endswith`` arm handles a pytest ``rootdir`` above the tree
    (the id keeps the tree-relative path while the attribute is rootdir
    relative). The reverse arm handles a ``rootdir`` *below* the tree -- a
    nested ``pytest.ini`` -- where the attribute drops the id's leading path
    segments. It is safe because the caller has already matched the ``file``
    attribute, so a same-named test in another file cannot be attributed here.
    """

    module = _module_dotted(file_part)
    expected = module if not class_parts else module + "." + ".".join(class_parts)
    return (
        classname == expected
        or classname.endswith("." + expected)
        or expected.endswith("." + classname)
    )


def _case_status(case: ET.Element) -> str:
    """Map one ``<testcase>`` element to a status.

    ``<error>`` before ``<failure>`` because a teardown error is attached to a
    testcase that may also carry a failure.

    pytest 8.x (``junit_family=xunit1``) writes an expected failure as
    ``<skipped type="pytest.xfail">``; a *non-strict* XPASS as a bare
    ``<testcase>`` (so ``passed``); a *strict* XPASS as
    ``<failure message="[XPASS(strict)] ...">`` (so ``failed``). pytest never
    writes ``type="pytest.xpass"``, so the ``xpass`` arm only honours a marker
    another reporter might emit.
    """

    if case.find("error") is not None:
        return "error"
    if case.find("failure") is not None:
        return "failed"
    skipped = case.find("skipped")
    if skipped is not None:
        kind = (skipped.get("type") or "").strip()
        message = skipped.get("message") or ""
        if kind == "pytest.xfail" or kind.endswith(".xfail"):
            return "xfail"
        if (
            kind == "pytest.xpass"
            or kind.endswith(".xpass")
            or "xfail-marked test passes unexpectedly" in message
        ):
            return "xpass"
        return "skipped"
    return "passed"


def _match_case(cases: list[ET.Element], tree: str, test_id: str) -> ET.Element | None:
    """The testcase element for ``test_id``, or ``None`` when it is absent."""

    file_part, class_parts, name = _split_id(test_id)
    if not name:
        return None
    for case in cases:
        if case.get("name") != name:
            continue
        if not _case_file_matches(case.get("file") or "", file_part, tree):
            continue
        if not _classname_matches(case.get("classname") or "", file_part, class_parts):
            continue
        return case
    return None


def _file_had_collection_error(
    cases: list[ET.Element], tree: str, test_id: str
) -> bool:
    """Whether the XML carries a file-level collection error for the id's file."""

    file_part = _test_file(test_id)
    for case in cases:
        if case.find("error") is None:
            continue
        if _case_file_matches(case.get("file") or "", file_part, tree):
            return True
    return False


# ---------------------------------------------------------------------------
# Running pytest in one tree
# ---------------------------------------------------------------------------


def _invoke(
    executable: str,
    tree: str,
    test_ids: list[str],
    env: dict[str, str],
    timeout_s: float,
    xml_path: str,
) -> tuple[int | None, list[ET.Element] | None]:
    """Run pytest once; ``(code, cases)``.

    ``code is None`` marks a timeout or a launch failure (OSError): the caller
    can only report ``error``. ``cases is None`` marks an absent/unparseable
    JUnit artifact. ``--`` ends pytest's option parsing, so an id cannot be
    read as an option even if one somehow reached here (the confinement check
    also rejects a file part starting with ``-``).
    """

    argv = [executable, *_PYTEST_BASE_ARGV, f"--junitxml={xml_path}", "--", *test_ids]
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
    except (subprocess.TimeoutExpired, OSError):
        return None, None
    return completed.returncode, _read_cases(xml_path)


def _rerun_one(
    executable: str,
    tree: str,
    test_id: str,
    env: dict[str, str],
    timeout_s: float,
) -> str:
    """Measure one id in isolation after its file's grouped run failed.

    No testcase for the id means the id did not collect: exit 4/5 is
    ``missing`` (pytest never found it), while a file-level collection error or
    any other exit is ``error`` -- never a fabricated pass.
    """

    temporary = tempfile.mkdtemp(prefix="mini-ork-matrix-")
    try:
        xml_path = os.path.join(temporary, "r.xml")
        code, cases = _invoke(executable, tree, [test_id], env, timeout_s, xml_path)
        if code is None:
            return "error"
        if cases is not None:
            case = _match_case(cases, tree, test_id)
            if case is not None:
                return _case_status(case)
            if _file_had_collection_error(cases, tree, test_id):
                return "error"
        if code in (4, 5):
            return "missing"
        return "error"
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def _run_file(
    executable: str,
    tree: str,
    test_ids: list[str],
    env: dict[str, str],
    timeout_s: float,
) -> dict[str, str]:
    """Measure every requested id whose file lives in ``tree``.

    One pytest per file. A clean run (exit 0/1 with a readable JUnit artifact)
    supplies statuses for every id it reports; an id the artifact does not
    report, a missing/unparseable artifact, or an exit outside 0/1 falls back
    to a single-id rerun, so one bad id cannot poison the others. A timeout
    marks exactly this file's ids ``error`` and does not rerun (the budget is
    spent).
    """

    temporary = tempfile.mkdtemp(prefix="mini-ork-matrix-")
    try:
        xml_path = os.path.join(temporary, "r.xml")
        code, cases = _invoke(executable, tree, test_ids, env, timeout_s, xml_path)
        if code is None:
            return {test_id: "error" for test_id in test_ids}
        statuses: dict[str, str] = {}
        if cases is not None and code in (0, 1):
            for test_id in test_ids:
                case = _match_case(cases, tree, test_id)
                if case is not None:
                    statuses[test_id] = _case_status(case)
        for test_id in test_ids:
            if test_id not in statuses:
                statuses[test_id] = _rerun_one(executable, tree, test_id, env, timeout_s)
        return statuses
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def run_tests(
    tree: str,
    test_ids: list[str],
    *,
    python: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, str]:
    """Run ``test_ids`` in ``tree`` and return one status per requested id.

    An id whose file escapes ``tree`` is ``invalid`` and is never passed to
    pytest; an id whose file is absent is ``missing``. The rest are grouped by
    file, one pytest invocation per file, with statuses read only from each
    run's JUnit XML. A timeout or a launch failure yields ``error``; an
    unreadable artifact yields ``missing`` when pytest exited 4/5 (it never
    found the id) and ``error`` otherwise -- never ``passed``.

    ``python`` defaults to :data:`sys.executable`. Nothing is written inside
    ``tree``: the JUnit artifact lives in a ``tempfile.mkdtemp()`` directory
    outside it (removed on every path), pytest's cache is disabled, and
    bytecode writing is off.
    """

    requested = list(dict.fromkeys(test_ids))
    if not requested:
        return {}

    statuses: dict[str, str] = {}
    groups: dict[str, list[str]] = {}
    for test_id in requested:
        if not _id_confined_to_tree(tree, test_id):
            statuses[test_id] = "invalid"
        elif not _file_exists(tree, test_id):
            statuses[test_id] = "missing"
        else:
            groups.setdefault(os.path.normpath(_test_file(test_id)), []).append(test_id)

    if groups:
        executable = os.fspath(python) if python is not None else sys.executable
        env = _child_env()
        for file_part in sorted(groups):
            statuses.update(
                _run_file(executable, tree, groups[file_part], env, timeout_s)
            )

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
      /``invalid``/``xfail``/``xpass`` cell neither separates nor is separated
      against);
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
