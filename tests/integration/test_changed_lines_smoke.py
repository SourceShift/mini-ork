"""End-to-end smoke test for the changed-line coverage instrument.

Real git, real interpreter. A scratch repo carries a committed ``add`` that a
patch fixes; the CLI is driven as a subprocess exactly as an operator would.
Where ``coverage`` is importable the run must be ``MEASURED`` and name the test
that executed the changed line; where it is absent the run must be
``UNVERIFIED`` with ``failure_kind == "toolchain"`` and never a ratio.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

MODULE_NAME = "mini_ork.verify.changed_lines"
ROOT = Path(__file__).resolve().parents[2]

CALC_BASE = """def add(a, b):
    return a - b


def mul(a, b):
    return a * b
"""

CALC_PATCHED = """def add(a, b):
    return a + b


def mul(a, b):
    return a * b
"""

TEST_CALC = """from calc import add, mul


def test_add():
    assert add(2, 3) == 5


def test_mul():
    assert mul(2, 3) == 6
"""


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo)] + list(args),
        check=True,
        capture_output=True,
        text=True,
    )


def make_repo(path, calc_source):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True, text=True)
    git(path, "config", "user.email", "smoke@example.com")
    git(path, "config", "user.name", "smoke")
    git(path, "config", "commit.gpgsign", "false")
    (path / "calc.py").write_text(calc_source)
    (path / "test_calc.py").write_text(TEST_CALC)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "base")
    return path


def cli_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_cli(repo, args):
    return subprocess.run(
        [sys.executable, "-m", MODULE_NAME, "--repo", str(repo)] + list(args),
        cwd=str(ROOT),
        env=cli_env(),
        capture_output=True,
        text=True,
    )


def coverage_available():
    return importlib.util.find_spec("coverage") is not None


@pytest.fixture
def scratch(tmp_path):
    repo = make_repo(tmp_path / "repo", CALC_BASE)
    (repo / "calc.py").write_text(CALC_PATCHED)
    return repo


def test_smoke_names_the_changed_line_and_the_test_that_ran_it(scratch):
    proc = run_cli(
        scratch,
        ["--base", "HEAD", "--test", "test_calc.py::test_add", "--test", "test_calc.py::test_mul"],
    )
    report = json.loads(proc.stdout)

    if coverage_available():
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert report["status"] == "MEASURED"
        assert report["statements_changed"] >= 1
        assert report["executed_changed"] >= 1
        assert report["coverage_ratio"] is not None
        assert report["tests_touching_change"] == ["test_calc.py::test_add"]
        assert "test_calc.py::test_mul" in report["tests_not_touching_change"]
    else:
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert report["status"] == "UNVERIFIED"
        assert report["status"] != "MEASURED"
        assert report["failure_kind"] == "toolchain"
        assert report["coverage_ratio"] is None


def test_smoke_leaves_the_target_repo_untouched(scratch):
    before = git(scratch, "status", "--porcelain").stdout
    assert before.split() == ["M", "calc.py"]

    proc = run_cli(
        scratch,
        ["--base", "HEAD", "--test", "test_calc.py::test_add", "--test", "test_calc.py::test_mul"],
    )
    assert proc.returncode in (0, 3), proc.stdout + proc.stderr

    after = git(scratch, "status", "--porcelain").stdout
    assert after.split() == ["M", "calc.py"]
    for path in scratch.rglob("*"):
        if ".git" in path.parts:
            continue
        assert "__pycache__" not in path.parts, path
        assert not path.name.startswith("."), path


def test_smoke_reports_a_comment_only_change_as_not_applicable(tmp_path):
    if not coverage_available():
        pytest.skip("coverage is required to prove the comment-only NOT_APPLICABLE case")

    repo = make_repo(tmp_path / "commented", CALC_BASE)
    (repo / "calc.py").write_text(CALC_BASE + "\n# a clarifying comment\n")

    proc = run_cli(
        repo,
        ["--base", "HEAD", "--test", "test_calc.py::test_add", "--test", "test_calc.py::test_mul"],
    )
    report = json.loads(proc.stdout)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["status"] == "NOT_APPLICABLE"
    assert report["statements_changed"] == 0
    assert report["coverage_ratio"] is None
