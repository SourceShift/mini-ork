#!/usr/bin/env python3
"""framework-edit blind spec-tests verifier.

Runs the spec tests authored from the kickoff and refuses to certify a suite the
implementer rewrote. The full input/output contract is in the comment header
below; the isolation knob it documents is ``MO_SPEC_TESTS_JOINT=1``, which
restores the single joint pytest process (by default two or more spec files each
run in their own process).
"""
# verifiers/spec-tests.py — run the blind spec tests authored from the kickoff.
#
# A framework-edit run passes today when the implementer's OWN tests pass, and
# those tests encode the implementer's interpretation of the kickoff rather than
# the kickoff itself (SDE-1 pass 1 invented its own failure taxonomy; SDE-3a
# pass 1 asserted a parked run was stranded). `spec_test_author` closes that gap
# by writing pytest files from the kickoff ALONE, before any implementation
# exists, on a different model lane than the implementer. This verifier is what
# makes those tests count: it runs them against the change and refuses to
# certify a suite the implementer rewrote.
#
# Inputs (via env):
#   MINI_ORK_RUN_DIR  — run directory set by the native execute runtime; the
#                       spec tests live in <run_dir>/spec-tests
#   MO_TARGET_CWD     — the run's TARGET repo/worktree (the repo under test);
#                       the pytest working directory AND the child's PYTHONPATH,
#                       so `import mini_ork...` resolves to the change under test
#                       (in-process and in any subprocess a spec test spawns).
#                       Falls back to MINI_ORK_ROOT, then cwd.
#   MINI_ORK_DB       — state.db (falls back to $MINI_ORK_HOME/state.db);
#   MINI_ORK_RUN_ID   — used to read the spec_test_author node_end from
#                       run_events, the timestamp the tamper check compares to
#   MO_SPEC_TESTS_TIMEOUT_S — pytest timeout (default 900; a present-but-malformed
#                       value fails closed, like kickoff-contract's measure knob)
#   MO_SPEC_TESTS_JOINT — set to `1` to restore the pre-isolation behaviour: one
#                       pytest process over the whole spec directory. By default
#                       two or more spec files each run in their OWN process, so
#                       one file's import-time `sys.modules` / `sys.path` surgery
#                       cannot corrupt another file's module bindings. The
#                       per-process outputs are merged into the single text shape
#                       the parsers below already read. A single spec file always
#                       runs in one process over the directory (byte-identical to
#                       the joint invocation).
#
# A spec test runs under a scrubbed env (`mini_ork.verify.test_env.
# scrubbed_test_env`, exactly as kickoff-contract.py does): provider credentials
# and mini-ork state pointers never reach the suite, so a spec test cannot
# charge the operator or corrupt its own result with a network call.
#
# The suite is also isolated from pytest config it did not author: the run dir
# lives under the operator's checkout (`<checkout>/.mini-ork/runs/<id>`), whose
# pyproject `pythonpath = ["."]` would otherwise put THAT checkout's `mini_ork`
# ahead of the target's and test the old code. `-c os.devnull --rootdir
# <spec dir> --confcutdir <spec dir>` drops ancestor ini files and conftests.
#
# Gating (spec §4): the tests are blind ONLY if nobody rewrote them. Any file in
# the spec dir (a `conftest.py` can rewrite reports as surely as a test can be
# edited) whose mtime is later than the author node's node_end `created_at`
# fails the run, naming the files — an implementer "fixing" a failing clause by
# editing the test must not pass. Deletion leaves no mtime, so the author's
# captured reply ends with a `Spec tests written:` manifest (written before its
# node_end, and fenced the same way): a listed file that is gone fails the run
# too, rather than shrinking the suite to "no spec tests authored".
#
# A test function without a `Kickoff:` docstring is deselected and reported,
# NEVER run (hard constraint c:0): the deselect targets come from a `pytest
# --collect-only` preflight (pytest's own nodeids, so an item the AST walk below
# missed is refused too) and the run is checked afterwards against the `-rA`
# summary, so an unmarked test that ran anyway fails the verifier instead of
# passing.
#
# Output: JSON to stdout — and the identical blob in `verifier_spec-tests.json`,
# `verifier-spec-tests.log` and `verifier-spec-tests.checks.tsv` in the run dir.
# Exit 0 on pass, 1 on fail. This verifier never writes `verdict.json`; the run's
# verdict belongs to the verifier nodes that own it.

from __future__ import annotations

import ast
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime

# mini-ork's verifiers are standalone scripts. The executor exports PYTHONPATH,
# but walk up to the engine root anyway so a hand-run or a caller that forgets it
# still imports `mini_ork.verify.test_env` for the scrubbed child env.
_engine = os.path.dirname(os.path.realpath(__file__))
while not os.path.isdir(os.path.join(_engine, "mini_ork")) and _engine != os.path.dirname(_engine):
    _engine = os.path.dirname(_engine)
if _engine not in sys.path:
    sys.path.insert(0, _engine)

NAME = "spec-tests"
JSON_NAME = f"verifier_{NAME}.json"
EVIDENCE_NAME = f"verifier-{NAME}.log"
CHECKS_TSV_NAME = f"verifier-{NAME}.checks.tsv"

SPEC_DIR_NAME = "spec-tests"
AUTHOR_NODE = "spec_test_author"
DOCSTRING_MARKER = "Kickoff:"
DEFAULT_TIMEOUT_S = 900

# ── held-out split (I2b) ─────────────────────────────────────────────────────
# A probe is held out when its docstring carries a `Held-out:` line whose value
# reads as yes (any case; `no` is the explicit opposite, an absent line is the
# default). The mark lives in the test file the author writes, so there is one
# source of truth and no sidecar the author could contradict. A held-out probe
# is still run and still counts in the verdict — only its clause is withheld
# from the evidence the implementer's revise round reads, so the implementer
# cannot satisfy every probe by reading the answers it is being graded on.
HELD_OUT_MARKER = "Held-out:"
# Deliberately NOT under `gates/`: `mini_ork/verify/probe_validity.load_probes`
# globs `<run_dir>/gates/*.json`, treats every entry's `probe` as an EXECUTABLE
# command with an `expect`, and runs it against the base tree. A pytest nodeid
# is neither, so a manifest there made the I1 validity gate execute
# `test_x.py::test_y` as a shell command and fail the run. This file is an
# audit record of what the split was, not an I1 probe set.
_PROBE_MANIFEST_NAME = "acceptance-probes.json"
_YES_VALUES = frozenset({"yes", "true", "1"})
_NO_VALUES = frozenset({"no", "false", "0"})

# pytest's own default discovery prefix, and the name the kickoff tells the
# author to use (`test_spec_*.py`). A file that is not collected by the plain
# `pytest <dir>` invocation below is not a spec test.
_SPEC_FILE_RE = re.compile(r"^test_.*\.py$")

# The `-rA` short summary prints one line per executed item; the nodeid is the
# second token. Used to prove no deselected item was executed (see
# `unselected_executed`). SKIPPED is absent on purpose: `-rA` folds skips into
# `SKIPPED [n] file.py:line: reason`, which carries no nodeid to check.
_ITEM_LINE_RE = re.compile(r"^(PASSED|FAILED|ERROR|XFAIL|XPASS)\s+(\S+)")
# `-rA` groups skips by reason — `SKIPPED [2] test_x.py:5: reason` — and the
# bracket is how many tests share that reason. The line carries no nodeid, so
# `_ITEM_LINE_RE` skips it; the merged total counts it here instead, or a suite
# with skips reports fewer tests than pytest itself would.
_SKIPPED_LINE_RE = re.compile(r"^SKIPPED\s+\[(\d+)\]")
# The `-rA` section and its closing count line (`2 failed in 0.04s`). Off CI,
# pytest TRIMS a summary reason to the terminal width (`- AssertionError: sec…`);
# on CI it keeps it whole (`running_on_ci()` in `_pytest.terminal`) and the
# writer WRAPS the line instead, so the reason — `assert 7 == 42` — lands on its
# own line under the item. Redaction keeps nodeids in this section and nothing
# else; the failure reason is in the FAILURES block, which is what gets hidden.
_SUMMARY_BANNER_RE = re.compile(r"^=+ short test summary info =+$")
_SUMMARY_TOTAL_RE = re.compile(
    r"^\d+\s+(passed|failed|error|errors|skipped|deselected|xfailed|xpassed)")
_DESELECTED_RE = re.compile(r"(\d+)\s+deselected")
# Per-file isolation banners. `===== spec file x =====` opens each file's block
# and, starting with `=`, resets the block attribution in `harness_defects` /
# `redact_held_out` exactly like a pytest section banner does. The synthesized
# summary banner below reuses pytest's own wording so `_SUMMARY_BANNER_RE` and
# the redactor recognise it.
_SPEC_FILE_BANNER_FMT = "===== spec file {name} ====="
_MERGED_SUMMARY_BANNER = "=" * 25 + " short test summary info " + "=" * 25
_JOINT_ENV = "MO_SPEC_TESTS_JOINT"
# pytest's FAILURES section: a `___ test_name ___` header followed by the
# traceback, whose exception line carries the `E` marker at column 0.
_TRACEBACK_HEADER_RE = re.compile(r"^_+\s*(.+?)\s*_+$")
_EXCEPTION_LINE_RE = re.compile(r"^E\s{2,}(\S.*)$")
# pytest closes each traceback with `<path>:<line>: <ExcType>`. Assertion
# rewriting prints a bare `E   assert False` line with no type, so the footer is
# the only place the exception class appears; the declaration of a custom error
# may be dotted (`sqlite3.OperationalError`).
_EXCEPTION_FOOTER_RE = re.compile(r"^\S.*:\d+: ([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)$")

# pytest usage errors that are defects in the SPEC TEST itself: calling a
# fixture as a plain function, asking for a fixture that does not exist, or
# requesting one from the wrong scope. No implementation can make such a test
# pass, so they are labelled instead of being read as a refuted clause. The
# order is the order the kickoff declares them in.
_HARNESS_DEFECT_RES = (
    re.compile(r'Fixture "([^"]+)" called directly'),
    re.compile(r"fixture '([^']+)' not found"),
    re.compile(r"ScopeMismatch: .+"),
)
# pytest reports a fixture error against the setup/teardown of the unit, not as
# a FAILED item; the header names the unit with this prefix, which must come off
# before `_unit_key` or the marking can never match the failure record.
_SETUP_ERROR_PREFIXES = ("ERROR at setup of ", "ERROR at teardown of ")

# The run-root file RB-18 (`mini_ork/cli/execute.py`) reads to stop the revise
# rounds: a person must fix the spec tests before the change can be measured.
SPEC_DEFECT_REPORT_NAME = "spec-test-defect.md"
#: Advisory for import-time surgery on a failing file. RB-18 does not read it.
SPEC_ISOLATION_REPORT_NAME = "spec-test-isolation.md"

# Written by pytest itself, not by the author: running the suite (as the
# implementer is told to) creates these, so they are not part of the fence.
_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache"})

# The author's reply ends with `Spec tests written: <files>` (or `none`). The
# capture stops at a newline, a quote or a backslash, so a manifest embedded in a
# JSON string (`"...\nSpec tests written: a.py\n..."`) does not run on into the
# rest of the document.
_MANIFEST_RE = re.compile(r"Spec tests written:[*_`\s]*([^\n\"\\]*)", re.IGNORECASE)
_MANIFEST_NAME_RE = re.compile(r"test_[A-Za-z0-9_]*\.py")


# ── run-dir layout ──────────────────────────────────────────────────────────

def spec_dir(run_dir: str) -> str:
    return os.path.join(run_dir, SPEC_DIR_NAME)


