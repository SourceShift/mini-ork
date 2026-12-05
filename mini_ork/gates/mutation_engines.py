"""mutation_engines — polyglot suite adequacy via native mutation engines.

``suite_adequacy`` measures only Python: a JS/TS, Rust or Go change keeps an
UNAUDITED green because no ``.py`` file is in scope. This module delegates such
a change to the mature native engines that already scope mutation to a diff and
write machine-readable reports:

* StrykerJS — ``reports/mutation/mutation.json`` (mutation-testing-report-schema)
* cargo-mutants — ``mutants.out/outcomes.json``
* gremlins — a JSON file supplied with ``--output``

Each report is normalised to suite_adequacy's own accounting (``killed`` /
``survived`` / ``invalid`` / ``excluded``) so the existing honest rules carry
over unchanged: timeouts, compile errors and runtime errors are ``invalid``
(never kills), an engine that judged nothing is ``UNVERIFIED``, and a binary
that is not installed is ``NOT_APPLICABLE`` with the reason recorded.

Standard library only; ``from __future__ import annotations``. ``MIN_VALID``
is imported lazily from :mod:`mini_ork.gates.suite_adequacy` inside the one
function that needs it, because that module imports this one lazily in turn.

Knob: ``MO_SUITE_ADEQUACY_POLYGLOT`` — ``shadow`` (default) records the result
without changing a verdict; ``1``/``enforce`` lets it replace the verdict;
``0``/``off`` disables it. See :func:`mini_ork.verify.knobs.mode`.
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

from mini_ork.verify import knobs

__all__ = [
    "POLYGLOT_ENV",
    "ENGINES",
    "LANG_OF_SUFFIX",
    "mode",
    "normalise_stryker",
    "normalise_cargo_mutants",
    "normalise_gremlins",
    "run_engine",
    "audit_polyglot",
]

#: ``shadow`` (default) | ``1`` / ``enforce`` | ``0`` / ``off``.
POLYGLOT_ENV = "MO_SUITE_ADEQUACY_POLYGLOT"

ENGINES = ("stryker", "cargo-mutants", "gremlins")

LANG_OF_SUFFIX = {
    ".js": "stryker",
    ".jsx": "stryker",
    ".ts": "stryker",
    ".tsx": "stryker",
    ".mjs": "stryker",
    ".cjs": "stryker",
    ".rs": "cargo-mutants",
    ".go": "gremlins",
}

_STRYKER_STATUS = {
    "Killed": "killed",
    "Survived": "survived",
    "NoCoverage": "survived",
    "Timeout": "invalid",
    "CompileError": "invalid",
    "RuntimeError": "invalid",
    "Ignored": "excluded",
    "Pending": "excluded",
}

_CARGO_STATUS = {
    "CaughtMutant": "killed",
    "MissedMutant": "survived",
    "Timeout": "invalid",
    "Unviable": "invalid",
    "Success": "excluded",
}

_GREMLINS_STATUS = {
    "KILLED": "killed",
    "LIVED": "survived",
    "NOT COVERED": "survived",
    "TIMED OUT": "invalid",
    "NOT VIABLE": "invalid",
    "SKIPPED": "excluded",
    "RUNNABLE": "excluded",
}

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


# ─────────────────────────────────────────────────────────────────────────────
# Mode
# ─────────────────────────────────────────────────────────────────────────────

def mode(environ=None) -> str:
    """Resolve ``MO_SUITE_ADEQUACY_POLYGLOT`` to ``off``/``shadow``/``enforce``.

    Unset or blank is ``shadow`` (measure, never block); an unrecognised token
    also falls back to ``shadow``, with the shared knob parser's one-time
    warning.
    """
    src = os.environ if environ is None else environ
    return knobs.mode(POLYGLOT_ENV, src.get(POLYGLOT_ENV), "shadow")


def _min_valid() -> int:
    """``suite_adequacy.MIN_VALID``, imported lazily to avoid a cycle."""
    from mini_ork.gates.suite_adequacy import MIN_VALID

    return MIN_VALID


# ─────────────────────────────────────────────────────────────────────────────
# Normalisers — pure report -> accounting conversions
# ─────────────────────────────────────────────────────────────────────────────

def _blank() -> dict:
    return {
        "killed": 0,
        "survived": 0,
        "invalid": 0,
        "excluded": 0,
        "by_status": {},
        "survivors": [],
    }


def _record(counts, status, outcome, survivor=None):
    """Count one mutant under ``status`` and its ``outcome`` bucket.

    ``status`` is preserved verbatim in ``by_status`` (an unknown status is
    therefore counted, never folded into ``killed``), and every survivor is
    appended to the survivor list.
    """
    key = status if isinstance(status, str) and status else "Unknown"
    counts["by_status"][key] = counts["by_status"].get(key, 0) + 1
    counts[outcome] += 1
    if outcome == "survived" and survivor is not None:
        counts["survivors"].append(survivor)


def normalise_stryker(report: dict) -> dict:
    """Normalise a Stryker ``mutation.json`` report.

    ``Killed`` is a kill; ``Survived``/``NoCoverage`` are survivals;
    ``Timeout``/``CompileError``/``RuntimeError`` are invalid; ``Ignored``/
    ``Pending`` and anything unexpected are excluded.
    """
    counts = _blank()
    files = report.get("files") if isinstance(report, dict) else None
    if not isinstance(files, dict):
        return counts
    for path, entry in files.items():
        mutants = entry.get("mutants") if isinstance(entry, dict) else None
        if not isinstance(mutants, list):
            continue
        for mutant in mutants:
            if not isinstance(mutant, dict):
                mutant = {}
            status = mutant.get("status", "Unknown")
            outcome = _STRYKER_STATUS.get(status, "excluded")
            survivor = None
            if outcome == "survived":
                location = mutant.get("location")
                location = location if isinstance(location, dict) else {}
                start = location.get("start")
                start = start if isinstance(start, dict) else {}
                survivor = {
                    "file": path,
                    "line": start.get("line"),
                    "mutator": mutant.get("mutatorName"),
                    "id": mutant.get("id"),
                }
            _record(counts, status, outcome, survivor)
    return counts


def _cargo_survivor(outcome: dict, index: int) -> dict:
    """Best-effort file/line for a cargo-mutants survivor.

    Real ``outcomes.json`` rows carry the mutant under
    ``{"scenario": {"Mutant": {"file": ..., "span": {"start": {"line": ...}}}}}``;
    older/alternative shapes (``mutants`` list, ``File``/``Line``, ``location``)
    are still accepted so the extractor never raises on a future report format.
    """
    scenario = outcome.get("scenario")
    scenario = scenario if isinstance(scenario, dict) else {}
    mutant = scenario.get("Mutant")
    mutant = mutant if isinstance(mutant, dict) else {}
    span = mutant.get("span")
    span = span if isinstance(span, dict) else {}
    start = span.get("start")
    start = start if isinstance(start, dict) else {}

    mutants = scenario.get("mutants")
    first = mutants[0] if isinstance(mutants, list) and mutants else {}
    first = first if isinstance(first, dict) else {}
    location = first.get("location")
    location = location if isinstance(location, dict) else {}

    line = start.get("line")
    if line is None:
        line = first.get("line")
    if line is None:
        line = scenario.get("Line")
    if line is None:
        line = location.get("line")
    return {
        "file": mutant.get("file") or first.get("file")
        or scenario.get("File") or location.get("file"),
        "line": line,
        "mutator": mutant.get("replacement") or first.get("mutator")
        or scenario.get("mutator") or outcome.get("summary"),
        "id": first.get("number", index),
    }


def normalise_cargo_mutants(report: dict) -> dict:
    """Normalise a cargo-mutants ``outcomes.json`` report.

    ``CaughtMutant`` is a kill; ``MissedMutant`` a survival; ``Timeout`` and
    ``Unviable`` are invalid; ``Success`` (the baseline) and anything unexpected
    are excluded.
    """
    counts = _blank()
    outcomes = report.get("outcomes") if isinstance(report, dict) else None
    if not isinstance(outcomes, list):
        return counts
    for index, outcome_row in enumerate(outcomes):
        if not isinstance(outcome_row, dict):
            outcome_row = {}
        status = outcome_row.get("summary", "Unknown")
        outcome = _CARGO_STATUS.get(status, "excluded")
        survivor = None
        if outcome == "survived":
            survivor = _cargo_survivor(outcome_row, index)
        _record(counts, status, outcome, survivor)
    return counts


def _gremlins_entries(report):
    """Yield ``(mutation, default_file)`` from either gremlins report shape.

    Gremlins writes ``files: [{file_name, mutations: [...]}]``; some report
    versions (and the fixture used in the kickoff) use a flat top-level
    ``mutations`` list. Both are accepted so a real report never normalises to
    zero mutants.
    """
    if not isinstance(report, dict):
        return
    flat = report.get("mutations")
    if isinstance(flat, list):
        for mutation in flat:
            yield mutation, None
    files = report.get("files")
    if isinstance(files, list):
        for entry in files:
            if not isinstance(entry, dict):
                continue
            default_file = entry.get("file_name") or entry.get("file")
            rows = entry.get("mutations")
            if isinstance(rows, list):
                for mutation in rows:
                    yield mutation, default_file


def normalise_gremlins(report: dict) -> dict:
    """Normalise a gremlins JSON report.

    ``KILLED`` is a kill; ``LIVED``/``NOT COVERED`` survive; ``TIMED OUT``/
    ``NOT VIABLE`` are invalid; ``SKIPPED``/``RUNNABLE`` and anything unexpected
    are excluded. Accepts both the flat ``mutations`` list and the real
    ``files[].mutations[]`` nesting (``file_name``/``line``/``type``/``status``).
    A ``baseline_verified: false`` report must be treated as UNVERIFIED by the
    caller; normalisation itself still counts what it sees.
    """
    counts = _blank()
    for mutation, default_file in _gremlins_entries(report):
        if not isinstance(mutation, dict):
            mutation = {}
        status = mutation.get("status", "Unknown")
        outcome = _GREMLINS_STATUS.get(status, "excluded")
        survivor = None
        if outcome == "survived":
            survivor = {
                "file": mutation.get("file") or default_file,
                "line": mutation.get("line"),
                "mutator": mutation.get("mutator") or mutation.get("type"),
                "id": mutation.get("id"),
            }
        _record(counts, status, outcome, survivor)
    return counts


# ─────────────────────────────────────────────────────────────────────────────
# Runner plumbing
# ─────────────────────────────────────────────────────────────────────────────

def _engine_result(engine, status, reason, argv, rc, normalised=None) -> dict:
    """The runner's return shape: identity plus a normalised accounting.

    The counts are merged at the top level (what callers use) and repeated
    under ``normalised`` for readers that prefer it nested.
    """
    counts = _blank() if normalised is None else normalised
    result = {
        "engine": engine,
        "status": status,
        "reason": reason,
        "argv": list(argv or []),
        "rc": rc,
    }
    for key in ("killed", "survived", "invalid", "excluded", "by_status",
                "survivors"):
        result[key] = counts[key]
    result["normalised"] = {key: counts[key] for key in counts}
    return result


def _read_json(path):
    """Parse ``path`` as JSON, returning ``None`` on any read/parse failure."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, TypeError):
        return None


