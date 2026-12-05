"""Unit tests for ``mini_ork/gates/mutation_engines.py``.

The engine binaries and their subprocesses are stubbed (``shutil.which`` and
``subprocess.run``); git commands the runner needs fall through to the real
executable inside a throwaway repo.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import mini_ork.gates.mutation_engines as me

_REAL_RUN = subprocess.run


# ─────────────────────────────────────────────────────────────────────────────
# Canned reports
# ─────────────────────────────────────────────────────────────────────────────

STRYKER = {
    "files": {
        "src/app.ts": {
            "mutants": [
                {"id": "S1", "mutatorName": "MethodExpression",
                 "status": "Killed", "location": {"start": {"line": 3}}},
                {"id": "S2", "mutatorName": "ArrowFunction",
                 "status": "Survived", "location": {"start": {"line": 7}}},
                {"id": "S3", "mutatorName": "ObjectLiteral",
                 "status": "NoCoverage", "location": {"start": {"line": 9}}},
                {"id": "S4", "mutatorName": "StringLiteral",
                 "status": "Timeout", "location": {"start": {"line": 11}}},
                {"id": "S5", "mutatorName": "StringLiteral",
                 "status": "CompileError", "location": {"start": {"line": 13}}},
                {"id": "S6", "mutatorName": "StringLiteral",
                 "status": "RuntimeError", "location": {"start": {"line": 15}}},
                {"id": "S7", "mutatorName": "StringLiteral",
                 "status": "Ignored", "location": {"start": {"line": 17}}},
                {"id": "S8", "mutatorName": "StringLiteral",
                 "status": "Pending", "location": {"start": {"line": 19}}},
            ]
        }
    }
}

CARGO = {"outcomes": [
    {"scenario": {"File": "src/lib.rs", "Line": 12,
                  "mutants": [{"number": 1, "file": "src/lib.rs",
                               "line": 12}]},
     "summary": "CaughtMutant"},
    {"scenario": {"File": "src/lib.rs", "Line": 20,
                  "mutants": [{"number": 1, "file": "src/lib.rs",
                               "line": 20}]},
     "summary": "MissedMutant"},
    {"scenario": {"File": "src/lib.rs", "Line": 25,
                  "mutants": [{"number": 1, "file": "src/lib.rs",
                               "line": 25}]},
     "summary": "Timeout"},
    {"scenario": {"File": "src/lib.rs", "Line": 30,
                  "mutants": [{"number": 1, "file": "src/lib.rs",
                               "line": 30}]},
     "summary": "Unviable"},
    {"scenario": {"File": "src/lib.rs", "Line": 35,
                  "mutants": [{"number": 1, "file": "src/lib.rs",
                               "line": 35}]},
     "summary": "Success"},
    {"scenario": {"File": "src/lib.rs", "Line": 40,
                  "mutants": [{"number": 1, "file": "src/lib.rs",
                               "line": 40}]},
     "summary": "BrandNewSummary"},
]}

GREMLINS = {
    "baseline_verified": True,
    "mutations": [
        {"id": "G1", "file": "pkg/handler.go", "line": 10, "status": "KILLED",
         "mutator": "BinaryOperatorReplacement"},
        {"id": "G2", "file": "pkg/handler.go", "line": 14, "status": "LIVED",
         "mutator": "BinaryOperatorReplacement"},
        {"id": "G3", "file": "pkg/handler.go", "line": 18,
         "status": "NOT COVERED", "mutator": "BinaryOperatorReplacement"},
        {"id": "G4", "file": "pkg/handler.go", "line": 22,
         "status": "TIMED OUT", "mutator": "BinaryOperatorReplacement"},
        {"id": "G5", "file": "pkg/handler.go", "line": 26,
         "status": "NOT VIABLE", "mutator": "BinaryOperatorReplacement"},
        {"id": "G6", "file": "pkg/handler.go", "line": 30, "status": "SKIPPED",
         "mutator": "BinaryOperatorReplacement"},
        {"id": "G7", "file": "pkg/handler.go", "line": 34,
         "status": "RUNNABLE", "mutator": "BinaryOperatorReplacement"},
    ],
}


# ─────────────────────────────────────────────────────────────────────────────
# Stub plumbing
# ─────────────────────────────────────────────────────────────────────────────

def _ok(argv, rc=0):
    return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")


def _patch_which(monkeypatch, mapping):
    def _which(cmd, path=None, **kwargs):
        if cmd in mapping:
            return mapping[cmd]
        candidate = Path(cmd)
        if candidate.is_absolute() and candidate.exists():
            return str(candidate)
        return None

    monkeypatch.setattr(shutil, "which", _which)


def _patch_run(monkeypatch, handler):
    def _run(argv, **kwargs):
        out = handler(argv if isinstance(argv, str) else list(argv), kwargs)
        if out is None:
            return _REAL_RUN(argv, **kwargs)
        return out

    monkeypatch.setattr(subprocess, "run", _run)


def _git(repo, *args):
    _REAL_RUN(["git", "-c", "commit.gpgsign=false", *args], cwd=str(repo),
              check=True, capture_output=True, text=True)


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "unit@example.invalid")
    _git(repo, "config", "user.name", "Unit Tests")
    (repo / "src").mkdir()
    (repo / "src" / "lib.rs").write_text("pub fn f() -> u32 { 1 }\n",
                                         encoding="utf-8")
    (repo / "main.go").write_text("package main\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    return repo


def _porcelain(repo):
    return _REAL_RUN(["git", "-C", str(repo), "status", "--porcelain"],
                     check=True, capture_output=True, text=True).stdout


def _stryker_handler(repo, report, rc=0):
    def handler(argv, kwargs):
        if not any("stryker" in part for part in argv):
            return None
        report_dir = Path(repo) / "reports" / "mutation"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "mutation.json").write_text(
            json.dumps(report), encoding="utf-8")
        return _ok(argv, rc)

    return handler


def _gremlins_handler(report, rc=0):
    def handler(argv, kwargs):
        if not argv or argv[0] != "gremlins":
            return None
        if report is not None and "--output" in argv:
            Path(argv[argv.index("--output") + 1]).write_text(
                json.dumps(report), encoding="utf-8")
        return _ok(argv, rc)

    return handler


def _cargo_handler(rc, report=None):
    def handler(argv, kwargs):
        if not argv or argv[0] != "cargo":
            return None
        if "--version" in argv:
            return _ok(argv, 0)
        if report is not None:
            out = Path(kwargs.get("cwd", ".")) / "mutants.out" / "outcomes.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(report), encoding="utf-8")
        return _ok(argv, rc)

    return handler


def _install_stryker(repo):
    bin_dir = Path(repo) / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    stub = bin_dir / "stryker"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)


# ─────────────────────────────────────────────────────────────────────────────
# Normalisers
# ─────────────────────────────────────────────────────────────────────────────

def test_stryker_normaliser_every_status():
    counts = me.normalise_stryker(STRYKER)
    assert counts["killed"] == 1
    assert counts["survived"] == 2
    assert counts["invalid"] == 3
    assert counts["excluded"] == 2
    assert sum(counts["by_status"].values()) == 8
    assert [s["line"] for s in counts["survivors"]] == [7, 9]
    for survivor in counts["survivors"]:
        assert {"file", "line", "mutator", "id"} <= set(survivor)
        assert survivor["file"] == "src/app.ts"


def test_cargo_normaliser_every_status():
    counts = me.normalise_cargo_mutants(CARGO)
    assert counts["killed"] == 1
    assert counts["survived"] == 1
    assert counts["invalid"] == 2
    assert counts["excluded"] == 2
    assert [s["line"] for s in counts["survivors"]] == [20]
    assert counts["survivors"][0]["file"] == "src/lib.rs"


def test_cargo_normaliser_real_scenario_shape():
    report = {"outcomes": [{
        "scenario": {"Mutant": {
            "file": "src/lib.rs",
            "replacement": "0",
            "genre": "FnValue",
            "span": {"start": {"line": 42, "column": 3},
                     "end": {"line": 42, "column": 4}},
        }},
        "summary": "MissedMutant",
    }]}
    counts = me.normalise_cargo_mutants(report)
    assert counts["survived"] == 1
    survivor = counts["survivors"][0]
    assert survivor["file"] == "src/lib.rs"
    assert survivor["line"] == 42
    assert survivor["mutator"] == "0"


def test_gremlins_normaliser_every_status():
    counts = me.normalise_gremlins(GREMLINS)
    assert counts["killed"] == 1
    assert counts["survived"] == 2
    assert counts["invalid"] == 2
    assert counts["excluded"] == 2
    assert [s["line"] for s in counts["survivors"]] == [14, 18]
    assert counts["survivors"][0]["file"] == "pkg/handler.go"


def test_gremlins_normaliser_nested_files_shape():
    """Real gremlins JSON nests results under files[].mutations[]."""
    report = {"baseline_verified": True, "files": [
        {"file_name": "pkg/handler.go", "mutations": [
            {"line": 3, "type": "KILLED_TYPE", "status": "KILLED"},
            {"line": 7, "type": "CONDITIONALS_BOUNDARY", "status": "LIVED"},
            {"line": 9, "type": "ARITHMETIC_BASE", "status": "NOT COVERED"},
            {"line": 11, "type": "INVERT_NEGATIVES", "status": "TIMED OUT"},
        ]},
    ]}
    counts = me.normalise_gremlins(report)
    assert counts["killed"] == 1
    assert counts["survived"] == 2
    assert counts["invalid"] == 1
    assert [s["line"] for s in counts["survivors"]] == [7, 9]
    assert counts["survivors"][0]["file"] == "pkg/handler.go"
    assert counts["survivors"][0]["mutator"] == "CONDITIONALS_BOUNDARY"


@pytest.mark.parametrize("engine,normalise", [
    ("stryker", me.normalise_stryker),
    ("cargo-mutants", me.normalise_cargo_mutants),
    ("gremlins", me.normalise_gremlins),
])
def test_unknown_status_is_excluded_never_killed(engine, normalise):
    if engine == "stryker":
        report = {"files": {"a.ts": {"mutants": [
            {"id": "X", "status": "WeirdFutureStatus"}]}}}
    elif engine == "cargo-mutants":
        report = {"outcomes": [{"summary": "WeirdFutureStatus"}]}
    else:
        report = {"mutations": [{"id": "X", "status": "WeirdFutureStatus"}]}
    counts = normalise(report)
    assert counts["killed"] == 0
    assert counts["survived"] == 0
    assert counts["invalid"] == 0
    assert counts["excluded"] == 1
    assert counts["by_status"]["WeirdFutureStatus"] == 1


def test_normalisers_tolerate_unexpected_shapes():
    assert me.normalise_stryker({"files": "nope"})["excluded"] == 0
    assert me.normalise_cargo_mutants({"outcomes": None})["killed"] == 0
    assert me.normalise_gremlins([])["survived"] == 0


# ─────────────────────────────────────────────────────────────────────────────
# Mode
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (None, "shadow"),
    ("", "shadow"),
    ("shadow", "shadow"),
    ("banana", "shadow"),
    ("1", "enforce"),
    ("enforce", "enforce"),
    ("0", "off"),
    ("off", "off"),
])
def test_mode_tokens(raw, expected):
    environ = {} if raw is None else {me.POLYGLOT_ENV: raw}
    assert me.mode(environ) == expected


# ─────────────────────────────────────────────────────────────────────────────
# run_engine
# ─────────────────────────────────────────────────────────────────────────────

def test_missing_engines_are_not_applicable(tmp_path, monkeypatch):
    def _no_run(argv, kwargs):
        raise AssertionError("no engine may run when the binary is missing")

    _patch_run(monkeypatch, _no_run)
    _patch_which(monkeypatch, {})

    for engine, changed in (("stryker", {"a.ts": [1]}),
                            ("cargo-mutants", {"a.rs": [1]}),
                            ("gremlins", {"a.go": [1]})):
        result = me.run_engine(engine, str(tmp_path), changed, "HEAD",
                               timeout_s=10.0)
        assert result["status"] == "NOT_APPLICABLE"
        assert result["reason"] == f"{engine} not installed"


def test_stryker_measured_run_and_cleanup(git_repo, monkeypatch):
    _install_stryker(git_repo)
    _patch_which(monkeypatch, {"npx": "/usr/bin/npx"})
    report = {"files": {"src/lib.rs": {"mutants": [
        {"id": "M1", "status": "Killed"},
        {"id": "M2", "status": "Killed"},
        {"id": "M3", "status": "Killed"},
        {"id": "M4", "status": "Survived"},
        {"id": "M5", "status": "Timeout"},
    ]}}}
    _patch_run(monkeypatch, _stryker_handler(git_repo, report))

    before = _porcelain(git_repo)
    result = me.run_engine("stryker", str(git_repo), {"src/lib.rs": [1, 2]},
                           "HEAD", timeout_s=30.0)

    assert result["status"] == "MEASURED"
    assert result["killed"] == 3
    assert result["survived"] == 1
    assert result["invalid"] == 1
    assert any("node_modules/.bin/stryker" in part for part in result["argv"])
    mutates = [result["argv"][i + 1]
               for i, part in enumerate(result["argv"]) if part == "--mutate"]
    assert mutates == ["src/lib.rs:1-2"]
    assert not (git_repo / "reports").exists()
    assert _porcelain(git_repo) == before


def test_stryker_cleanup_preserves_preexisting_reports(git_repo, monkeypatch):
    keep = git_repo / "reports" / "keep.txt"
    keep.parent.mkdir()
    keep.write_text("pre-existing\n", encoding="utf-8")
    _install_stryker(git_repo)
    _patch_which(monkeypatch, {"npx": "/usr/bin/npx"})
    _patch_run(monkeypatch, _stryker_handler(git_repo, STRYKER))

    before = _porcelain(git_repo)
    me.run_engine("stryker", str(git_repo), {"src/lib.rs": [1]}, "HEAD",
                  timeout_s=30.0)

    assert keep.read_text(encoding="utf-8") == "pre-existing\n"
    assert not (git_repo / "reports" / "mutation" / "mutation.json").exists()
    assert _porcelain(git_repo) == before


def test_cargo_exit_codes_are_unverified(git_repo, monkeypatch):
    _patch_which(monkeypatch, {"cargo": "/usr/bin/cargo"})
    for rc, expected in ((4, "baseline failed"),
                         (5, "diff could not be applied"),
                         (6, "diff could not be applied")):
        _patch_run(monkeypatch, _cargo_handler(rc))
        result = me.run_engine("cargo-mutants", str(git_repo),
                               {"src/lib.rs": [1]}, "HEAD", timeout_s=30.0)
        assert result["status"] == "UNVERIFIED"
        assert expected in result["reason"]
        assert result["argv"][0] == "cargo"
        assert "--in-diff" in result["argv"]
        assert "--no-shuffle" in result["argv"]


def test_cargo_measured_run_and_cleanup(git_repo, monkeypatch):
    _patch_which(monkeypatch, {"cargo": "/usr/bin/cargo"})
    report = {"outcomes": [
        {"summary": "CaughtMutant"},
        {"summary": "CaughtMutant"},
        {"summary": "CaughtMutant"},
        {"summary": "MissedMutant"},
    ]}
    _patch_run(monkeypatch, _cargo_handler(0, report=report))

    before = _porcelain(git_repo)
    result = me.run_engine("cargo-mutants", str(git_repo),
                           {"src/lib.rs": [1]}, "HEAD", timeout_s=30.0)

    assert result["status"] == "MEASURED"
    assert result["killed"] == 3
    assert result["survived"] == 1
    assert not (git_repo / "mutants.out").exists()
    assert _porcelain(git_repo) == before


def test_cargo_rc2_missed_mutants_is_measured(git_repo, monkeypatch):
    """FOUND_PROBLEMS (2) is a completed run: survivors must be counted."""
    _patch_which(monkeypatch, {"cargo": "/usr/bin/cargo"})
    report = {"outcomes": [
        {"summary": "CaughtMutant"},
        {"summary": "CaughtMutant"},
        {"summary": "CaughtMutant"},
        {"summary": "MissedMutant"},
        {"summary": "MissedMutant"},
    ]}
    _patch_run(monkeypatch, _cargo_handler(2, report=report))

    result = me.run_engine("cargo-mutants", str(git_repo),
                           {"src/lib.rs": [1]}, "HEAD", timeout_s=30.0)

    assert result["status"] == "MEASURED"
    assert result["killed"] == 3
    assert result["survived"] == 2
    assert result["rc"] == 2


def test_cargo_rc3_timeouts_are_measured_and_invalid(git_repo, monkeypatch):
    """TIMEOUT (3) judged every mutant; timeouts count as invalid, not kills."""
    _patch_which(monkeypatch, {"cargo": "/usr/bin/cargo"})
    report = {"outcomes": [
        {"summary": "CaughtMutant"},
        {"summary": "CaughtMutant"},
        {"summary": "CaughtMutant"},
        {"summary": "Timeout"},
    ]}
    _patch_run(monkeypatch, _cargo_handler(3, report=report))

    result = me.run_engine("cargo-mutants", str(git_repo),
                           {"src/lib.rs": [1]}, "HEAD", timeout_s=30.0)

    assert result["status"] == "MEASURED"
    assert (result["killed"], result["survived"], result["invalid"]) == (3, 0, 1)
    assert result["rc"] == 3


def test_cargo_restores_preexisting_mutants_out(git_repo, monkeypatch):
    keep = git_repo / "mutants.out" / "keep.txt"
    keep.parent.mkdir()
    keep.write_text("pre-existing\n", encoding="utf-8")

    def handler(argv, kwargs):
        if not argv or argv[0] != "cargo":
            return None
        if "--version" in argv:
            return _ok(argv, 0)
        # Real cargo-mutants renames the pre-existing tree aside, then writes.
        old = Path(kwargs["cwd"]) / "mutants.out.old"
        Path(kwargs["cwd"], "mutants.out").rename(old)
        out = Path(kwargs["cwd"]) / "mutants.out" / "outcomes.json"
        out.parent.mkdir(parents=True)
        out.write_text(json.dumps({"outcomes": [
            {"summary": "CaughtMutant"}]}), encoding="utf-8")
        return _ok(argv, 0)

    _patch_which(monkeypatch, {"cargo": "/usr/bin/cargo"})
    _patch_run(monkeypatch, handler)

    before = _porcelain(git_repo)
    me.run_engine("cargo-mutants", str(git_repo), {"src/lib.rs": [1]},
                  "HEAD", timeout_s=30.0)

    assert keep.read_text(encoding="utf-8") == "pre-existing\n"
    assert not (git_repo / "mutants.out.old").exists()
    assert _porcelain(git_repo) == before


def test_stryker_rc1_break_threshold_is_measured(git_repo, monkeypatch):
    """thresholds.break exits 1 after writing the report — still measurable."""
    _install_stryker(git_repo)
    _patch_which(monkeypatch, {"npx": "/usr/bin/npx"})
    report = {"files": {"src/lib.rs": {"mutants": [
        {"id": "M1", "status": "Killed"},
        {"id": "M2", "status": "Killed"},
        {"id": "M3", "status": "Killed"},
        {"id": "M4", "status": "Survived"},
    ]}}}
    _patch_run(monkeypatch, _stryker_handler(git_repo, report, rc=1))

    result = me.run_engine("stryker", str(git_repo), {"src/lib.rs": [1]},
                           "HEAD", timeout_s=30.0)

    assert result["status"] == "MEASURED"
    assert (result["killed"], result["survived"]) == (3, 1)
    assert result["rc"] == 1


def test_stryker_rc1_stale_report_is_unverified(git_repo, monkeypatch):
    """rc 1 with no report of this run's making is a failed initial test run.

    Stryker exits 1 both for an unmet `thresholds.break` (report written) and
    for a failed initial test run or config error (no report). A leftover,
    gitignored report from an earlier local run must not be read as evidence
    for this run — and must survive the run byte-identical.
    """
    _install_stryker(git_repo)
    _patch_which(monkeypatch, {"npx": "/usr/bin/npx"})
    stale = git_repo / "reports" / "mutation" / "mutation.json"
    stale.parent.mkdir(parents=True)
    stale_bytes = json.dumps({"files": {"src/lib.rs": {"mutants": [
        {"id": "OLD1", "status": "Killed"},
        {"id": "OLD2", "status": "Killed"},
        {"id": "OLD3", "status": "Killed"},
        {"id": "OLD4", "status": "Killed"},
    ]}}}).encode("utf-8")
    stale.write_bytes(stale_bytes)

    def handler(argv, kwargs):
        if not any("stryker" in part for part in argv):
            return None
        return _ok(argv, 1)  # failed initial test run: writes no report

    _patch_run(monkeypatch, handler)
    before = _porcelain(git_repo)

    result = me.run_engine("stryker", str(git_repo), {"src/lib.rs": [1]},
                           "HEAD", timeout_s=30.0)

    assert result["status"] == "UNVERIFIED"
    assert result["reason"] == "missing/unparsable report"
    assert result["rc"] == 1
    assert stale.read_bytes() == stale_bytes
    assert _porcelain(git_repo) == before


def test_stryker_no_changed_lines_does_not_run(git_repo, monkeypatch):
    """Without a --mutate spec Stryker would mutate its whole configured project."""
    _install_stryker(git_repo)
    _patch_which(monkeypatch, {"npx": "/usr/bin/npx"})

    def handler(argv, kwargs):
        raise AssertionError("stryker must not run without changed lines")

    _patch_run(monkeypatch, handler)
    result = me.run_engine("stryker", str(git_repo), {}, "HEAD",
                           timeout_s=30.0)

    assert result["status"] == "UNVERIFIED"
    assert result["reason"] == "no changed lines"
    assert result["argv"] == []


def test_stryker_multiple_files_get_one_mutate_each(git_repo, monkeypatch):
    _install_stryker(git_repo)
    _patch_which(monkeypatch, {"npx": "/usr/bin/npx"})
    _patch_run(monkeypatch, _stryker_handler(git_repo, {"files": {}}))

    result = me.run_engine(
        "stryker", str(git_repo),
        {"src/a.ts": [1, 2], "src/b.ts": [5]}, "HEAD", timeout_s=30.0)

    mutates = [result["argv"][i + 1]
               for i, part in enumerate(result["argv"]) if part == "--mutate"]
    assert mutates == ["src/a.ts:1-2", "src/b.ts:5-5"]


def test_gremlins_exit_19_and_baseline_false_are_unverified(tmp_path,
                                                            monkeypatch):
    _patch_which(monkeypatch, {"gremlins": "/usr/bin/gremlins"})

    _patch_run(monkeypatch, _gremlins_handler(None, rc=19))
    result = me.run_engine("gremlins", str(tmp_path), {"main.go": [1]},
                           "HEAD", timeout_s=10.0)
    assert result["status"] == "UNVERIFIED"
    assert result["argv"][:2] == ["gremlins", "unleash"]

    report = {"baseline_verified": False, "mutations": [
        {"id": "G", "file": "main.go", "line": 1, "status": "KILLED"}]}
    _patch_run(monkeypatch, _gremlins_handler(report, rc=0))
    result = me.run_engine("gremlins", str(tmp_path), {"main.go": [1]},
                           "HEAD", timeout_s=10.0)
    assert result["status"] == "UNVERIFIED"
    assert "baseline" in result["reason"]


def test_gremlins_timeout_is_unverified(tmp_path, monkeypatch):
    _patch_which(monkeypatch, {"gremlins": "/usr/bin/gremlins"})

    def handler(argv, kwargs):
        if argv and argv[0] == "gremlins":
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 10))
        return None

    _patch_run(monkeypatch, handler)
    result = me.run_engine("gremlins", str(tmp_path), {"main.go": [1]},
                           "HEAD", timeout_s=5.0)
    assert result["status"] == "UNVERIFIED"
    assert "timeout" in result["reason"].lower()


def test_gremlins_missing_report_is_unverified(tmp_path, monkeypatch):
    _patch_which(monkeypatch, {"gremlins": "/usr/bin/gremlins"})
    _patch_run(monkeypatch, _gremlins_handler(None, rc=0))
    result = me.run_engine("gremlins", str(tmp_path), {"main.go": [1]},
                           "HEAD", timeout_s=10.0)
    assert result["status"] == "UNVERIFIED"


def test_gremlins_too_few_valid_is_unverified(tmp_path, monkeypatch):
    _patch_which(monkeypatch, {"gremlins": "/usr/bin/gremlins"})
    report = {"baseline_verified": True, "mutations": [
        {"id": "K", "file": "main.go", "line": 1, "status": "KILLED"},
        {"id": "L", "file": "main.go", "line": 2, "status": "LIVED"}]}
    _patch_run(monkeypatch, _gremlins_handler(report, rc=0))
    result = me.run_engine("gremlins", str(tmp_path), {"main.go": [1]},
                           "HEAD", timeout_s=10.0)
    assert result["status"] == "UNVERIFIED"
    assert "too-few-valid" in result["reason"]


# ─────────────────────────────────────────────────────────────────────────────
# audit_polyglot
# ─────────────────────────────────────────────────────────────────────────────

def _engine_result(engine, status, *, reason="stub", killed=0, survived=0,
                   invalid=0):
    return {
        "engine": engine, "status": status, "reason": reason,
        "argv": [], "rc": None, "killed": killed, "survived": survived,
        "invalid": invalid, "excluded": 0, "by_status": {}, "survivors": [],
    }


def _stub_runner(returns, calls):
    def _run(engine, repo_dir, changed, base_ref, **kwargs):
        calls.append({"engine": engine, "changed": dict(changed),
                      "base_ref": base_ref, "kwargs": kwargs})
        return returns.get(engine, _engine_result(engine, "NOT_APPLICABLE"))

    return _run


def test_audit_polyglot_none_without_engine_language(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(me, "run_engine", _stub_runner({}, calls))
    assert me.audit_polyglot(str(tmp_path), ["README.md", "tools/run.py"],
                             "HEAD", min_score=0.6, timeout_s=10.0) is None
    assert calls == []


def test_audit_polyglot_combines_statuses(git_repo, monkeypatch):
    calls = []
    monkeypatch.setattr(me, "run_engine", _stub_runner({
        "stryker": _engine_result("stryker", "MEASURED", killed=3, survived=1,
                                  invalid=1),
        "gremlins": _engine_result("gremlins", "MEASURED", killed=2,
                                   survived=2),
    }, calls))
    result = me.audit_polyglot(
        str(git_repo), ["src/app.ts", "main.go"], "HEAD",
        min_score=0.6, timeout_s=10.0)
    assert result["verdict"] == "ADEQUATE"
    assert (result["killed"], result["survived"], result["invalid"]) == (5, 3, 1)
    assert result["score"] == pytest.approx(5 / 8, abs=1e-3)
    assert {call["engine"] for call in calls} == {"stryker", "gremlins"}


def test_audit_polyglot_any_unverified_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(me, "run_engine", _stub_runner({
        "stryker": _engine_result("stryker", "UNVERIFIED", reason="timeout"),
        "gremlins": _engine_result("gremlins", "MEASURED", killed=3,
                                   survived=1),
    }, []))
    result = me.audit_polyglot(str(tmp_path), ["src/app.ts", "main.go"], "HEAD",
                               min_score=0.6, timeout_s=10.0)
    assert result["verdict"] == "UNVERIFIED"


def test_audit_polyglot_all_not_applicable(git_repo, monkeypatch):
    monkeypatch.setattr(me, "run_engine", _stub_runner({
        "gremlins": _engine_result("gremlins", "NOT_APPLICABLE"),
    }, []))
    result = me.audit_polyglot(str(git_repo), ["main.go"], "HEAD",
                               min_score=0.6, timeout_s=10.0)
    assert result["verdict"] == "NOT_APPLICABLE"


def test_audit_polyglot_inadequate_below_threshold(git_repo, monkeypatch):
    monkeypatch.setattr(me, "run_engine", _stub_runner({
        "gremlins": _engine_result("gremlins", "MEASURED", killed=1,
                                   survived=3),
    }, []))
    result = me.audit_polyglot(str(git_repo), ["main.go"], "HEAD",
                               min_score=0.6, timeout_s=10.0)
    assert result["verdict"] == "INADEQUATE"


def test_audit_polyglot_mode_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(me, "run_engine", _stub_runner({
        "gremlins": _engine_result("gremlins", "NOT_APPLICABLE"),
    }, []))
    monkeypatch.delenv(me.POLYGLOT_ENV, raising=False)
    result = me.audit_polyglot(str(tmp_path), ["main.go"], "HEAD",
                               min_score=0.6, timeout_s=10.0)
    assert result["mode"] == "shadow"
    assert isinstance(result["engines"], list)


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def test_cli_normalise_prints_counts(tmp_path, capsys):
    report = tmp_path / "report.json"
    report.write_text(json.dumps(STRYKER), encoding="utf-8")
    rc = me._main(["normalise", "--engine", "stryker", "--report",
                   str(report)])
    assert rc == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["killed"] == 1
    assert printed["survived"] == 2


def test_cli_bad_report_exits_two(tmp_path):
    missing = tmp_path / "absent.json"
    assert me._main(["normalise", "--engine", "stryker", "--report",
                     str(missing)]) == 2
    garbage = tmp_path / "garbage.json"
    garbage.write_text("{not json", encoding="utf-8")
    assert me._main(["normalise", "--engine", "cargo-mutants", "--report",
                     str(garbage)]) == 2