def spec_files(spec_dir_path: str) -> list[str]:
    """The authored spec-test file names, sorted (empty when none exist)."""
    if not os.path.isdir(spec_dir_path):
        return []
    return sorted(f for f in os.listdir(spec_dir_path)
                  if _SPEC_FILE_RE.match(f) and os.path.isfile(os.path.join(spec_dir_path, f)))


def watched_files(spec_dir_path: str) -> list[str]:
    """Every file under the spec dir, relative and sorted — the tamper fence.

    Not just ``test_*.py``: a ``conftest.py`` hook or a helper module changes the
    suite's verdict as surely as an edited test does. pytest's own caches are the
    only exclusion."""
    out: list[str] = []
    for root, dirs, names in os.walk(spec_dir_path):
        dirs[:] = sorted(d for d in dirs if d not in _CACHE_DIRS)
        for name in names:
            out.append(os.path.relpath(os.path.join(root, name), spec_dir_path))
    return sorted(out)


def author_outputs(run_dir: str) -> list[str]:
    """The author node's captured reply, as the researcher handler wrote it.

    A non-``_lens`` researcher writes to ``context-<node>.json``; when the agent
    wrote that file itself, the reply lands in ``<file>.stdout.md`` instead
    (``write_preserving_agent``). Both are written before the node_end."""
    base = os.path.join(run_dir, f"context-{AUTHOR_NODE}.json")
    return [p for p in (base, base + ".stdout.md") if os.path.isfile(p)]


def author_manifest(outputs: list[str]) -> list[str] | None:
    """The spec-test file names the author reported writing, or None when its
    reply carries no ``Spec tests written:`` line (the last one wins)."""
    text = ""
    for path in outputs:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text += fh.read() + "\n"
        except OSError:
            continue
    lines = _MANIFEST_RE.findall(text)
    if not lines:
        return None
    return list(dict.fromkeys(_MANIFEST_NAME_RE.findall(lines[-1])))


# ── when did the author node end? ───────────────────────────────────────────

def _db_path() -> str:
    """The state.db the run's events live in: ``MINI_ORK_DB`` wins, else
    ``$MINI_ORK_HOME/state.db`` (the same resolution as mini_ork/context.py)."""
    db = (os.environ.get("MINI_ORK_DB") or "").strip()
    if db:
        return db
    home = (os.environ.get("MINI_ORK_HOME") or "").strip()
    if home:
        return os.path.join(home, "state.db")
    return ""


def _as_epoch(value) -> float | None:
    """``created_at`` as epoch seconds, or None when it cannot be read as one.

    ``run_events.created_at`` is written as integer epoch seconds
    (``mini_ork/observability/node_events.py``), so that is the expected form; a
    numeric string or an ISO-8601 text timestamp is accepted too, because the
    check must not silently degrade to "no timestamp" when a store writes it
    differently. Anything else returns None and the caller fails closed.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def author_node_end(run_dir: str) -> tuple[float | None, str]:
    """``(epoch_seconds, error)`` for the ``spec_test_author`` node_end event.

    The LAST node_end of that node wins, so a revise round that re-ran the
    author (and rewrote the tests legitimately) moves the fence forward instead
    of failing every later run. Every failure to establish the timestamp is an
    error — never a silent skip, because a skip would certify an unchecked suite
    as untampered."""
    run_id = (os.environ.get("MINI_ORK_RUN_ID") or "").strip()
    if not run_id:
        return None, "MINI_ORK_RUN_ID is not set"
    db = _db_path()
    if not db:
        return None, "MINI_ORK_DB/MINI_ORK_HOME is not set"
    if not os.path.isfile(db):
        return None, f"state db not found: {db}"
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT created_at, payload_json FROM run_events "
                "WHERE run_id = ? AND event_type = 'node_end'",
                (run_id,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return None, f"run_events unreadable: {exc}"
    best: float | None = None
    for created_at, payload in rows:
        try:
            parsed = json.loads(payload or "{}")
        except ValueError:
            continue
        if not isinstance(parsed, dict) or parsed.get("node_id") != AUTHOR_NODE:
            continue
        ts = _as_epoch(created_at)
        if ts is not None and (best is None or ts > best):
            best = ts
    if best is None:
        return None, f"no {AUTHOR_NODE} node_end in run_events for run {run_id}"
    return best, ""


def tampered_files(paths: dict[str, str], author_end: float) -> list[str]:
    """The names (``{name: path}`` keys) of files written after the author node
    ended.

    Both sides are compared at the one-second resolution ``created_at`` is
    recorded at (``int``), so a file written in the same second the node ended
    is not read as a rewrite just because its mtime carries a fractional part
    (the executor reads a node_end as covering its whole second, too)."""
    fence = int(author_end)
    late: list[str] = []
    for name, path in paths.items():
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            late.append(name)  # unreadable mtime: refuse to certify it
            continue
        if int(mtime) > fence:
            late.append(name)
    return late


# ── Kickoff: docstring gating ───────────────────────────────────────────────

def has_kickoff_docstring(doc: str | None) -> bool:
    """True iff the docstring starts with ``Kickoff:`` (leading whitespace and a
    blank first line are tolerated; the marker must be the first text)."""
    return bool(doc) and doc.lstrip().startswith(DOCSTRING_MARKER)


def _test_units(path: str) -> list[tuple[str, str | None]]:
    """``[(nodeid_suffix, docstring)]`` for the test items pytest will collect.

    Mirrors pytest's module-level collection: ``test*`` functions at module
    level, and ``test*`` methods of ``Test*`` classes (nodeid
    ``TestFoo::test_bar``). Nested definitions are not collected by pytest, so
    they are not collected here either. A file that does not PARSE raises
    ``SyntaxError`` — the caller reports it rather than treating the file as
    empty (an empty read would silently deselect the whole suite)."""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=path)
    units: list[tuple[str, str | None]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            units.append((node.name, ast.get_docstring(node, clean=False)))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for child in node.body:
                if (isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and child.name.startswith("test")):
                    units.append((f"{node.name}::{child.name}",
                                  ast.get_docstring(child, clean=False)))
    return units


def classify(files: list[str], spec_dir_path: str) -> tuple[list[str], list[str], list[str]]:
    """``(selected_nodeids, deselected_nodeids, files_that_do_not_parse)``.

    A nodeid is ``<filename>::<name>`` — the form pytest reports and the form
    ``--deselect`` accepts — NOT an absolute path, so it matches whether pytest
    is invoked with the absolute spec dir or a relative one."""
    selected: list[str] = []
    deselected: list[str] = []
    unparsable: list[str] = []
    for name in files:
        try:
            units = _test_units(os.path.join(spec_dir_path, name))
        except (OSError, SyntaxError, ValueError):
            unparsable.append(name)
            continue
        for unit, doc in units:
            nodeid = f"{name}::{unit}"
            (selected if has_kickoff_docstring(doc) else deselected).append(nodeid)
    return selected, deselected, unparsable


def held_out(doc: str | None) -> bool:
    """True iff the docstring marks this probe held out.

    The mark is a line reading ``Held-out: yes`` (case-insensitive value). An
    absent line, or ``no``/``false``/``0``, is visible — the default, and the
    behaviour every probe had before the split existed. An unrecognised value
    raises ``ValueError`` rather than guessing: a typo must not silently make a
    probe visible when its author meant to withhold it.
    """
    for line in (doc or "").splitlines():
        stripped = line.strip()
        if not stripped.lower().startswith(HELD_OUT_MARKER.lower()):
            continue
        value = stripped.split(":", 1)[1].strip().strip("`*_ ").lower()
        if value in _YES_VALUES:
            return True
        if value in _NO_VALUES or not value:
            return False
        raise ValueError(f"{HELD_OUT_MARKER} value must be yes or no; got {value!r}")
    return False


def _probe_files(spec_dir_path: str, files: list[str]) -> list[tuple[str, str, str | None]]:
    """``[(nodeid, clause, doc)]`` for every selected probe, in file order.

    Raises ``SyntaxError``/``OSError`` for a file that will not parse — the
    caller already reports unparsable files before reaching here.
    """
    out: list[tuple[str, str, str | None]] = []
    for name in files:
        for unit, doc in _test_units(os.path.join(spec_dir_path, name)):
            if not has_kickoff_docstring(doc):
                continue
            clause = ""
            for line in (doc or "").splitlines():
                if line.strip():
                    clause = " ".join(line.split())
                    break
            out.append((f"{name}::{unit}", clause, doc))
    return out


def probe_function(nodeid: str) -> str:
    """The probe FUNCTION a pytest nodeid belongs to.

    pytest reports one nodeid per case — ``file.py::test_x[a-1]`` — while the
    ``Kickoff:`` docstring, the ``Held-out:`` mark and the manifest entry all
    live on the function, ``file.py::test_x``. Comparing raw nodeids made every
    parametrized case read as visible, so the split was silently bypassed for
    exactly the probes most likely to be parameterized.
    """
    return nodeid.partition("[")[0]


def probe_manifest(spec_dir_path: str, selected: list[str]) -> list[dict]:
    """The probe set the run declared: one entry per probe FUNCTION.

    ``selected`` is ``classify``'s list, and ``classify`` walks the AST rather
    than pytest's collected items, so it is already function-granular: a
    parametrized probe is declared once and every case inherits its mark.

    Raises ``ValueError`` when an author wrote a ``Held-out:`` value that is
    neither yes nor no; the caller turns that into a failing check rather than
    letting the exception escape (a verifier owes its caller one JSON verdict).
    """
    wanted = {probe_function(nodeid) for nodeid in selected}
    probes: list[dict] = []
    filenames = list(dict.fromkeys(nodeid.partition("::")[0] for nodeid in selected))
    for nodeid, clause, doc in _probe_files(spec_dir_path, filenames):
        if nodeid not in wanted:
            continue
        probes.append({
            "id": nodeid,
            "probe": nodeid,
            "clause": clause,
            "held_out": held_out(doc),
            "expect": "pass",
        })
    return probes


def public_probes(probes: list[dict]) -> list[dict]:
    """The probe set as the revise round may read it: no clause on a held-out one.

    The verifier payload is a file the revise evidence NAMES, so anything in it
    is reachable by the implementer. The nodeid is already in ``failures``, so
    redacting the clause gives away nothing new and closes the one path that
    handed the implementer the sentence it was supposed to be blind to.
    """
    return [{**probe, "clause": "" if probe.get("held_out") else probe.get("clause", "")}
            for probe in probes]


def held_out_bounds_violation(probes: list[dict]) -> str:
    """Why the held-out split is out of bounds, or ``""`` when it is fine.

    Only the UPPER bound is a failure: at most half of the probes may be held
    out, or the revise round is left with almost no signal. Declaring no split
    at all is not a failure — it is the pre-split behaviour, and the author may
    legitimately judge that every probe is one the implementer must see. That
    mirrors ``MO_AUTHORSHIP_SEPARATION``'s ``no_separation_declared``: an
    absent declaration is reported, never punished. A split that is BEGUN and
    then over-applied is a real defect and reds the gate.
    """
    total = len(probes)
    withheld = sum(1 for probe in probes if probe.get("held_out"))
    if withheld == 0:
        return ""
    if withheld * 2 > total:
        return (f"{withheld} of {total} probes held out: at most half may be "
                "held out")
    return ""


def held_out_note(probes: list[dict]) -> str:
    """The one-line split summary the checks carry (always truthful)."""
    total = len(probes)
    withheld = sum(1 for probe in probes if probe.get("held_out"))
    if total == 0:
        return "no probes"
    if withheld == 0:
        return f"no split declared ({total} probe(s), all visible)"
    return f"{withheld} of {total} probe(s) held out"


def write_probe_manifest(run_dir: str, probes: list[dict], log=None) -> str | None:
    """Persist the probe set to ``<run_dir>/acceptance-probes.json``.

    Returns the path, or ``None`` when nothing was written. A failed write is
    reported and never changes the gate verdict — it removes an audit record,
    it does not make the suite pass or fail.

    This record keeps every clause, held-out ones included, and that is
    deliberate: it is what a person checks the split against afterwards. The
    split withholds the answer from the HANDOUT the revise round is given (the
    payload, the evidence log), not from the run directory — the spec test
    source sits in the same directory and always keeps its docstring. Redacting
    a second copy would buy nothing and cost the audit its point.
    """
    if not probes:
        return None
    path = os.path.join(run_dir, _PROBE_MANIFEST_NAME)
    try:
        payload = {
            "spec_id": (os.environ.get("MINI_ORK_RUN_ID") or "").strip(),
            "probes": probes,
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=1, sort_keys=False)
            fh.write("\n")
    except OSError as exc:
        if log is not None:
            log(f"{NAME}: could not write {path}: {exc}")
        return None
    return path


def kickoff_quote(spec_dir_path: str, nodeid: str) -> str:
    """The ``Kickoff:`` clause the failing test carried (first line, collapsed).

    This is the evidence the implementer's revise round reads: it names the
    kickoff clause that failed, not the implementer's own restatement of it."""
    filename, _, unit = nodeid.partition("::")
    try:
        units = _test_units(os.path.join(spec_dir_path, os.path.basename(filename)))
    except (OSError, SyntaxError, ValueError):
        return ""
    for name, doc in units:
        if name == unit and has_kickoff_docstring(doc):
            for line in (doc or "").splitlines():
                if line.strip():
                    return " ".join(line.split())
    return ""