def _snapshot_files(root):
    """Relative file paths under ``root``, or ``None`` when it is absent."""
    if not os.path.isdir(root):
        return None
    out = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            out.add(os.path.relpath(os.path.join(dirpath, name), root))
    return out


def _cleanup_tree(root, before):
    """Remove what a run wrote under ``root``, preserving a pre-existing tree.

    ``before is None`` means the run created the tree; remove it wholesale.
    Otherwise delete only files absent from the snapshot, then prune the
    directories that became empty, so a pre-existing ``reports/`` or
    ``mutants.out/`` (and its files) survives and ``git status`` is unchanged.
    """
    if not os.path.isdir(root):
        return
    if before is None:
        shutil.rmtree(root, ignore_errors=True)
        return
    after = _snapshot_files(root) or set()
    for rel in sorted(after - before, reverse=True):
        try:
            os.remove(os.path.join(root, rel))
        except OSError:
            pass
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        if dirpath == root:
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass


def _stash_report(report_path):
    """Move a pre-existing report aside, returning ``(restore, is_fresh)``.

    Stryker's exit 1 is ambiguous: it means either an unmet
    ``thresholds.break`` (report written) or a failed initial test run / config
    error (no report). A report left in ``reports/mutation/mutation.json`` from
    an earlier local run would then be mistaken for evidence about *this* run.
    Read the old bytes, remove the file, and put it back afterwards so the
    report the caller reads can only have been written by this run and a
    pre-existing file survives byte-for-byte (``git status`` unchanged).
    ``is_fresh`` is false when the old report could not be moved out of the
    way; a report then present on disk cannot be attributed to this run.
    """
    if not os.path.isfile(report_path):
        return (lambda: None), True
    try:
        with open(report_path, "rb") as fh:
            prior = fh.read()
        os.remove(report_path)
    except OSError:
        return (lambda: None), False

    def restore():
        try:
            os.makedirs(os.path.dirname(report_path), exist_ok=True)
            with open(report_path, "wb") as fh:
                fh.write(prior)
        except OSError:
            pass

    return restore, True


