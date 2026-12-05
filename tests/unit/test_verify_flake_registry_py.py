"""Unit tests for :mod:`mini_ork.verify.flake_registry` (VF-K2).

Hermetic: scratch repos and homes under ``tmp_path``, explicit ``environ``
dicts, no network, no credentials. The one multi-process test drives two real
child processes so the ``fcntl`` + ``os.replace`` write path is exercised the
way concurrent code-fix runs would.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from mini_ork.verify import flake_registry as fr

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def _plain_repo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    return repo


def _git_repo(tmp_path, name="repo", origin=None):
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init")
    if origin:
        _git(repo, "remote", "add", "origin", origin)
    return repo


# ── Constants ────────────────────────────────────────────────────────────────


def test_constants():
    assert fr.SCHEMA == "mini-ork.flake-registry/v1"
    assert fr.MODE_ENV == "MO_FLAKE_REGISTRY"
    assert fr.MIN_ENV == "MO_FLAKE_REGISTRY_MIN"
    assert fr.MAX_RUNS_KEPT == 20


# ── mode() ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value,expected", [
    ("", "shadow"),
    ("1", "enforce"),
    ("enforce", "enforce"),
    ("on", "enforce"),
    ("true", "enforce"),
    ("0", "off"),
    ("off", "off"),
    ("false", "off"),
    ("no", "off"),
])
def test_mode_parsing(value, expected):
    assert fr.mode({"MO_FLAKE_REGISTRY": value}) == expected
    assert fr.mode({}) == "shadow"


def test_mode_none_reads_process_env(monkeypatch):
    monkeypatch.delenv("MO_FLAKE_REGISTRY", raising=False)
    assert fr.mode() == "shadow"
    monkeypatch.setenv("MO_FLAKE_REGISTRY", "enforce")
    assert fr.mode() == "enforce"
    monkeypatch.setenv("MO_FLAKE_REGISTRY", "0")
    assert fr.mode() == "off"


def test_mode_typo_falls_back_to_shadow():
    assert fr.mode({"MO_FLAKE_REGISTRY": "enforse"}) == "shadow"
    assert fr.mode({"MO_FLAKE_REGISTRY": "2"}) == "shadow"


# ── repo_key() / registry_path() ────────────────────────────────────────────


def test_repo_key_prefers_origin_url(tmp_path):
    url = "https://example.com/spec-a.git"
    repo = _git_repo(tmp_path, "a", origin=url)
    key, identity = fr.repo_key(repo)
    assert identity == url
    assert key == hashlib.sha256(url.encode()).hexdigest()[:16]
    # A second checkout of the same origin shares the registry key.
    repo_b = _git_repo(tmp_path, "b", origin=url)
    assert fr.repo_key(repo_b)[0] == key


def test_repo_key_without_origin_uses_toplevel(tmp_path):
    repo = _git_repo(tmp_path)
    expected = str(Path(repo).resolve())
    key, identity = fr.repo_key(repo)
    assert identity == expected
    assert key == hashlib.sha256(expected.encode()).hexdigest()[:16]
    sub = repo / "nested" / "deeper"
    sub.mkdir(parents=True)
    assert fr.repo_key(sub)[1] == expected


def test_repo_key_outside_git_uses_realpath(tmp_path):
    repo = _plain_repo(tmp_path, "plain")
    expected = str(Path(repo).resolve())
    key, identity = fr.repo_key(repo)
    assert identity == expected
    assert key == hashlib.sha256(expected.encode()).hexdigest()[:16]


def test_registry_path_configured_and_unconfigured(tmp_path):
    repo = _plain_repo(tmp_path)
    key, _ = fr.repo_key(repo)
    home = tmp_path / "home"
    got = fr.registry_path(repo, {"MINI_ORK_HOME": str(home)})
    assert got is not None
    assert Path(got) == home / "flake-registry" / f"{key}.json"
    assert fr.registry_path(repo, {}) is None
    assert fr.registry_path(repo, {"MINI_ORK_HOME": ""}) is None


# ── record() / load() / known_flaky() ───────────────────────────────────────


def test_record_returns_none_when_unconfigured(tmp_path):
    repo = _plain_repo(tmp_path)
    assert fr.record(repo, flaky=["t::a"], observed=["t::a"], run_id="r1",
                     environ={}) is None
    assert fr.record(repo, flaky=["t::a"], observed=["t::a"], run_id="r1",
                     environ={"MINI_ORK_HOME": ""}) is None


def test_record_mode_off_returns_none_and_writes_nothing(tmp_path):
    repo = _plain_repo(tmp_path)
    home = tmp_path / "home"
    env = {"MINI_ORK_HOME": str(home), "MO_FLAKE_REGISTRY": "0"}
    assert fr.record(repo, flaky=["t::a"], observed=["t::a"], run_id="r1",
                     environ=env) is None
    regdir = home / "flake-registry"
    assert (list(regdir.glob("*.json")) if regdir.exists() else []) == []


def test_record_increments_persists_and_returns(tmp_path):
    repo = _plain_repo(tmp_path)
    env = {"MINI_ORK_HOME": str(tmp_path / "home")}
    first = fr.record(repo, flaky=["t::a"], observed=["t::a", "t::b"],
                      run_id="r1", environ=env)
    assert first is not None
    assert first["schema"] == fr.SCHEMA
    assert first["repo"] == fr.repo_key(repo)[1]
    a = first["tests"]["t::a"]
    assert a["flaky_count"] == 1
    assert a["observed"] == 1
    assert a["runs"] == ["r1"]
    when = datetime.fromisoformat(a["last_flaky"].replace("Z", "+00:00"))
    assert when.utcoffset() == timedelta(0)
    b = first["tests"]["t::b"]
    assert b["observed"] == 1
    assert b["flaky_count"] == 0
    second = fr.record(repo, flaky=["t::a"], observed=["t::a"], run_id="r2",
                       environ=env)
    a2 = second["tests"]["t::a"]
    assert a2["flaky_count"] == 2
    assert a2["observed"] == 2
    assert a2["runs"] == ["r1", "r2"]
    disk = json.loads(Path(fr.registry_path(repo, env)).read_text())
    assert disk == second


def test_record_caps_runs_at_20(tmp_path):
    repo = _plain_repo(tmp_path)
    env = {"MINI_ORK_HOME": str(tmp_path / "home")}
    ret = None
    for i in range(25):
        ret = fr.record(repo, flaky=["t::cap"], observed=["t::cap"],
                        run_id=f"r{i:02d}", environ=env)
    entry = ret["tests"]["t::cap"]
    assert entry["flaky_count"] == 25
    assert entry["observed"] == 25
    assert entry["runs"] == [f"r{i:02d}" for i in range(5, 25)]
    assert len(entry["runs"]) == fr.MAX_RUNS_KEPT == 20


def test_known_flaky_is_sorted_and_respects_min(tmp_path):
    repo = _plain_repo(tmp_path)
    env = {"MINI_ORK_HOME": str(tmp_path / "home")}
    fr.record(repo, flaky=["t::a"], observed=["t::a"], run_id="s1", environ=env)
    fr.record(repo, flaky=["t::a"], observed=["t::a"], run_id="s2", environ=env)
    fr.record(repo, flaky=["t::b"], observed=["t::b"], run_id="s3", environ=env)
    ids = ["t::b", "t::a"]
    assert fr.known_flaky(repo, ids, environ=env) == ["t::a", "t::b"]
    assert fr.known_flaky(
        repo, ids, environ={**env, "MO_FLAKE_REGISTRY_MIN": "2"}) == ["t::a"]
    assert fr.known_flaky(
        repo, ids, environ={**env, "MO_FLAKE_REGISTRY_MIN": "3"}) == []


def test_known_flaky_min_is_clamped(tmp_path):
    repo = _plain_repo(tmp_path)
    env = {"MINI_ORK_HOME": str(tmp_path / "home")}
    fr.record(repo, flaky=["t::a"], observed=["t::a"], run_id="s1", environ=env)
    assert fr.known_flaky(
        repo, ["t::a"], environ={**env, "MO_FLAKE_REGISTRY_MIN": "0"}) == ["t::a"]
    assert fr.known_flaky(
        repo, ["t::a"], environ={**env, "MO_FLAKE_REGISTRY_MIN": "150"}) == []


def test_corrupt_registry_is_reported_and_replaced(tmp_path):
    repo = _plain_repo(tmp_path)
    env = {"MINI_ORK_HOME": str(tmp_path / "home")}
    path = Path(fr.registry_path(repo, env))
    fresh = fr.load(str(path))
    assert fresh["schema"] == fr.SCHEMA
    assert fresh["tests"] == {}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("this is not json {{{")
    broken = fr.load(str(path))
    assert isinstance(broken.get("load_error"), str) and broken["load_error"]
    ret = fr.record(repo, flaky=["t::z"], observed=["t::z"], run_id="fix1",
                    environ=env)
    assert ret is not None
    disk = json.loads(path.read_text())
    assert disk == ret
    assert "load_error" not in disk
    assert disk["tests"]["t::z"]["flaky_count"] == 1
    assert fr.load(str(path)).get("load_error") is None


def test_record_never_raises_oserror_becomes_error_dict(tmp_path):
    repo = _plain_repo(tmp_path)
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the home dir should be")
    env = {"MINI_ORK_HOME": str(blocker)}
    ret = fr.record(repo, flaky=["t::e"], observed=["t::e"], run_id="r1",
                    environ=env)
    assert isinstance(ret, dict)
    assert isinstance(ret.get("error"), str) and ret["error"]


_WORKER_CODE = textwrap.dedent("""
    import sys
    repo, home, tag = sys.argv[1], sys.argv[2], sys.argv[3]
    from mini_ork.verify import flake_registry
    for j in range(20):
        flake_registry.record(repo, flaky=[], observed=["t::mp"],
                              run_id=f"{tag}-{j:02d}",
                              environ={"MINI_ORK_HOME": home})
""")


def test_two_processes_recording_concurrently_lose_no_increment(tmp_path):
    repo = _plain_repo(tmp_path)
    home = tmp_path / "home"
    child_env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(REPO_ROOT)}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _WORKER_CODE, str(repo), str(home), f"w{i}"],
            env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True)
        for i in (1, 2)
    ]
    results = []
    for p in procs:
        p.wait(timeout=240)
        results.append((p.returncode, p.stderr.read()))
    assert all(rc == 0 for rc, _ in results), results
    path = Path(fr.registry_path(repo, {"MINI_ORK_HOME": str(home)}))
    disk = json.loads(path.read_text())
    assert disk["tests"]["t::mp"]["observed"] == 40