# ── import-time module surgery (static check) ───────────────────────────────
# A spec file that mutates `sys.modules` / `sys.path` or reloads a module at
# import time is why cross-file interference exists: pytest imports every file
# before running any test, so one file's surgery rewrites what another file's
# module-level bindings point at. Running each file in its own process makes the
# surgery harmless (the isolation contract below); this check reports it so a
# person can fix the author. Hits NEVER fail the gate on their own.

def _is_sys_modules(node: ast.expr) -> bool:
    """True for a ``sys.modules[...]`` subscript (its delete/assign target)."""
    if not isinstance(node, ast.Subscript):
        return False
    attr = node.value
    return (isinstance(attr, ast.Attribute) and attr.attr == "modules"
            and isinstance(attr.value, ast.Name) and attr.value.id == "sys")


def _sys_path_method(node: ast.expr) -> str | None:
    """``sys.path.<insert|append|remove>`` → the method name, else ``None``."""
    if not (isinstance(node, ast.Attribute) and node.attr in ("insert", "append", "remove")
            and isinstance(node.value, ast.Attribute) and node.value.attr == "path"
            and isinstance(node.value.value, ast.Name) and node.value.value.id == "sys"):
        return None
    return node.attr


# Methods that delete from or assign to the mapping, not merely read it. A
# `sys.modules.get(...)` is a harmless lookup and is deliberately absent.
_SYS_MODULES_MUTATORS = frozenset({
    "pop", "popitem", "clear", "update", "setdefault", "__setitem__", "__delitem__",
})


def _sys_modules_method(node: ast.expr) -> str | None:
    """``sys.modules.<mutator>(...)`` → the method name, else ``None``.

    The subscript forms (`del sys.modules[k]`, `sys.modules[k] = v`) are covered
    by ``_is_sys_modules``; this catches the equivalent method calls from the
    same incident — `sys.modules.pop(k)`, `.clear()`, `.update(...)`."""
    if (isinstance(node, ast.Attribute) and node.attr in _SYS_MODULES_MUTATORS
            and isinstance(node.value, ast.Attribute) and node.value.attr == "modules"
            and isinstance(node.value.value, ast.Name) and node.value.value.id == "sys"):
        return node.attr
    return None


def _is_importlib_reload(node: ast.expr) -> bool:
    """True for ``importlib.reload(...)``."""
    return (isinstance(node, ast.Attribute) and node.attr == "reload"
            and isinstance(node.value, ast.Name) and node.value.id == "importlib")


class _ModuleSurgeryVisitor(ast.NodeVisitor):
    """Collect import-time surgery statements, skipping function bodies.

    Module-level `if` / `try` / `with` / `for` bodies still execute at import
    time, so they are walked; a statement inside a `def`, `async def` or
    `lambda` does not, so those bodies are skipped. A class body also executes
    at import time and is walked (it is not inside a `def`)."""

    def __init__(self) -> None:
        self.hits: list[str] = []

    def _add(self, lineno: int, message: str) -> None:
        # `<line> <message>`: the log renders this as
        # `[spec-isolation] <file>:<line> <message>`, exactly the kickoff format.
        self.hits.append(f"{lineno} {message}")

    def visit_FunctionDef(self, node: ast.AST) -> None:  # noqa: N802 — ast API
        return

    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815 — ast API

    def visit_Lambda(self, node: ast.AST) -> None:  # noqa: N802 — ast API
        return

    def visit_Delete(self, node: ast.Delete) -> None:
        for target in node.targets:
            if _is_sys_modules(target):
                self._add(node.lineno, "deletes from sys.modules")
        self.generic_visit(node)

    def _scan_targets(self, node: ast.AST, targets: list[ast.expr]) -> None:
        for target in targets:
            if _is_sys_modules(target):
                self._add(node.lineno, "assigns to sys.modules")
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._scan_targets(node, node.targets)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._scan_targets(node, [node.target])

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._scan_targets(node, [node.target])

    def visit_Call(self, node: ast.Call) -> None:
        method = _sys_path_method(node.func)
        if method:
            self._add(node.lineno, f"calls sys.path.{method}()")
        modules_method = _sys_modules_method(node.func)
        if modules_method:
            self._add(node.lineno, f"calls sys.modules.{modules_method}()")
        if _is_importlib_reload(node.func):
            self._add(node.lineno, "calls importlib.reload()")
        self.generic_visit(node)


def import_time_surgery(spec_dir_path: str) -> dict[str, list[str]]:
    """``{spec file: [line descriptions]}`` for import-time module surgery.

    Only ``test_*.py`` files are scanned (the files the gate runs). A file that
    will not parse is skipped here — ``classify`` already fails the gate on it,
    and a report of its statements would be a guess."""
    found: dict[str, list[str]] = {}
    for name in spec_files(spec_dir_path):
        try:
            with open(os.path.join(spec_dir_path, name), encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=name)
        except (OSError, SyntaxError, ValueError):
            continue
        visitor = _ModuleSurgeryVisitor()
        visitor.visit(tree)
        if visitor.hits:
            found[name] = visitor.hits
    return found


# ── running the suite ───────────────────────────────────────────────────────

def spec_cwd() -> str:
    """The pytest working directory: the TARGET tree, never the engine.

    ``python -m pytest`` inserts the working directory at ``sys.path[0]``, so
    this is also what makes the kickoff-named modules importable.

    Two env values need care. ``MINI_ORK_ROOT`` names the ENGINE that
    dispatched us, not this run's target. ``MINI_ORK_TARGET_REPO`` is also the
    engine whenever a run is launched from the checkout (``bin/mini-ork``
    defaults it to its own cwd), and ``mini_ork.runtime.run_roots`` already
    excludes that value for exactly this reason. So skip engine pointers and
    fall back to the cwd the executor set: ``_run_verifier_ref`` resolves it
    from ``roots.target``, which is the worktree under test."""
    engine = {
        os.path.realpath(val)
        for key in ("MINI_ORK_ROOT", "MINI_ORK_ENGINE_ROOT")
        if (val := os.environ.get(key))
    }
    for key in ("MO_TARGET_CWD", "MINI_ORK_TARGET_REPO"):
        val = os.environ.get(key)
        if val and os.path.isdir(val) and os.path.realpath(val) not in engine:
            return val
    cwd = os.getcwd()
    if os.path.realpath(cwd) not in engine:
        return cwd
    root = os.environ.get("MINI_ORK_ROOT")
    if root and os.path.isdir(root):
        return root
    return cwd


def spec_timeout() -> tuple[int | None, str]:
    """``(timeout_s, error)``. Unset/empty takes the 900 s default; a value that
    is PRESENT but not a positive integer fails closed — a malformed knob is a
    clear error, never a silent fallback (CLAUDE.md's fail-closed rule)."""
    raw = str(os.environ.get("MO_SPEC_TESTS_TIMEOUT_S", "")).strip()
    if not raw:
        return DEFAULT_TIMEOUT_S, ""
    try:
        value = int(raw)
    except ValueError:
        return None, f"MO_SPEC_TESTS_TIMEOUT_S is not an integer: {raw!r}"
    if value <= 0:
        return None, f"MO_SPEC_TESTS_TIMEOUT_S must be a positive integer: {raw!r}"
    return value, ""


# test.py:33-43's inline fallback, for a verifier copied into a fixture without
# the rest of `mini_ork` on PYTHONPATH — kept byte-compatible with the module it
# stands in for so a spec test never sees a different env depending on the import.
_SCRUB_NAMES = frozenset({
    "MINI_ORK_SECRETS", "MINI_ORK_DB", "MINI_ORK_HOME", "MINI_ORK_PROJECT_HOME",
    "MINI_ORK_RUN_ID", "MINI_ORK_RUN_DIR", "MINI_ORK_PLAN_PATH", "MINI_ORK_AGENTS",
    "MO_TARGET_CWD",
})


def _fallback_scrubbed_env() -> dict:
    env = dict(os.environ)
    for key in list(env):
        if (key in _SCRUB_NAMES
                or key.endswith(("_API_KEY", "_AUTH_TOKEN", "_ACCESS_TOKEN", "_SECRET", "_SECRET_KEY"))
                or key.startswith("ANTHROPIC_") or key in {"OPENAI_API_BASE", "OPENAI_BASE_URL"}):
            env.pop(key)
    return env


def spec_env() -> dict:
    """The env the spec suite runs under: provider credentials and mini-ork
    state pointers scrubbed OUT, and ``PYTHONPATH`` set to the target tree alone
    (spec §4, and ``test.py``'s ``PYTHONPATH="."`` beside ``cwd=<target>``) — so
    a subprocess a spec test spawns imports the change under test too, never an
    engine root inherited from the executor."""
    try:
        from mini_ork.verify.test_env import scrubbed_test_env
        env = dict(scrubbed_test_env())
    except Exception:  # noqa: BLE001 — verifier copied without mini_ork
        env = _fallback_scrubbed_env()
    env["PYTHONPATH"] = spec_cwd()
    return env


def _pytest_argv(spec_dir_path: str, *extra: str) -> list[str]:
    """``python -m pytest`` over the spec dir, isolated from config it did not
    author: ``-c os.devnull`` drops every ancestor ini/pyproject (the operator
    checkout above the run dir sets ``pythonpath = ["."]``), and ``--rootdir`` /
    ``--confcutdir`` pin nodeids and conftest discovery to the spec dir."""
    return [sys.executable, "-m", "pytest", "-q", spec_dir_path, "-p", "no:cacheprovider",
            "-c", os.devnull, "--rootdir", spec_dir_path, "--confcutdir", spec_dir_path,
            *extra]