def _run_subprocess(argv, repo, timeout_s):
    """Run ``argv`` in ``repo``; returns ``(rc, timed_out)``.

    A spawn failure is reported as ``(None, False)`` so callers can treat it
    as a missing/unrunnable engine rather than raising.
    """
    try:
        proc = subprocess.run(
            argv,
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return None, True
    except OSError:
        return None, False
    return proc.returncode, False


def _measured(engine, normalised, argv, rc):
    """MEASURED when enough valid mutants exist, else UNVERIFIED."""
    valid = normalised["killed"] + normalised["survived"]
    if valid < _min_valid():
        return _engine_result(
            engine, "UNVERIFIED", f"too-few-valid: {valid}", argv, rc,
            normalised=normalised,
        )
    return _engine_result(
        engine, "MEASURED",
        f"measured: killed={normalised['killed']} "
        f"survived={normalised['survived']}",
        argv, rc, normalised=normalised,
    )


def _not_installed(engine, argv=None):
    return _engine_result(engine, "NOT_APPLICABLE", f"{engine} not installed",
                          argv or [], None)


def _valid_lines(changed):
    """Normalise ``{file: [line, ...]}`` to sorted, de-duplicated ints."""
    out = {}
    for path, lines in (changed or {}).items():
        if not isinstance(path, str) or not path:
            continue
        try:
            nums = sorted({int(line) for line in lines})
        except (TypeError, ValueError):
            nums = []
        out[path] = nums
    return out


def _run_stryker(repo, changed, timeout_s):
    stryker_bin = os.path.join(repo, "node_modules", ".bin", "stryker")
    if shutil.which("npx") is None or not os.path.isfile(stryker_bin):
        return _not_installed("stryker")

    specs = []
    for path in sorted(changed):
        lines = changed[path]
        if lines:
            specs.append(f"{path}:{lines[0]}-{lines[-1]}")
    if not specs:
        # Running without --mutate would let Stryker's own config select the
        # whole project, scoring code outside this change. Fail closed instead.
        return _engine_result(
            "stryker", "UNVERIFIED", "no changed lines", [], None)

    # Spec-mandated shape: one --mutate per changed file. (Stryker may treat
    # repeated flags as last-wins; whether all files are scoped is verified
    # against a real Stryker install in the next slice.)
    argv = [stryker_bin, "run", "--reporters", "json"]
    for spec in specs:
        argv.extend(["--mutate", spec])

    report_root = os.path.join(repo, "reports")
    report_path = os.path.join(report_root, "mutation", "mutation.json")
    before = _snapshot_files(report_root)
    # Stryker is only installed where node_modules exists, i.e. a dev checkout
    # that may keep a gitignored reports/ from an earlier run. Move any such
    # report aside so the one read below can only come from this run.
    restore_report, report_fresh = _stash_report(report_path)
    try:
        rc, timed_out = _run_subprocess(argv, repo, timeout_s)
        if timed_out:
            return _engine_result("stryker", "UNVERIFIED", "timeout", argv, None)
        if rc is None:
            return _engine_result(
                "stryker", "UNVERIFIED", "could not run stryker", argv, None)
        # 0 = success; 1 = the report was written but `thresholds.break` was
        # not met — a completed run, not a harness failure. Other codes are
        # real failures and keep their UNVERIFIED verdict. rc 1 with no report
        # of this run's making is the failed-initial-test-run case, and
        # `report_fresh` guards against a leftover file being read instead.
        report = (_read_json(report_path)
                  if rc in (0, 1) and report_fresh else None)
    finally:
        restore_report()
        _cleanup_tree(report_root, before)

    if rc not in (0, 1):
        return _engine_result(
            "stryker", "UNVERIFIED", f"stryker exit {rc}", argv, rc)
    if report is None:
        return _engine_result(
            "stryker", "UNVERIFIED", "missing/unparsable report", argv, rc)
    return _measured("stryker", normalise_stryker(report), argv, rc)


def _run_cargo_mutants(repo, base_ref, timeout_s):
    if shutil.which("cargo") is None:
        return _not_installed("cargo-mutants")

    probe_rc, probe_timeout = _run_subprocess(
        ["cargo", "mutants", "--version"], repo, timeout_s)
    if probe_timeout or probe_rc != 0:
        return _not_installed("cargo-mutants")

    handle, diff_path = tempfile.mkstemp(prefix="mo-mutants-diff-", suffix=".diff")
    os.close(handle)
    argv = ["cargo", "mutants", "--in-diff", diff_path, "--no-shuffle"]
    report_root = os.path.join(repo, "mutants.out")
    report_path = os.path.join(report_root, "outcomes.json")
    # cargo-mutants renames a pre-existing mutants.out to mutants.out.old.
    old_root = os.path.join(repo, "mutants.out.old")
    before = _snapshot_files(report_root)
    old_before = _snapshot_files(old_root)
    try:
        try:
            diff_proc = subprocess.run(
                ["git", "-C", repo, "diff", "--no-color", "--no-ext-diff",
                 str(base_ref)],
                capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return _engine_result(
                "cargo-mutants", "UNVERIFIED", "timeout computing diff",
                argv, None)
        except OSError:
            return _engine_result(
                "cargo-mutants", "UNVERIFIED", "could not compute diff",
                argv, None)
        if diff_proc.returncode != 0:
            return _engine_result(
                "cargo-mutants", "UNVERIFIED",
                f"git diff failed rc={diff_proc.returncode}", argv, None)
        try:
            with open(diff_path, "w", encoding="utf-8") as fh:
                fh.write(diff_proc.stdout or "")
        except OSError:
            return _engine_result(
                "cargo-mutants", "UNVERIFIED", "could not write diff",
                argv, None)
        try:
            proc = subprocess.run(
                argv, cwd=repo, capture_output=True, text=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return _engine_result(
                "cargo-mutants", "UNVERIFIED", "timeout", argv, None)
        except OSError:
            return _engine_result(
                "cargo-mutants", "UNVERIFIED", "could not run cargo-mutants",
                argv, None)
        rc = proc.returncode
        if rc == 4:
            return _engine_result(
                "cargo-mutants", "UNVERIFIED", "baseline failed", argv, rc)
        if rc in (5, 6):
            return _engine_result(
                "cargo-mutants", "UNVERIFIED", "diff could not be applied",
                argv, rc)
        # 0 = every mutant caught; 2 = FOUND_PROBLEMS (missed mutants);
        # 3 = TIMEOUT (some mutants timed out). All three are completed runs
        # that judged mutants, so their report must be measured rather than
        # discarded — otherwise the Rust leg can never report INADEQUATE.
        report = _read_json(report_path)
    finally:
        _cleanup_tree(report_root, before)
        if os.path.isdir(old_root) and old_before is not None:
            _cleanup_tree(old_root, old_before)
        elif os.path.isdir(old_root):
            if before is not None:
                # The run moved a pre-existing mutants.out aside; put it back
                # instead of leaving the user's tree lost or renamed.
                shutil.rmtree(report_root, ignore_errors=True)
                try:
                    os.replace(old_root, report_root)
                except OSError:
                    shutil.rmtree(old_root, ignore_errors=True)
            else:
                shutil.rmtree(old_root, ignore_errors=True)
        try:
            os.remove(diff_path)
        except OSError:
            pass

    if rc not in (0, 2, 3):
        return _engine_result(
            "cargo-mutants", "UNVERIFIED", f"cargo-mutants exit {rc}", argv, rc)
    if report is None:
        return _engine_result(
            "cargo-mutants", "UNVERIFIED", "missing/unparsable report",
            argv, rc)
    return _measured("cargo-mutants", normalise_cargo_mutants(report), argv, rc)


def _run_gremlins(repo, base_ref, timeout_s):
    if shutil.which("gremlins") is None:
        return _not_installed("gremlins")

    handle, output_path = tempfile.mkstemp(prefix="mo-gremlins-", suffix=".json")
    os.close(handle)
    argv = ["gremlins", "unleash", "--diff", str(base_ref),
            "--output", output_path]
    try:
        rc, timed_out = _run_subprocess(argv, repo, timeout_s)
        if timed_out:
            return _engine_result("gremlins", "UNVERIFIED", "timeout", argv, None)
        if rc is None:
            return _engine_result(
                "gremlins", "UNVERIFIED", "could not run gremlins", argv, None)
        if rc == 19:
            return _engine_result(
                "gremlins", "UNVERIFIED", "gremlins exit 19: nothing judged",
                argv, rc)
        if rc != 0:
            return _engine_result(
                "gremlins", "UNVERIFIED", f"gremlins exit {rc}", argv, rc)
        report = _read_json(output_path)
    finally:
        try:
            os.remove(output_path)
        except OSError:
            pass

    if report is None:
        return _engine_result(
            "gremlins", "UNVERIFIED", "missing/unparsable report", argv, rc)
    if isinstance(report, dict) and report.get("baseline_verified") is False:
        return _engine_result(
            "gremlins", "UNVERIFIED", "baseline_verified: false", argv, rc)
    return _measured("gremlins", normalise_gremlins(report), argv, rc)


def run_engine(engine, repo_dir, changed, base_ref, *, timeout_s) -> dict:
    """Run one native mutation engine over the changed files.

    ``changed`` maps repo-relative paths to their changed line numbers;
    ``base_ref`` is a git ref resolvable from ``repo_dir``. Returns the result
    shape documented in :func:`_engine_result` with ``status`` one of
    ``MEASURED``, ``UNVERIFIED`` or ``NOT_APPLICABLE``. Never raises.
    """
    repo = os.path.abspath(str(repo_dir))
    lines = _valid_lines(changed)
    if engine == "stryker":
        return _run_stryker(repo, lines, timeout_s)
    if engine == "cargo-mutants":
        return _run_cargo_mutants(repo, base_ref, timeout_s)
    if engine == "gremlins":
        return _run_gremlins(repo, base_ref, timeout_s)
    return _engine_result(engine, "UNVERIFIED", f"unknown engine {engine!r}",
                          [], None)


# ─────────────────────────────────────────────────────────────────────────────
# Polyglot audit
# ─────────────────────────────────────────────────────────────────────────────

def _parse_unified_diff(text: str) -> dict:
    """Extract ``{path: [new line numbers]}`` from ``git diff -U0`` output."""
    changed: dict[str, set[int]] = {}
    current = None
    for line in (text or "").splitlines():
        if line.startswith("+++ "):
            path = line[4:].strip()
            if not path or path == "/dev/null":
                current = None
                continue
            if path.startswith("b/"):
                path = path[2:]
            current = path
            changed.setdefault(current, set())
        elif line.startswith("@@") and current is not None:
            match = _HUNK_RE.match(line)
            if not match:
                continue
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            if count > 0:
                changed[current].update(range(start, start + count))
    return {path: sorted(nums) for path, nums in changed.items() if nums}


def _changed_lines(repo_dir, base_ref, files):
    """Changed line numbers per file, or ``None`` when git cannot produce them."""
    argv = ["git", "-C", os.path.abspath(str(repo_dir)), "diff", "--no-color",
            "--no-ext-diff", "-U0", str(base_ref), "--", *files]
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=300.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return _parse_unified_diff(proc.stdout or "")


def audit_polyglot(repo_dir, source_files, base_ref, *, min_score,
                   timeout_s) -> dict | None:
    """Audit a non-Python change with the native engines that apply.

    Returns ``None`` when no source file maps to an engine. Otherwise runs each
    applicable engine and combines their statuses: any ``UNVERIFIED`` wins, all
    ``NOT_APPLICABLE`` stays ``NOT_APPLICABLE``, and otherwise the score is
    ``killed / (killed + survived)`` over the measured engines.
    """
    grouped: dict[str, list[str]] = {}
    for path in source_files or []:
        if not isinstance(path, str) or not path:
            continue
        engine = LANG_OF_SUFFIX.get(os.path.splitext(path)[1].lower())
        if engine is None:
            continue
        grouped.setdefault(engine, []).append(os.path.normpath(path))
    if not grouped:
        return None

    poly_mode = mode()
    all_files = sorted({path for paths in grouped.values() for path in paths})
    changed_all = _changed_lines(repo_dir, base_ref, all_files)

    engines_out = []
    for engine in ENGINES:
        paths = grouped.get(engine)
        if not paths:
            continue
        if changed_all is None:
            engines_out.append(_engine_result(
                engine, "UNVERIFIED", f"git diff failed for {base_ref}", [], None))
            continue
        changed = {}
        for path in paths:
            lines = changed_all.get(path) or []
            if lines:
                changed[path] = lines
        engines_out.append(run_engine(
            engine, repo_dir, changed, base_ref, timeout_s=timeout_s))

    statuses = [r.get("status") for r in engines_out]
    killed = sum(r.get("killed", 0) for r in engines_out
                 if r.get("status") == "MEASURED")
    survived = sum(r.get("survived", 0) for r in engines_out
                   if r.get("status") == "MEASURED")
    invalid = sum(r.get("invalid", 0) for r in engines_out
                  if r.get("status") == "MEASURED")

    score = None
    if any(status == "UNVERIFIED" for status in statuses):
        verdict = "UNVERIFIED"
        reason = "; ".join(
            f"{r.get('engine')}: {r.get('reason')}" for r in engines_out
            if r.get("status") == "UNVERIFIED")
    elif engines_out and all(status == "NOT_APPLICABLE" for status in statuses):
        verdict = "NOT_APPLICABLE"
        reason = "; ".join(
            f"{r.get('engine')}: {r.get('reason')}" for r in engines_out)
    else:
        valid = killed + survived
        if valid < _min_valid():
            verdict = "UNVERIFIED"
            reason = f"too-few-valid: {valid}"
        else:
            score = round(killed / valid, 3)
            if score >= min_score:
                verdict = "ADEQUATE"
                reason = f"score {score} >= {min_score}"
            else:
                verdict = "INADEQUATE"
                reason = f"score {score} < {min_score}"

    return {
        "verdict": verdict,
        "reason": reason,
        "score": score,
        "killed": killed,
        "survived": survived,
        "invalid": invalid,
        "engines": engines_out,
        "mode": poly_mode,
    }


# ─────────────────────────────────────────────────────────────────────────────
# CLI — python -m mini_ork.gates.mutation_engines normalise --engine E --report F
# ─────────────────────────────────────────────────────────────────────────────

_NORMALISERS = {
    "stryker": normalise_stryker,
    "cargo-mutants": normalise_cargo_mutants,
    "gremlins": normalise_gremlins,
}


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="mini_ork.gates.mutation_engines")
    subparsers = parser.add_subparsers(dest="command", required=True)
    normalise = subparsers.add_parser(
        "normalise", help="normalise an engine report and print the counts")
    normalise.add_argument("--engine", required=True, choices=list(ENGINES))
    normalise.add_argument("--report", required=True)
    args = parser.parse_args(argv)

    report = _read_json(args.report)
    if report is None:
        print(f"error: cannot read report {args.report}", file=sys.stderr)
        return 2
    print(json.dumps(_NORMALISERS[args.engine](report)))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
