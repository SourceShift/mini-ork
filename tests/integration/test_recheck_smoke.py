"""End-to-end smoke test for ``mini_ork.verify.recheck`` (VF-K12b).

Real git, a real ``python -m pytest`` re-run inside the reconstructed tree, no
model, no docker. A throwaway repository holds ``calc.py`` whose ``add`` is
broken; the run's patch fixes it. The recheck rebuilds ``base + patch`` in a
worktree and re-runs the run's own verification command there.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GIT = ["git", "-c", "user.email=smoke@example.com", "-c", "user.name=Smoke Test"]


def _git(cwd, *args, check=True):
    return subprocess.run(
        GIT + list(args), cwd=str(cwd), capture_output=True, text=True,
        check=check,
    )


def _build_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "test_calc.py").write_text(
        "import calc\n\n\ndef test_add():\n    assert calc.add(2, 3) == 5\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base: add() is wrong")
    return repo


def _patch_fixing_add(repo):
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    patch = _git(repo, "diff").stdout
    _git(repo, "checkout", "--", ".")
    assert "diff --git" in patch
    return patch


def _build_run_dir(tmp_path, sha, patch_text, original):
    rd = tmp_path / "run"
    rd.mkdir()
    verification = (
        f"{shlex.quote(sys.executable)} -m pytest -q "
        "-p no:cacheprovider test_calc.py"
    )
    (rd / "run_profile.json").write_text(
        json.dumps({"verification_command": [verification]})
    )
    (rd / "pre-implementer-ref").write_text(sha + "\n")
    (rd / "framework-edit.diff").write_text(patch_text)
    (rd / "verifier_test.json").write_text(json.dumps(original))
    return rd


def _run_cli(rd, repo, *extra):
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.verify.recheck",
         "--run-dir", str(rd), "--target-repo", str(repo), *extra],
        cwd=str(rd.parent), capture_output=True, text=True, env=env, timeout=300,
    )


def _worktree_count(repo):
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    return sum(1 for line in out.splitlines() if line.startswith("worktree "))


def test_recheck_smoke_reproduced_then_diverged_then_digest_refusal(tmp_path):
    repo = _build_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    patch = _patch_fixing_add(repo)

    # The run claimed a pass; the recheck re-runs the fix and agrees.
    rd = _build_run_dir(tmp_path, sha, patch, {"pass": True, "status": "pass"})

    result = _run_cli(rd, repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "REPRODUCED" in result.stdout
    written = json.loads((rd / "recheck.json").read_text())
    assert written["status"] == "REPRODUCED"
    assert written["base"] == sha
    assert written["tier"] == "local"
    assert written["commands"][0]["rc"] == 0

    # The target repo is untouched: clean tree, one worktree (the main one).
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert (repo / "calc.py").read_text() == "def add(a, b):\n    return a - b\n"
    assert _worktree_count(repo) == 1

    # Original claimed a fail while the recheck passes -> DIVERGED.
    (rd / "verifier_test.json").write_text(
        json.dumps({"pass": False, "status": "fail"})
    )
    result = _run_cli(rd, repo)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "DIVERGED" in result.stdout
    assert json.loads((rd / "recheck.json").read_text())["status"] == "DIVERGED"
    assert _worktree_count(repo) == 1

    # A tag is not content-addressed; refuse it before running anything.
    result = _run_cli(rd, repo, "--image", "busybox:latest")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "digest" in (result.stdout + result.stderr).lower()
    assert json.loads((rd / "recheck.json").read_text())["status"] == "UNVERIFIED"
    assert _worktree_count(repo) == 1

    assert _git(repo, "status", "--porcelain").stdout == ""