def _kill_group(proc) -> None:
    """SIGKILL pytest's whole process group: a test that forks a child would
    otherwise outlive the timeout and keep the run alive."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001 — reap best-effort; the group is already killed
        pass


def _run_pytest(argv: list[str], timeout: int,
                env: dict | None = None) -> tuple[int | None, bool, str]:
    """``(rc, timed_out, output_text)`` for one pytest invocation.

    ``env`` defaults to ``spec_env()``; the preflight passes its own.

    stdout goes to a FILE, never a PIPE: a grandchild that outlives the timeout
    cannot hold a pipe open and hang the reap the way ``communicate()`` would."""
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(argv, cwd=spec_cwd(), env=env or spec_env(),
                                    stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except OSError as exc:
            return None, False, f"could not start pytest: {exc}"
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            out.seek(0)
            return None, True, out.read().decode("utf-8", "replace")
        out.seek(0)
        return rc, False, out.read().decode("utf-8", "replace")


def collect_nodeids(spec_dir_path: str, timeout: int) -> tuple[list[str], bool]:
    """``(nodeids, timed_out)``: the items pytest itself collects from the spec dir.

    Collection imports the spec modules, so it gets the same timeout and
    process-group kill as the run. Deselecting by these ids (not only by the AST
    walk's) refuses an item the walk missed — a test in a subdirectory, a nested
    ``Test`` class — instead of letting it run."""
    rc, timed_out, text = _run_pytest(_pytest_argv(spec_dir_path, "--collect-only"), timeout)
    items: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if "::" in line and not line.startswith(("=", "_", "!", "E ")):
            items.append(line)
    return items, timed_out


def deselect_targets(collected: list[str], selected: list[str],
                     deselected: list[str]) -> tuple[list[str], list[str]]:
    """``(exact_deselect_nodeids, unclassified_nodeids)``.

    Every collected item the gate did not SELECT is deselected by the exact
    nodeid pytest reported. An item whose function the docstring walk could not
    classify is refused too — a test the gate cannot judge must not run — and
    returned separately so the evidence names it."""
    keep = {_base_nodeid(nodeid) for nodeid in selected}
    known_deselected = {_base_nodeid(nodeid) for nodeid in deselected}
    exact: list[str] = []
    unclassified: list[str] = []
    for nodeid in collected:
        base = _base_nodeid(nodeid)
        if base in keep:
            continue
        exact.append(nodeid)
        if base not in known_deselected:
            unclassified.append(nodeid)
    return exact, unclassified


def shadowed_selections(selected: list[str], targets: list[str]) -> list[str]:
    """Selected tests a deselect prefix would ALSO match.

    pytest deselects with ``nodeid.startswith(prefix)``, so deselecting an
    unmarked ``test_x`` also silences a marked ``test_x_extra``. That is a silent
    skip of a test the run claims to have run, so it is named and failed."""
    out: list[str] = []
    for nodeid in selected:
        base = _base_nodeid(nodeid)
        for target in targets:
            target_base = _base_nodeid(target)
            if base != target_base and base.startswith(target_base):
                out.append(f"{base} shadowed by deselect {target_base}")
                break
    return out


_HELD_OUT_PLACEHOLDER = ("[held-out probe: its clause and assertion output are "
                         "withheld by the authorship split]")
_HELD_OUT_PARAM = "[held-out case]"


def _mask_params(token: str) -> str:
    """TOKEN with a parametrization bracket replaced by ``[held-out case]``.

    pytest renders a parametrized unit as ``test_x[a-b]``, and the bracket is
    where the withheld information lives: an id like ``acme__2024`` names the
    case, and a bare ``pytest.mark.parametrize`` without ids puts the argument
    reprs — input AND expected — in there verbatim. The unit name still goes to
    the log (the revise round must know WHICH probe failed); the case does not.
    """
    head, sep, _ = token.partition("[")
    return f"{head}{_HELD_OUT_PARAM}" if sep else token


def redact_held_out(output: str, withheld: set[str]) -> str:
    """``output`` with each held-out probe's pytest failure block replaced.

    pytest prints the failing test's SOURCE in its failure block — the
    docstring clause included — followed by the assertion's expected values
    (``assert 7 == 42``). The evidence log is text the revise round reads, so an
    unredacted block hands back exactly what the split withheld. The header
    stays: the probe is still named, its content is not — except a parametrized
    probe's ``[...]``, which carries the case id (or, with no explicit id, the
    argument reprs) and is masked here just as hard as the block body.

    Walked the same way `harness_defects` walks the output: a header line opens
    a block, the unit is stripped of the `ERROR at setup of ` prefix (a held-out
    test that dies in a fixture is still that test), and a ``=====`` banner
    closes it.

    The ``-rA`` summary is the second leak, and it is not the block: it repeats
    the assertion on the item line (`FAILED <nodeid> - AssertionError: assert 7
    == 42`). Inside that section only `STATUS <nodeid>` survives — every item,
    not just the withheld ones. pytest decides how much of the reason to print
    from the environment (`running_on_ci()` keeps it whole, everything else
    trims it to the terminal width and then WRAPS), so a reason can arrive on
    its own line under the item, where no item-line rule would ever see it.
    Dropping the whole section's prose makes the redaction independent of that
    rendering choice; the reasons a visible probe contributes are still in its
    FAILURES block."""
    if not withheld:
        return output
    kept: list[str] = []
    hiding = False
    in_summary = False
    for line in output.splitlines():
        stripped = line.strip()
        if _SUMMARY_BANNER_RE.match(stripped):
            hiding = False
            in_summary = True
            kept.append(line)
            continue
        if in_summary:
            summary = _ITEM_LINE_RE.match(stripped)
            if summary:
                kept.append(f"{summary.group(1)} {_mask_params(summary.group(2))}")
                continue
            if _SUMMARY_TOTAL_RE.match(stripped) or stripped.startswith("==="):
                in_summary = False
                kept.append(line)
                continue
            if stripped:
                # A wrapped remainder of an item line (CI's untrimmed reason,
                # or a nodeid too long for the width). It carries the values.
                continue
            kept.append(line)
            continue
        summary = _ITEM_LINE_RE.match(stripped)
        if summary and _unit_key(summary.group(2)) in withheld:
            kept.append(f"{summary.group(1)} {_mask_params(summary.group(2))}")
            continue
        header = _TRACEBACK_HEADER_RE.match(line.strip())
        if header:
            name = header.group(1)
            raw_name = name
            if any(ch.isalnum() for ch in name):
                for prefix in _SETUP_ERROR_PREFIXES:
                    if name.startswith(prefix):
                        name = name[len(prefix):]
                        break
                hiding = _unit_key(name) in withheld
                # The header is kept so the probe is still named, but a
                # parametrized one carries its case id in the bracket.
                kept.append(f"___ {_mask_params(raw_name)} ___" if hiding else line)
                if hiding:
                    kept.append(_HELD_OUT_PLACEHOLDER)
                continue
        if hiding and line.strip().startswith("==="):
            hiding = False
        if hiding:
            continue
        kept.append(line)
    return "\n".join(kept) + ("\n" if output.endswith("\n") else "")


def _joint_enabled() -> bool:
    """True when ``MO_SPEC_TESTS_JOINT=1`` asks for the pre-isolation run."""
    return (os.environ.get(_JOINT_ENV) or "").strip() == "1"


def _file_of_nodeid(nodeid: str) -> str:
    """The spec file a nodeid names: ``a/test_x.py::test_y`` → ``test_x.py``."""
    return os.path.basename(nodeid.partition("::")[0])


def _summary_total_line(counts: dict[str, int], deselected: int,
                        elapsed: float) -> str:
    """The synthesized pytest-style total line (`3 failed, 61 passed in 7.10s`).

    Only non-zero counts appear, so the line reads like pytest's own. It always
    starts with a count + outcome word, which is what `_SUMMARY_TOTAL_RE` (and
    `deselected_count`) match."""
    words = (("FAILED", "failed"), ("ERROR", "error"), ("PASSED", "passed"),
             ("SKIPPED", "skipped"), ("XFAIL", "xfailed"), ("XPASS", "xpassed"))
    pieces = [f"{counts[key]} {word}" for key, word in words if counts.get(key)]
    if deselected:
        pieces.append(f"{deselected} deselected")
    if not pieces:
        pieces.append("0 passed")
    return ", ".join(pieces) + f" in {elapsed:.2f}s"


def _merge_spec_outputs(blocks: list[tuple[str, str]], elapsed: float) -> str:
    """Merge per-file pytest outputs into the text shape the parsers read.

    Each block is opened by `===== spec file <name> =====`. The per-process
    output (its own FAILURES block and its own short summary) stays inside that
    block, so `harness_defects` / `redact_held_out` attribute a file's failure
    block to that file and nothing earlier. After every block comes one
    synthesized `short test summary info` section carrying every `-rA` item line
    in file order, closed by a single total line — exactly what a joint pytest
    run would have appended at the end of its own output."""
    parts: list[str] = []
    items: list[str] = []
    counts: dict[str, int] = {}
    deselected = 0
    for name, output in blocks:
        parts.append(_SPEC_FILE_BANNER_FMT.format(name=name))
        parts.append(output.rstrip("\n"))
        deselected += deselected_count(output)
        for line in output.splitlines():
            stripped = line.strip()
            skipped = _SKIPPED_LINE_RE.match(stripped)
            if skipped:
                counts["SKIPPED"] = counts.get("SKIPPED", 0) + int(skipped.group(1))
                continue
            match = _ITEM_LINE_RE.match(stripped)
            if match:
                items.append(stripped)
                counts[match.group(1)] = counts.get(match.group(1), 0) + 1
    parts.append(_MERGED_SUMMARY_BANNER)
    parts.extend(items)
    parts.append(_summary_total_line(counts, deselected, elapsed))
    return "\n".join(parts) + "\n"


def _run_isolated(spec_dir_path: str, files: list[str], deselected: list[str],
                  timeout: int, log, withheld: set[str] | None
                  ) -> tuple[int | None, bool, str]:
    """Run one pytest process per spec file and merge the results.

    The ``timeout`` is ONE budget shared by every process: each file gets the
    time left, and a file that starts after the budget is gone is reported as
    not run (`timed_out=True`). ``--deselect`` is passed only to the process
    whose file it names, so deselecting file A's nodeid cannot silence a
    same-named test in file B. ``rc`` is 0 iff every process returned 0 or 5
    (pytest's "no tests collected", legitimate for a fully deselected file)."""
    started = time.monotonic()
    blocks: list[tuple[str, str]] = []
    results: list[tuple[int | None, bool]] = []
    timed_out_any = False
    for name in files:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            timed_out_any = True
            blocks.append((name, f"[spec-isolation] {name}: not run "
                                 "(shared timeout budget exhausted)\n"))
            continue
        extra = ["-rA", "--continue-on-collection-errors"]
        for nodeid in deselected:
            if _file_of_nodeid(nodeid) == name:
                extra += ["--deselect", nodeid]
        # Same isolation flags as the joint argv; only the positional target
        # (index 4) becomes this file, while --rootdir/--confcutdir stay the
        # spec dir so nodeids remain `test_x.py::test_y`.
        argv = _pytest_argv(spec_dir_path, *extra)
        argv[4] = os.path.join(spec_dir_path, name)
        rc, timed_out, text = _run_pytest(argv, max(remaining, 0.001))
        results.append((rc, timed_out))
        blocks.append((name, text))
        if timed_out:
            timed_out_any = True

    merged = _merge_spec_outputs(blocks, time.monotonic() - started)
    # Only an integer rc is a verdict. rc is None when pytest could not start;
    # that file judged nothing, so it must not outrank a later file's real
    # refutation (None not in (0, 5) would otherwise win as "the first").
    failing = [rc for rc, timed_out in results
               if not timed_out and isinstance(rc, int) and rc not in (0, 5)]
    if failing:
        overall_rc: int | None = failing[0]
    elif timed_out_any:
        overall_rc = None
    elif any(rc is None for rc, timed_out in results if not timed_out):
        overall_rc = None
    else:
        overall_rc = 0

    logged = redact_held_out(merged, withheld or set())
    log.write(logged if logged.endswith("\n") else logged + "\n")
    log.flush()
    return overall_rc, timed_out_any, merged


def run_spec_tests(spec_dir_path: str, deselected: list[str],
                   timeout: int, log, withheld: set[str] | None = None
                   ) -> tuple[int | None, bool, str]:
    """Run pytest over the spec dir. ``(rc, timed_out, output_text)``.

    ``--deselect`` keeps a docstring-less test from EVER running (hard
    constraint c:0); ``-rA`` is what lets ``evaluate`` prove it afterwards.
    ``--continue-on-collection-errors``: one spec module that fails to import
    (the kickoff-named module is missing) must not hide every other module's
    verdict from the revise round.

    With two or more spec files each file runs in its OWN pytest process and the
    outputs are merged (``_run_isolated``), so one file's import-time
    ``sys.modules`` / ``sys.path`` surgery cannot corrupt another's module
    bindings. ``MO_SPEC_TESTS_JOINT=1`` restores the single joint process, and a
    single spec file always uses it — that path is byte-identical to the
    pre-isolation invocation: one process over the directory.

    ``withheld`` are the held-out probe units: their failure blocks are written
    to the log REDACTED. The raw text is still returned, because the parsers
    below it (`failure_exceptions`, `harness_defects`) need the real signal —
    RB-18 has to see a usage error or the run burns its revise rounds. The
    redaction is applied to what LANDS ON DISK, which is what the revise round
    reads."""
    files = spec_files(spec_dir_path)
    if len(files) >= 2 and not _joint_enabled():
        return _run_isolated(spec_dir_path, files, deselected, timeout, log, withheld)

    extra = ["-rA", "--continue-on-collection-errors"]
    for nodeid in deselected:
        extra += ["--deselect", nodeid]
    rc, timed_out, text = _run_pytest(_pytest_argv(spec_dir_path, *extra), timeout)
    logged = redact_held_out(text, withheld or set())
    log.write(logged if logged.endswith("\n") else logged + "\n")
    log.flush()
    return rc, timed_out, text


def _base_nodeid(token: str) -> str:
    """``a/b.py::test_x[1-2]`` → ``test_x``-form nodeid ``b.py::test_x``.

    Both parametrization and any rootdir-relative path prefix pytest may add are
    stripped, so a reported item compares equal to the nodeid this verifier
    selected regardless of how pytest rendered it."""
    token = token.split("[", 1)[0]
    file_part, sep, unit = token.partition("::")
    base = os.path.basename(file_part)
    return f"{base}{sep}{unit}" if sep else base


def summary_entries(output: str) -> list[tuple[str, str]]:
    """``[(outcome, base_nodeid)]`` from the ``-rA`` short summary. A module
    that failed to import reports as ``ERROR <file>`` — no ``::``."""
    entries: list[tuple[str, str]] = []
    for line in output.splitlines():
        match = _ITEM_LINE_RE.match(line.strip())
        if match:
            entries.append((match.group(1), _base_nodeid(match.group(2))))
    return entries


def executed_items(output: str) -> list[str]:
    """The nodeids of every item pytest executed (from the ``-rA`` summary).
    A collection error is not an executed item, so it is not listed here."""
    return [nodeid for _, nodeid in summary_entries(output) if "::" in nodeid]


def failed_items(output: str, selected: list[str]) -> list[str]:
    """The selected nodeids that failed. A module-level collection error fails
    every selected test of that module: each is reported with its own clause,
    rather than a bare file name with no ``Kickoff:`` quote attached."""
    out: list[str] = []
    for outcome, nodeid in summary_entries(output):
        if outcome not in ("FAILED", "ERROR"):
            continue
        if "::" in nodeid:
            out.append(nodeid)
            continue
        in_module = [s for s in selected if s.partition("::")[0] == nodeid]
        out.extend(in_module or [nodeid])
    return list(dict.fromkeys(out))


def _unit_key(token: str) -> str:
    """The bare unit name: ``a/b.py::TestK::test_x[1-2]`` → ``test_x``.

    Two renderings have to collapse to the same key or a class-based probe is
    never matched: a nodeid keeps the class as an ``::`` segment
    (``test_a.py::TestK::test_x``), while a pytest FAILURES header joins it with
    a dot (``___ TestK.test_x ___``). The class prefix is dropped from both, and
    a module-level token (``test_a.py`` — a collection error names no unit) is
    left alone rather than reduced to ``py``."""
    unit = _base_nodeid(token).rpartition("::")[2].split("[", 1)[0]
    return unit if unit.endswith(".py") else unit.rpartition(".")[2]


def failure_exceptions(output: str) -> dict[str, str]:
    """``{unit name: "ExcType: message"}`` from pytest's FAILURES section.

    The short summary reports ``FAILED <nodeid>`` with no reason, so the only
    place the cause appears is the first ``E`` line under the item's
    ``___ test_name ___`` header. That line is what tells the operator whether
    the clause was refuted or the test died before reaching it. When the ``E``
    line carries no exception type (assertion rewriting prints a bare
    ``E   assert False``), the traceback footer supplies it, so a plain
    assertion failure still reads as ``AssertionError: assert False`` rather
    than a bare expression."""
    details: dict[str, str] = {}
    footers: dict[str, str] = {}
    current = ""
    for line in output.splitlines():
        header = _TRACEBACK_HEADER_RE.match(line.strip())
        if header:
            name = header.group(1)
            # pytest also separates traceback frames with `_ _ _ _`; that line
            # matches the header shape but names nothing.
            if any(ch.isalnum() for ch in name):
                current = _unit_key(name)
            continue
        exception = _EXCEPTION_LINE_RE.match(line)
        if exception and current and current not in details:
            details[current] = " ".join(exception.group(1).split())
            continue
        footer = _EXCEPTION_FOOTER_RE.match(line.strip())
        if footer and current:
            footers.setdefault(current, footer.group(1))
    found: dict[str, str] = {}
    for unit, detail in details.items():
        exc_type = footers.get(unit)
        text = f"{exc_type}: {detail}" if exc_type and exc_type not in detail else detail
        found[unit] = text[:200]
    return found


def harness_defects(output: str) -> dict[str, str]:
    """``{unit name: pytest usage error}`` for failures caused by the spec test.

    Reads ANY line in a block, not only ``E``-prefixed ones: a fixture called
    directly prints a bare line under the test's header, which is why
    ``failure_exceptions`` recorded no reason for the six fixture-misuse
    failures that spent both revise rounds of the R2a run. Only the first
    matching line of a block is kept, and a ``=====`` section banner ends the
    block so the ``-rA`` summary line (which repeats the message) is never
    attributed to the last test in the suite."""
    found: dict[str, str] = {}
    current = ""
    for line in output.splitlines():
        header = _TRACEBACK_HEADER_RE.match(line.strip())
        if header:
            name = header.group(1)
            # pytest also separates traceback frames with `_ _ _ _`; that line
            # matches the header shape but names nothing.
            if any(ch.isalnum() for ch in name):
                for prefix in _SETUP_ERROR_PREFIXES:
                    if name.startswith(prefix):
                        name = name[len(prefix):]
                        break
                current = _unit_key(name)
            continue
        if line.strip().startswith("==="):
            current = ""
            continue
        if not current:
            continue
        for pattern in _HARNESS_DEFECT_RES:
            if pattern.search(line):
                found.setdefault(current, line.strip()[:200])
                break
    return found


# ── self-inflicted fault classification ─────────────────────────────────────
# `harness_defects` above knows only pytest USAGE errors (fixture misuse). A
# spec test can also break in its OWN code: its helper called with the wrong
# arity, a crash inside a non-`test_` helper, a NameError typo. No
# implementation can make such a test pass, yet the traceback never reaches the
# code under test — so it measured nothing and must abstain, not refute.
#
# A frame line is `<path>:<line>: in <func>`; the innermost frame of the
# traceback is the block's closing `<path>:<line>: <ExceptionType>` footer
# (pytest omits `in <func>` there), and pytest's `auto` style can print a bare
# `<path>:<line>: ` location for the test frame whose source it just showed.
_FRAME_IN_RE = re.compile(r"^(?P<path>.+?\.py):(?P<line>\d+): in (?P<func>.+)$")
_FRAME_FOOTER_RE = re.compile(
    r"^(?P<path>.+?\.py):(?P<line>\d+): (?P<exc>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)$")
_FRAME_BARE_RE = re.compile(r"^(?P<path>.+?\.py):(?P<line>\d+):\s*$")
# A TypeError from a wrong call arity names the callable it was calling and the
# argument it wanted: `_strengthen() missing 1 required positional argument`.
_ARITY_RE = re.compile(
    r"(\w+)\(\) (?:missing \d+ required|takes \d+ positional"
    r"|got an unexpected keyword|got multiple values)")
# A plain assertion is a judgement about the change; it is never self-inflicted.
_NOT_SELF_INFLICTED_TYPES = frozenset({"AssertionError", "Failed", "XPassed"})
# Types that are self-inflicted wherever they are raised in a spec-only trace:
# they name a fault in the test's own source, not a refuted requirement.
_UNCONDITIONAL_SELF_INFLICTED = frozenset({
    "NameError", "SyntaxError", "IndentationError", "UnboundLocalError"})
# Types that are only self-inflicted when the innermost spec-file frame is a
# non-`test_` helper: raised directly in a `test_` body they mean the change
# failed to produce the artefact the test asked for.
_HELPER_FAULT_TYPES = frozenset({
    "FileNotFoundError", "FileExistsError", "NotADirectoryError", "IsADirectoryError",
    "PermissionError", "KeyError", "IndexError", "AttributeError", "TypeError",
    "ValueError", "ProgrammingError"})
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
# A module that raises on import (a module-level NameError) is a collection
# error: the header names only the file, not a unit. The prefix is stripped so
# the block can be applied to every selected test in that file.
_COLLECT_ERROR_PREFIXES = ("ERROR collecting ",)


def _strip_block_prefix(name: str) -> tuple[str, bool]:
    """``(token, is_collection_error)`` for one pytest block header."""
    for prefix in _SETUP_ERROR_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):], False
    for prefix in _COLLECT_ERROR_PREFIXES:
        if name.startswith(prefix):
            target = name[len(prefix):].strip()
            return os.path.basename(target), True
    return name, False


