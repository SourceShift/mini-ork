"""Smoke test for the per-repo flake registry (VF-K2).

Real git, real files, no model: a scratch git repo with an ``origin`` remote
and a ``MINI_ORK_HOME`` under ``tmp_path``. Three simulated runs exercise the
accumulation the code-fix verifier performs, then the module CLI is run as a
subprocess and must print the same on-disk record (exit 0), or exit 3 when the
registry is unconfigured.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from mini_ork.verify import flake_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


def _scratch_repo(tmp_path):
    """A real git repo with an `origin` remote configured to a fake URL."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True,
                   capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://example.com/flake-smoke.git"], check=True,
                   capture_output=True, text=True)
    return repo


def _run_cli(repo, env_extra):
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(REPO_ROOT)}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.verify.flake_registry",
         "--repo", str(repo), "--json"],
        capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
        timeout=180,
    )


def test_three_runs_accumulate_counts_and_min_thresholds(tmp_path):
    repo = _scratch_repo(tmp_path)
    home = tmp_path / "home"
    env = {"MINI_ORK_HOME": str(home)}
    for run_id, flaky in (("smoke-1", ["t::a"]), ("smoke-2", []),
                          ("smoke-3", ["t::a"])):
        observed = sorted(set(flaky) | {"t::a"})
        flake_registry.record(repo, flaky=flaky, observed=observed,
                              run_id=run_id, environ=env)
    path = Path(flake_registry.registry_path(repo, env))
    disk = json.loads(path.read_text())
    entry = disk["tests"]["t::a"]
    assert entry["flaky_count"] == 2
    assert entry["observed"] == 3
    assert flake_registry.known_flaky(
        repo, ["t::a"],
        environ={**env, "MO_FLAKE_REGISTRY_MIN": "2"}) == ["t::a"]
    assert flake_registry.known_flaky(
        repo, ["t::a"],
        environ={**env, "MO_FLAKE_REGISTRY_MIN": "3"}) == []


def test_cli_prints_the_on_disk_record_and_exits_0(tmp_path):
    repo = _scratch_repo(tmp_path)
    home = tmp_path / "home"
    env = {"MINI_ORK_HOME": str(home)}
    flake_registry.record(repo, flaky=["t::a"], observed=["t::a"],
                          run_id="cli-seed", environ=env)
    proc = _run_cli(repo, {"MINI_ORK_HOME": str(home)})
    assert proc.returncode == 0, proc.stderr
    printed = json.loads(
        [ln for ln in proc.stdout.splitlines() if ln.strip()][-1])
    disk = json.loads(Path(flake_registry.registry_path(repo, env)).read_text())
    assert printed == disk


def test_cli_exits_3_when_unconfigured(tmp_path):
    repo = _scratch_repo(tmp_path)
    proc = _run_cli(repo, {})  # no MINI_ORK_HOME in the child env
    assert proc.returncode == 3
