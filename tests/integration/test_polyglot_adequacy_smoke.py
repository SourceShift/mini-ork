"""Integration smoke for the polyglot suite-adequacy layer (VF-K16).

No engine install is required: canned Stryker/cargo-mutants/gremlins reports are
pushed through the public ``normalise`` CLI. A real ``git init`` repo with a
changed ``.go`` file then exercises ``audit_polyglot`` end to end; when
``gremlins`` is not on PATH the only assertion is the honest NOT_APPLICABLE path
and an unchanged working tree.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import mini_ork
import mini_ork.gates.mutation_engines as me

_REPO_ROOT = Path(mini_ork.__file__).resolve().parents[1]

REPORTS = {
    "stryker": {
        "files": {"src/app.ts": {"mutants": [
            {"id": "S1", "mutatorName": "MethodExpression", "status": "Killed",
             "location": {"start": {"line": 3}}},
            {"id": "S2", "mutatorName": "ArrowFunction", "status": "Survived",
             "location": {"start": {"line": 7}}},
            {"id": "S3", "mutatorName": "ObjectLiteral", "status": "NoCoverage",
             "location": {"start": {"line": 9}}},
            {"id": "S4", "mutatorName": "StringLiteral", "status": "Timeout",
             "location": {"start": {"line": 11}}},
            {"id": "S5", "mutatorName": "StringLiteral",
             "status": "CompileError", "location": {"start": {"line": 13}}},
            {"id": "S6", "mutatorName": "StringLiteral",
             "status": "RuntimeError", "location": {"start": {"line": 15}}},
        ]}},
    },
    "cargo-mutants": {
        "outcomes": [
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
        ],
    },
    "gremlins": {
        "baseline_verified": True,
        "mutations": [
            {"id": "G1", "file": "main.go", "line": 4, "status": "KILLED",
             "mutator": "BinaryOperatorReplacement"},
            {"id": "G2", "file": "main.go", "line": 6, "status": "LIVED",
             "mutator": "BinaryOperatorReplacement"},
            {"id": "G3", "file": "main.go", "line": 8, "status": "NOT COVERED",
             "mutator": "BinaryOperatorReplacement"},
            {"id": "G4", "file": "main.go", "line": 10, "status": "TIMED OUT",
             "mutator": "BinaryOperatorReplacement"},
            {"id": "G5", "file": "main.go", "line": 12, "status": "NOT VIABLE",
             "mutator": "BinaryOperatorReplacement"},
        ],
    },
}

# Every status here is an error/exclusion: none may be counted as a kill.
ERROR_REPORTS = {
    "stryker": {"files": {"src/app.ts": {"mutants": [
        {"id": "E1", "status": "Timeout"},
        {"id": "E2", "status": "CompileError"},
        {"id": "E3", "status": "RuntimeError"},
    ]}}},
    "cargo-mutants": {"outcomes": [
        {"summary": "Timeout"},
        {"summary": "Unviable"},
    ]},
    "gremlins": {"baseline_verified": True, "mutations": [
        {"id": "E1", "file": "main.go", "line": 4, "status": "TIMED OUT"},
        {"id": "E2", "file": "main.go", "line": 6, "status": "NOT VIABLE"},
    ]},
}


def _run_cli(engine, report_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_REPO_ROOT)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH")
                             else []))
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.gates.mutation_engines", "normalise",
         "--engine", engine, "--report", str(report_path)],
        capture_output=True, text=True, timeout=180, env=env)


def _git(repo, *args):
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=str(repo),
                   check=True, capture_output=True, text=True)


def _porcelain(repo):
    return subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                          check=True, capture_output=True, text=True).stdout


def test_cli_normalises_every_engine(tmp_path):
    expected = {
        "stryker": (1, 2, 3),
        "cargo-mutants": (1, 1, 2),
        "gremlins": (1, 2, 2),
    }
    for engine, report in REPORTS.items():
        path = tmp_path / f"{engine}.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        proc = _run_cli(engine, path)
        assert proc.returncode == 0, proc.stderr
        counts = json.loads(proc.stdout)
        assert (counts["killed"], counts["survived"],
                counts["invalid"]) == expected[engine], (engine, counts)


def test_cli_never_counts_an_error_status_as_killed(tmp_path):
    for engine, report in ERROR_REPORTS.items():
        path = tmp_path / f"{engine}-errors.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        proc = _run_cli(engine, path)
        assert proc.returncode == 0, proc.stderr
        counts = json.loads(proc.stdout)
        assert counts.get("killed", 0) == 0, (engine, counts)
        assert counts.get("invalid", 0) >= 1, (engine, counts)


def test_gremlins_on_a_changed_go_file(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "smoke@example.invalid")
    _git(repo, "config", "user.name", "Smoke Test")
    go = repo / "main.go"
    go.write_text("package main\n\nfunc main() {\n\tprintln(1)\n}\n",
                  encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    go.write_text("package main\n\nfunc main() {\n\tprintln(2)\n}\n",
                  encoding="utf-8")

    before = _porcelain(repo)
    result = me.audit_polyglot(str(repo), ["main.go"], "HEAD",
                               min_score=0.6, timeout_s=120.0)

    assert result is not None
    if shutil.which("gremlins") is None:
        assert result["verdict"] == "NOT_APPLICABLE", result
        assert any("gremlins not installed" in json.dumps(engine)
                   for engine in result["engines"]), result
    else:
        assert result["verdict"] in {"ADEQUATE", "INADEQUATE", "UNVERIFIED"}
    assert _porcelain(repo) == before
    assert not (repo / "mutants.out").exists()
    assert not (repo / "reports").exists()