def _traceback_blocks(output: str) -> list[dict]:
    """``[{"unit", "frames", "e_line", "collecting"}]`` from pytest's output.

    Blocks are opened by the same `___ unit ___` header `harness_defects` walks;
    a `===` section banner closes one so the `-rA` summary is never read as a
    frame. Each frame carries its raw path, line and (when pytest prints it)
    function name; a footer frame also carries the raised exception type. A
    collection error (`ERROR collecting <file>`) has ``collecting`` true and
    ``unit`` set to the module file it names."""
    blocks: list[dict] = []
    current: dict | None = None
    for raw in output.splitlines():
        line = raw.strip()
        header = _TRACEBACK_HEADER_RE.match(line)
        if header:
            name = header.group(1)
            # pytest separates traceback frames with `_ _ _ _`; that line
            # matches the header shape but names nothing.
            if any(ch.isalnum() for ch in name):
                name, collecting = _strip_block_prefix(name)
                current = {"unit": _unit_key(name), "frames": [], "e_line": "",
                           "collecting": collecting}
                blocks.append(current)
            continue
        if line.startswith("==="):
            current = None
            continue
        if current is None:
            continue
        frame_in = _FRAME_IN_RE.match(line)
        if frame_in:
            current["frames"].append({"path": frame_in.group("path"),
                                      "line": int(frame_in.group("line")),
                                      "func": frame_in.group("func").strip(),
                                      "exc": None})
            continue
        footer = _FRAME_FOOTER_RE.match(line)
        if footer:
            current["frames"].append({"path": footer.group("path"),
                                      "line": int(footer.group("line")),
                                      "func": None,
                                      "exc": footer.group("exc")})
            continue
        bare = _FRAME_BARE_RE.match(line)
        if bare:
            current["frames"].append({"path": bare.group("path"),
                                      "line": int(bare.group("line")),
                                      "func": None, "exc": None})
            continue
        if not current["e_line"]:
            exception = _EXCEPTION_LINE_RE.match(raw)
            if exception:
                current["e_line"] = " ".join(exception.group(1).split())
    return blocks


def _block_exception(block: dict) -> tuple[str, str]:
    """``(ExceptionType, message)`` for one block's failure.

    The `E` line carries `Type: message` for a named exception, but assertion
    rewriting prints a bare `E   assert 1 == 2`; the traceback footer is the
    only place that type appears, so it is the fallback (and the authority when
    both exist)."""
    exc = ""
    for frame in block["frames"]:
        if frame.get("exc"):
            exc = frame["exc"]
    text = block["e_line"]
    typed = re.match(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*):\s*(.*)$", text)
    if typed:
        exc = exc or typed.group(1)
        return exc, typed.group(2)
    return exc, text


def _resolved_path(path: str | None) -> str | None:
    """A frame path made absolute against pytest's cwd, or None.

    pytest prints frame paths relative to its own working directory, which is
    ``spec_cwd()`` — not necessarily the verifier's cwd. A path that cannot be
    resolved is reported as None, which callers treat as inside the repository:
    the fail-safe direction is to NOT excuse a failure."""
    if not path:
        return None
    try:
        return os.path.realpath(os.path.join(spec_cwd(), path))
    except (OSError, ValueError):
        return None


def _path_under(path: str, root: str) -> bool:
    root = root.rstrip(os.sep) or os.sep
    return path == root or path.startswith(root + os.sep)


def _spec_defines(spec_path: str | None, name: str) -> bool:
    """True when `name` is declared by a `def <name>(` line in the spec file."""
    if not spec_path or not os.path.isfile(spec_path):
        return False
    try:
        with open(spec_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return False
    return re.search(r"(?m)^\s*def\s+" + re.escape(name) + r"\s*\(", text) is not None


def _calls_bare(spec_path: str, line: int, name: str) -> bool:
    """True unless ``line`` calls ``name`` only as an attribute (``mod.name(``)."""
    try:
        with open(spec_path, encoding="utf-8", errors="replace") as fh:
            source = fh.read().splitlines()[line - 1]
    except (OSError, IndexError):
        return False
    if re.search(r"\bself\." + re.escape(name) + r"\s*\(", source):
        return True
    return re.search(r"\.\s*" + re.escape(name) + r"\s*\(", source) is None


def _parse_error_reason(spec_path: str) -> str | None:
    """A self-inflicted reason for a spec file that does not parse, or None.

    pytest never runs an unparsable file, so its SyntaxError/IndentationError
    never reaches the traceback classifier. The error is still in the author's
    own file, so it is reported here in the same shape (file, line, function).
    Any other read failure returns None so the caller keeps the old verdict."""
    try:
        with open(spec_path, encoding="utf-8", errors="replace") as fh:
            ast.parse(fh.read(), filename=spec_path)
    except SyntaxError as exc:
        line = exc.lineno or 0
        return (f"self-inflicted {type(exc).__name__} in {spec_path}:{line} "
                "(<module>); the code under test was never reached")
    except (OSError, ValueError):
        return None
    return None


_FUNCTION_SPAN_CACHE: dict[str, tuple[tuple[int, int, str], ...]] = {}


def _function_spans(spec_path: str) -> tuple[tuple[int, int, str], ...]:
    """``(start, end, name)`` for every function in `spec_path` (cached).

    A file that cannot be read or parsed yields no spans, so callers fall back
    to the block's unit name rather than guessing."""
    cached = _FUNCTION_SPAN_CACHE.get(spec_path)
    if cached is not None:
        return cached
    spans: list[tuple[int, int, str]] = []
    try:
        with open(spec_path, encoding="utf-8", errors="replace") as fh:
            tree = ast.parse(fh.read(), filename=spec_path)
    except (OSError, SyntaxError, ValueError):
        spans_t: tuple[tuple[int, int, str], ...] = ()
    else:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(node, "end_lineno", None) or node.lineno
                spans.append((node.lineno, end, node.name))
        spans_t = tuple(spans)
    _FUNCTION_SPAN_CACHE[spec_path] = spans_t
    return spans_t


def _enclosing_function(spec_path: str | None, line: int) -> str | None:
    """The innermost function in `spec_path` whose body contains `line`.

    pytest's long traceback prints the entry frame and the final exception
    location WITHOUT ``in <func>`` (only intermediate frames carry it), so the
    function name has to be recovered from the source. The innermost match (the
    greatest start line) wins, so a nested helper is not mistaken for the test
    that defines it."""
    if not spec_path:
        return None
    best: tuple[int, str] | None = None
    for start, end, name in _function_spans(spec_path):
        if start <= line <= end and (best is None or start > best[0]):
            best = (start, name)
    return best[1] if best else None


def _frame_function(spec_path: str, frame: dict, block: dict) -> str:
    """The function a frame died in, recovered from source when pytest omits it.

    The footer that closes a traceback carries no ``in <func>``. When another
    frame in the same block names the same file and line, pytest DID print the
    function there, so that explicit name wins over the AST guess."""
    func = frame.get("func")
    if func and _IDENTIFIER_RE.match(func):
        return func
    for other in block.get("frames", ()):
        if other is frame:
            continue
        if other["line"] != frame["line"]:
            continue
        if _resolved_path(other["path"]) != spec_path:
            continue
        other_func = other.get("func")
        if other_func and _IDENTIFIER_RE.match(other_func):
            return other_func
    resolved = _enclosing_function(spec_path, frame["line"])
    if resolved:
        return resolved
    if block.get("collecting"):
        return "<module>"
    unit = block["unit"]
    return unit if _IDENTIFIER_RE.match(unit) else "helper"


def _self_inflicted_records(output: str, spec_dir_path: str) -> list[dict]:
    """Classified self-inflicted failures, each with the spec file it belongs to.

    A record is ``{"unit", "file", "scope", "reason"}`` plus the raw ``exc``,
    ``line``, ``arity`` and ``message`` it was built from. ``scope`` is
    ``"module"`` for a collection error — pytest named only the file, so the
    reason applies to every selected test in it — and ``"unit"`` otherwise.
    Recording the file lets the caller refuse to attach a reason to a
    same-named test in a DIFFERENT file (which would turn a real refutation
    into an abstention)."""
    repo = os.path.realpath(spec_cwd())
    spec = os.path.realpath(spec_dir_path)

    def frame_allowed(frame_path: str | None) -> bool:
        resolved = _resolved_path(frame_path)
        if resolved is None:
            return False  # fail safe: an unresolvable path counts as in-repo
        if _path_under(resolved, spec):
            return True
        return not _path_under(resolved, repo)

    records: list[dict] = []
    for block in _traceback_blocks(output):
        frames = block["frames"]
        exc_type, message = _block_exception(block)
        if not exc_type or exc_type in _NOT_SELF_INFLICTED_TYPES:
            continue
        if not frames or any(not frame_allowed(f["path"]) for f in frames):
            continue
        innermost: tuple[str, dict] | None = None
        for frame in reversed(frames):
            resolved = _resolved_path(frame["path"])
            if resolved is not None and _path_under(resolved, spec):
                innermost = (resolved, frame)
                break
        if innermost is None:
            continue  # no spec-file frame: nothing the author's own file raised
        spec_path, frame = innermost
        func = _frame_function(spec_path, frame, block)
        inflicted = exc_type in _UNCONDITIONAL_SELF_INFLICTED
        own_arity = False
        if exc_type == "TypeError" and not inflicted:
            arity = _ARITY_RE.search(message)
            # The message names only the function, so a method `sweep` in the spec
            # file must not excuse a failing call to the real `supervisor.sweep`.
            own_arity = bool(arity and _spec_defines(spec_path, arity.group(1))
                             and _calls_bare(spec_path, frame["line"], arity.group(1)))
            inflicted = own_arity
        if not inflicted:
            inflicted = exc_type in _HELPER_FAULT_TYPES and not func.startswith("test_")
        if not inflicted:
            continue
        reason = (f"self-inflicted {exc_type} in {spec_path}:{frame['line']} ({func}); "
                  "the code under test was never reached")
        records.append({
            "unit": block["unit"],
            "file": os.path.basename(spec_path),
            "scope": "module" if block.get("collecting") else "unit",
            "reason": reason,
            # Read by spec-tests-preflight.py, which trusts fewer of these.
            "exc": exc_type,
            "line": frame["line"],
            "arity": own_arity,
            "message": message,
        })
    return records


def self_inflicted_faults(output: str, spec_dir_path: str) -> dict[str, str]:
    """``{unit name: reason}`` for failures raised in the spec test's own code.

    Same unit keys as `harness_defects`. A failure is self-inflicted only when
    every traceback frame is either under the spec dir or outside the repo
    (stdlib / site-packages) — a frame inside the repo being verified but
    outside the spec dir means the code under test was reached — AND one of:
    an unconditionally self-inflicted type, an arity TypeError naming a
    callable the spec file defines, or a helper-typed crash whose innermost
    spec-file frame is a non-`test_` function. A collection error is keyed by
    the module file it names."""
    found: dict[str, str] = {}
    for record in _self_inflicted_records(output, spec_dir_path):
        found.setdefault(record["unit"], record["reason"])
    return found


def unselected_executed(output: str, selected: list[str]) -> list[str]:
    """Executed items that were NOT selected — the c:0 violation, if any.

    The deselect list is derived from an AST walk; if that walk misses how
    pytest really collects a file, a docstring-less test would run anyway. This
    is the check that turns that silent violation into a loud failure."""
    allowed = {_base_nodeid(nodeid) for nodeid in selected}
    return sorted({item for item in executed_items(output) if item not in allowed})


def deselected_count(output: str) -> int:
    """The deselected count pytest reported, or 0.

    The largest match wins. In a joint run every mention (the header and the
    closing total) carries the same count, so largest == that count. In merged
    per-file output each block reports its own count and the synthesized total
    reports the SUM, which is >= every block — so the largest is the run's
    total, not merely the first file's."""
    counts = [int(match.group(1)) for match in _DESELECTED_RE.finditer(output)]
    return max(counts) if counts else 0


# ── evaluation ──────────────────────────────────────────────────────────────

def evaluate(run_dir: str, log) -> dict:
    """Run the spec-tests gate for one run dir. Writes only to ``log``."""
    path = spec_dir(run_dir)
    files = spec_files(path)
    result: dict = {
        "spec_dir": path,
        "files": files,
        "selected": [],
        "deselected": [],
        "tampered": [],
        "failures": [],
        # Always present, on every early-return path too: an operator reading
        # the payload must never have to guess whether the scan ran.
        "harness_defects": [],
        "author_node_end": None,
        "deselected_reported": 0,
        "rc": None,
        "timed_out": False,
        "timeout_s": None,
        "note": None,
        "error": None,
        "checks": [],
        "pass": False,
    }

    # Deletion first: it needs no timestamp, only the author's own record, and a
    # suite emptied by deletion must not reach the "no spec tests" pass below.
    outputs = author_outputs(run_dir)
    manifest = author_manifest(outputs)
    present = {os.path.basename(name) for name in watched_files(path)}
    missing = [name for name in (manifest or []) if name not in present]
    result["manifest"] = manifest
    result["missing"] = missing
    if missing:
        result["error"] = ("spec tests deleted after authoring: " + ", ".join(missing)
                           + f" (listed in the {AUTHOR_NODE} reply's `Spec tests written:`"
                           " manifest, absent from spec-tests/)")
        result["checks"] = [_fail(
            "tamper-detection",
            "every spec test the author reported writing is still present",
            result["error"])]
        return result

    if not files:
        # Nothing to run. The one thing left to rule out is a reply rewritten to
        # drop its manifest — checkable only when the node_end is on record.
        late: list[str] = []
        if outputs:
            author_end, err = author_node_end(run_dir)
            if not err:
                late = tampered_files({os.path.basename(p): p for p in outputs}, author_end)
        if late:
            result["tampered"] = late
            result["error"] = ("spec test author's reply modified after authoring: "
                               + ", ".join(late))
            result["checks"] = [_fail(
                "tamper-detection",
                "the author's reply was not modified after the author node ended",
                result["error"])]
            return result
        result["note"] = "no spec tests authored"
        result["pass"] = True
        result["checks"] = [_note_check(result["note"])]
        return result

    author_end, err = author_node_end(run_dir)
    if err:
        result["error"] = f"cannot establish {AUTHOR_NODE} node_end: {err}"
        result["checks"] = [_fail(
            "tamper-detection",
            f"the {AUTHOR_NODE} node_end timestamp is readable from run_events",
            result["error"])]
        return result
    result["author_node_end"] = author_end
    fenced = {name: os.path.join(path, name) for name in watched_files(path)}
    fenced.update({os.path.basename(p): p for p in outputs})
    late = tampered_files(fenced, author_end)
    result["tampered"] = late
    if late:
        result["error"] = ("spec tests modified after authoring: " + ", ".join(late)
                           + f" (mtime later than {AUTHOR_NODE} node_end {int(author_end)})")
        result["checks"] = [_fail(
            "tamper-detection",
            "no spec test file was modified after the author node ended",
            result["error"])]
        return result

    selected, deselected, unparsable = classify(files, path)
    result["selected"] = selected
    result["deselected"] = deselected
    if unparsable:
        result["error"] = "spec test file(s) do not parse: " + ", ".join(unparsable)
        result["checks"] = [_fail("spec-tests-parse", "every spec test file parses",
                                  result["error"])]
        # A file the AUTHOR wrote that does not even parse is unsatisfiable by
        # any implementation, exactly like a self-inflicted traceback — so it
        # abstains instead of refuting. The test still fails closed (no pass)
        # and the parse check is still red; only the verdict envelope changes.
        reasons = {name: _parse_error_reason(os.path.join(path, name))
                   for name in unparsable}
        if all(reasons.values()):
            failures = [{"test": name, "kickoff": "", "harness_defect": reasons[name]}
                        for name in unparsable]
            result["failures"] = failures
            result["harness_defects"] = list(unparsable)
            result["all_harness_defects"] = True
            report = os.path.join(run_dir, SPEC_DEFECT_REPORT_NAME)
            if not os.path.exists(report):
                try:
                    with open(report, "x", encoding="utf-8") as fh:
                        fh.write(_harness_defect_report(failures))
                except OSError:
                    pass  # a failed write must never change the gate verdict
            result["harness_defect_report"] = report
        return result

    # Static import-time surgery scan. Reported, never gating: isolation makes a
    # hit harmless, but the author should still stop writing it.
    surgery = import_time_surgery(path)
    for _name, _descriptions in surgery.items():
        for _description in _descriptions:
            log.write(f"[spec-isolation] {_name}:{_description}\n")
    log.flush()

    if not selected:
        result["error"] = ("no spec test declares a `Kickoff:` clause "
                           f"({len(deselected)} deselected): nothing to verify")
        result["checks"] = [_fail(
            "kickoff-docstrings",
            "at least one spec test function quotes the kickoff clause it checks",
            result["error"])]
        return result

    # The declared probe set, written BEFORE the suite runs, so the split is on
    # record whether or not this gate goes on to pass.
    try:
        probes = probe_manifest(path, selected)
    except ValueError as exc:
        # A malformed `Held-out:` line must not escape as a traceback: the
        # verifier owes its caller one JSON verdict, and a crash reads as an
        # engine fault rather than a spec-test defect a person can fix.
        result["error"] = str(exc)
        result["checks"] = [_fail(
            "held-out-marker",
            "every `Held-out:` line in a spec test docstring reads yes or no",
            str(exc))]
        return result
    result["probes"] = public_probes(probes)
    write_probe_manifest(run_dir, probes, log)
    result["held_out"] = held_out_note(probes)
    split_error = held_out_bounds_violation(probes)
    if split_error:
        result["error"] = split_error
        result["checks"] = [_fail(
            "held-out-bounds",
            "at most half of the declared probes are held out",
            split_error)]
        return result

    timeout, terr = spec_timeout()
    if terr:
        result["error"] = terr
        result["checks"] = [_fail("spec-tests-run", "the spec suite runs under a valid timeout",
                                  terr)]
        return result
    result["timeout_s"] = timeout

    # Deselect by the nodeids pytest itself reports, not only the walk's: an item
    # the walk missed is refused instead of run. The walked nodeids ride along as
    # extra prefixes (an unmatched prefix is inert), so a preflight that yields
    # nothing still deselects every unmarked test the walk found.
    collected, collect_timed_out = collect_nodeids(path, timeout)
    if collect_timed_out:
        result["timed_out"] = True
        result["error"] = f"spec suite collection timed out after {timeout}s"
        result["checks"] = [_fail("spec-tests-run", f"the spec suite finishes within {timeout}s",
                                  result["error"])]
        return result
    exact_deselect, unclassified = deselect_targets(collected, selected, deselected)
    result["deselected_unclassified"] = unclassified
    targets = list(dict.fromkeys(exact_deselect + deselected))

    # `--deselect` is a PREFIX match, so a deselected `test_x` also matches a
    # selected `test_x_extra`: that would silently skip a marked test. Refuse
    # instead of certifying a suite that quietly ran less than it reported.
    shadowed = shadowed_selections(selected, targets)
    if shadowed:
        result["error"] = ("a deselected spec test name is a prefix of a selected one: "
                           + "; ".join(shadowed))
        result["checks"] = [_fail(
            "deselect-precision",
            "deselecting an unmarked spec test does not also match a marked one",
            result["error"])]
        return result

    # Bare unit names, because that is all pytest's failure headers carry: a
    # header reads `___ test_x ___`, never `test_a.py::test_x`. `_unit_key` also
    # drops the `[case-id]` a parametrized case appends, so every case inherits
    # the function's mark. Two modules reusing one test name over-withholds —
    # the visible one is hidden too — which is the safe direction: it costs the
    # implementer evidence, never gives it the answer.
    withheld = {_unit_key(probe["id"]) for probe in probes if probe.get("held_out")}
    rc, timed_out, output = run_spec_tests(path, targets, timeout, log, withheld)
    result["rc"] = rc
    result["timed_out"] = timed_out
    result["deselected_reported"] = deselected_count(output)
    # `_run_pytest` returns rc=None only when pytest could not be started, and a
    # timeout is cancelled. A suite that never launched judged nothing, so it is
    # a toolchain abstention, not a refutation (mini_ork/verify/pm.py).
    if rc is None and not timed_out:
        result["failure_kind"] = "toolchain"

    if timed_out:
        result["error"] = f"spec suite timed out after {timeout}s"
        result["checks"] = [_fail("spec-tests-run", f"the spec suite finishes within {timeout}s",
                                  result["error"])]
        return result

    offenders = unselected_executed(output, selected)
    if offenders:
        result["error"] = ("a spec test without a `Kickoff:` docstring was executed: "
                           + ", ".join(offenders))
        result["checks"] = [_fail(
            "kickoff-docstrings",
            "spec tests without a Kickoff: docstring are never executed",
            result["error"])]
        return result

    exceptions = failure_exceptions(output)
    for nodeid in failed_items(output, selected):
        # A held-out probe still counts in the verdict — it is in `failures`
        # and still reds `spec-tests-pass` — but its clause is WITHHELD from the
        # evidence the implementer's revise round reads. That is the whole
        # point of the split: the implementer must satisfy probes it cannot
        # read the answers to.
        is_held_out = _unit_key(nodeid) in withheld
        failure: dict = {"test": nodeid,
                         "kickoff": "" if is_held_out else kickoff_quote(path, nodeid)}
        if is_held_out:
            # A held-out probe contributes its nodeid and nothing else. The
            # pytest exception text carries the assertion's expected values —
            # `assert got == 42` is the requirement, in the clear — so the same
            # split that withholds the clause has to withhold the error too.
            # `harness_defect` is still attached below: that names a defect in
            # the TEST, not in the requirement, and RB-18 needs it to stop the
            # revise rounds instead of burning them.
            failure["held_out"] = True
        else:
            error = exceptions.get(_unit_key(nodeid))
            if error:
                failure["error"] = error
        result["failures"].append(failure)

    harness = harness_defects(output)
    # Faults the spec test inflicts on itself (a helper called with the wrong
    # arity, a crash inside a non-`test_` helper, a NameError typo) are the
    # same kind of unsatisfiable failure, just not pytest usage errors — layer
    # them on WITHOUT re-marking a unit `harness_defects` already caught, and
    # only for the spec file the failure actually came from: two files may
    # reuse a test name, and a reason from one must never excuse the other.
    self_records = _self_inflicted_records(output, path)
    for failure in result["failures"]:
        key = _unit_key(failure["test"])
        defect = harness.get(key)
        if not defect:
            file_name = _file_of_nodeid(failure["test"])
            for record in self_records:
                if record["file"] != file_name:
                    continue
                if record["scope"] == "module" or record["unit"] == key:
                    defect = record["reason"]
                    break
        if defect:
            failure["harness_defect"] = defect
    result["harness_defects"] = sorted(
        failure["test"] for failure in result["failures"] if failure.get("harness_defect"))

    # When EVERY failure is a spec-test usage error the suite is unsatisfiable:
    # no implementation can pass it, so the run must reach a person instead of
    # spending its revise rounds. RB-18 (`mini_ork/cli/execute.py`) stops the
    # rounds as soon as this file exists. A mixed suite is labelled only — the
    # implementer is told which failures not to chase, but a real refutation
    # still gates the run.
    # Import-time surgery is advisory, never a defect report of its own: the
    # existence of spec-test-defect.md is what makes RB-18 stop the revise
    # rounds, so filing it for a surgery hit beside a *real* refutation would
    # end the budget of a run whose implementer could still fix the bug. Hits on
    # a failing file therefore go to their own file, which RB-18 does not read;
    # they ride in the defect report only when that report is filed anyway
    # (every failure is a harness defect). A pre-existing report is never
    # touched (the byte-for-byte rule in
    # `tests/unit/test_spec_tests_harness_defects.py`).
    failing_files = {failure["test"].partition("::")[0] for failure in result["failures"]}
    surgery_hits = {name: descriptions for name, descriptions in surgery.items()
                    if name in failing_files}
    if surgery_hits:
        result["import_time_surgery"] = surgery_hits
        advisory = os.path.join(run_dir, SPEC_ISOLATION_REPORT_NAME)
        try:
            with open(advisory, "w", encoding="utf-8") as fh:
                fh.write(_isolation_report(result["failures"], surgery_hits))
            result["isolation_report"] = advisory
        except OSError:
            pass  # a failed write must never change the gate verdict

    all_harness_defects = (bool(result["failures"])
                           and all(f.get("harness_defect") for f in result["failures"]))
    # Read by `_normal` to shape the payload as an abstention: the suite
    # measured nothing about the change, so it must withhold the tree.
    result["all_harness_defects"] = all_harness_defects
    if all_harness_defects:
        report = os.path.join(run_dir, SPEC_DEFECT_REPORT_NAME)
        if not os.path.exists(report):
            try:
                body = _harness_defect_report(result["failures"])
                if surgery_hits:
                    body += "\n" + _surgery_report_section(surgery_hits)
                with open(report, "x", encoding="utf-8") as fh:
                    fh.write(body)
            except OSError:
                pass  # a failed write must never change the gate verdict
        result["harness_defect_report"] = report

    checks = [
        {"name": "tamper-detection",
         "expected": "no spec test file was modified after the author node ended",
         "actual": (f"all {len(fenced)} file(s) predate {AUTHOR_NODE} node_end "
                    f"{int(author_end)}; {_manifest_actual(manifest)}"),
         "pass": True, "gating": True},
        {"name": "kickoff-docstrings",
         "expected": "every executed spec test declares a Kickoff: clause",
         "actual": (f"{len(selected)} selected, {len(deselected)} deselected"
                    + (" (" + ", ".join(deselected) + ")" if deselected else "")
                    + (f"; {len(unclassified)} collected item(s) the walk could not "
                       "classify were refused: " + ", ".join(unclassified)
                       if unclassified else "")),
         "pass": True, "gating": True},
        {"name": "spec-tests-pass",
         "expected": "pytest exits 0 over the selected spec tests",
         "actual": _pass_actual(rc, result["failures"]),
         "pass": rc == 0, "gating": True},
        # Informational: the split is the AUTHOR's call, and declaring none is
        # reported rather than punished. Only over-applying it reds the gate,
        # and that happens before the suite runs.
        {"name": "held-out-split",
         "expected": "at most half of the declared probes are held out",
         "actual": result["held_out"],
         "pass": True, "gating": False},
    ]
    result["checks"] = checks
    result["pass"] = all(c["pass"] for c in checks if c["gating"])
    return result


def _manifest_actual(manifest: list[str] | None) -> str:
    if manifest is None:
        return ("the author's reply carries no `Spec tests written:` manifest, "
                "so a deleted spec test is not detectable")
    return f"all {len(manifest)} file(s) in the author's manifest are present"


def _failure_clause(failure: dict) -> str:
    """One failing test as the hint's detail and `NEEDS-CHANGE.md` will read it.

    The exception comes before the kickoff quote because the detail is
    truncated downstream, and a test that died before asserting says nothing
    about the change the operator is being asked to revise."""
    parts = [failure["test"]]
    if failure.get("harness_defect"):
        parts.append(f"[harness defect: {failure['harness_defect']}]")
    elif failure.get("error"):
        parts.append(f"[{failure['error']}]")
    if failure.get("held_out"):
        # Say that a clause is being withheld, never what it says: the
        # implementer must know the probe is a real requirement it cannot
        # read, not one it can ignore.
        parts.append("[held-out clause withheld]")
    elif failure["kickoff"]:
        parts.append(f"← {failure['kickoff']}")
    return " ".join(parts)


def _harness_defect_report(failures: list[dict]) -> str:
    """The report RB-18 reads; every failure named in it is a spec-test defect."""
    lines = [
        "# Spec-test defect (detected by the spec-tests verifier)",
        "",
        ("These spec tests fail with a pytest usage error inside the test code itself; "
         "no implementation can make them pass. A person should fix the spec tests and "
         "re-measure. They say nothing about the implementation."),
        "",
    ]
    for failure in failures:
        bullet = f"- `{failure['test']}` — {failure['harness_defect']}"
        if failure.get("kickoff"):
            bullet += f" — {failure['kickoff']}"
        lines.append(bullet)
    return "\n".join(lines) + "\n"


def _isolation_report(failures: list[dict], hits: dict[str, list[str]]) -> str:
    """The advisory written when a failing spec file performs import-time surgery.

    Deliberately NOT `spec-test-defect.md`: RB-18 ends the revise rounds when
    that file exists, and these failures may be real refutations the
    implementer can still fix. The bullets name each failing test and quote a
    harness defect or the pytest exception when one is available (a held-out
    probe carries neither); the surgery hits follow."""
    lines = [
        "# Spec-test isolation advisory (spec-tests verifier)",
        "",
        ("A failing spec file performs import-time module surgery. Each spec file "
         "runs in its own pytest process, so the surgery cannot leak into another "
         "file's verdict; the failures below are still judged on their own."),
        "",
    ]
    for failure in failures:
        bullet = f"- `{failure['test']}`"
        if failure.get("harness_defect"):
            bullet += f" — harness defect: {failure['harness_defect']}"
        elif failure.get("error"):
            bullet += f" — {failure['error']}"
        if failure.get("kickoff"):
            bullet += f" — {failure['kickoff']}"
        lines.append(bullet)
    return "\n".join(lines) + "\n\n" + _surgery_report_section(hits)


def _surgery_report_section(hits: dict[str, list[str]]) -> str:
    """The `## Import-time module surgery` section appended to the defect file."""
    lines = [
        "## Import-time module surgery",
        "",
        "These spec files mutate `sys.modules` / `sys.path` or reload a module at "
        "import time. Each file now runs in its own pytest process, so the "
        "surgery is harmless to the verdict, but the author should remove it.",
        "",
    ]
    for name in sorted(hits):
        lines.append(f"- `{name}`")
        for description in hits[name]:
            # `description` is `<line> <message>`; render it as a readable bullet.
            line_no, _, message = description.partition(" ")
            lines.append(f"  - line {line_no}: {message}" if message
                         else f"  - {description}")
    return "\n".join(lines) + "\n"


def _pass_actual(rc, failures: list[dict]) -> str:
    if rc == 0:
        return "rc=0"
    detail = "; ".join(_failure_clause(f) for f in failures)
    return f"rc={rc}" + (f"; failing: {detail}" if detail else "")


def _fail(name: str, expected: str, actual: str) -> dict:
    return {"name": name, "expected": expected, "actual": actual,
            "pass": False, "gating": True}


def _note_check(note: str) -> dict:
    return {"name": "spec-tests-authored",
            "expected": "the run has spec tests to verify",
            "actual": note, "pass": True, "gating": False}


# ── entry point ─────────────────────────────────────────────────────────────

def _normal(run_dir: str) -> int:
    evidence = os.path.join(run_dir, EVIDENCE_NAME)
    json_path = os.path.join(run_dir, JSON_NAME)
    tsv_path = os.path.join(run_dir, CHECKS_TSV_NAME)
    with open(evidence, "w", encoding="utf-8") as log:
        log.write(f"# {NAME} evidence — run {run_dir}\n")
        result = evaluate(run_dir, log)
        log.write(f"spec dir: {result['spec_dir']}\n")
        log.write(f"files: {', '.join(result['files']) or '(none)'}\n")
        log.write(f"selected: {', '.join(result['selected']) or '(none)'}\n")
        log.write(f"deselected: {', '.join(result['deselected']) or '(none)'}\n")
        manifest = result["manifest"]
        log.write("author manifest: " + ("(absent)" if manifest is None
                                          else ", ".join(manifest) or "none") + "\n")
        if result["note"]:
            log.write(f"note: {result['note']}\n")
        if result["error"]:
            log.write(f"error: {result['error']}\n")
        for failure in result["failures"]:
            log.write(f"failure: {failure['test']}\n")
            if failure["kickoff"]:
                log.write(f"  kickoff: {failure['kickoff']}\n")
        log.write(f"pass: {bool(result['pass'])}\n")

    checks = result["checks"]
    failed = [c["name"] for c in checks if not c["pass"] and c["gating"]]
    reasons = [f"{c['name']} failed: {c['actual']}" for c in checks
               if not c["pass"] and c["gating"]]
    with open(tsv_path, "w", encoding="utf-8") as tsv:
        for check in checks:
            tsv.write(f"{check['name']}\t{check['actual']}\t"
                      f"{'true' if check['pass'] else 'false'}\n")

    payload: dict = {
        "verifier": NAME,
        "pass": bool(result["pass"]),
        "verdict": "pass" if result["pass"] else "fail",
        "evidence_path": evidence,
        "spec_dir": result["spec_dir"],
        "files": result["files"],
        "selected": result["selected"],
        "deselected": result["deselected"],
        "deselected_reported": result["deselected_reported"],
        "tampered": result["tampered"],
        "manifest": result["manifest"],
        "missing": result["missing"],
        "failures": result["failures"],
        # The declared probe set and its split. Held-out clauses are redacted
        # here (see `public_probes`): this file is named by the revise evidence,
        # so anything in it is reachable by the implementer. The full set,
        # clauses included, is `<run_dir>/acceptance-probes.json` — an audit
        # record the revise text never points at. `held_out` is the honest
        # one-line split summary, including "no split declared".
        "probes": result.get("probes", []),
        "held_out": result.get("held_out", ""),
        # Unit names (the keys the classifier returns), not nodeids: the
        # payload is what an operator reads to see WHICH tests are broken. The
        # evidence record keeps the nodeid form in `result["harness_defects"]`.
        "harness_defects": sorted(_unit_key(t) for t in result["harness_defects"]),
        "author_node_end": result["author_node_end"],
        "rc": result["rc"],
        "timed_out": result["timed_out"],
        "checks": checks,
        "checks_run": [c["name"] for c in checks],
        "failed_checks": failed,
        "reasons": reasons,
        # `diagnose.py` reads a single `reason`/`summary` string for the failure
        # detail; `reasons` alone would leave a diagnosis without one.
        "reason": "; ".join(reasons) or ("all checks passed" if result["pass"] else ""),
    }
    if result["note"]:
        payload["note"] = result["note"]
    if result["error"]:
        payload["error"] = result["error"]
    if result.get("failure_kind"):
        payload["failure_kind"] = result["failure_kind"]
    if result.get("all_harness_defects"):
        # Every failure is a defect in the spec test's own code, so the suite
        # could not judge the change: this is an abstention, not a refutation.
        # `pass` stays False and the exit code stays today's (1) for a failing
        # suite; only the verdict envelope changes so the run keeps its tree.
        payload["verdict"] = "unverified"
        payload["status"] = "unverified"
        payload["failure_kind"] = "harness"
    if result.get("harness_defect_report"):
        payload["harness_defect_report"] = result["harness_defect_report"]
    # The executor copies its captured stdout over verifier_spec-tests.json
    # (`execute_handlers._handle_verifier`), so stdout — not this file — is what
    # the engine reads back. Serialize ONCE and use that same text for both, so
    # the two copies cannot drift. Writing the file too keeps the verifier
    # self-contained for hand-runs and for the unit tests.
    blob = json.dumps(payload, indent=2)
    with open(json_path, "w", encoding="utf-8") as fh:
        fh.write(blob + "\n")
    sys.stdout.write(blob + "\n")
    return 0 if payload["pass"] else 1


def main(argv: list[str]) -> int:
    run_dir = (os.environ.get("MINI_ORK_RUN_DIR") or "").strip()
    if not run_dir:
        sys.stderr.write(f"{NAME}: MINI_ORK_RUN_DIR is not set\n")
        return 1
    return _normal(run_dir)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
