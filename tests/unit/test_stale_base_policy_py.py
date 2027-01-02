"""``MO_STALE_BASE``: what happens when a run starts from a behind checkout.

M1-1a made a run base on ``origin/main`` when the launching checkout is behind.
That fixed the wrong tree silently. This policy decides whether the operator is
told (``warn``, the default), the run is refused (``refuse``), or nothing is said
(``allow``) — and an unrecognised value must be loud rather than ignored.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from mini_ork import workspaces as ws_mod
from mini_ork.runtime import placement
from mini_ork.runtime.run_roots import RunRoots

REPO = Path(__file__).resolve().parents[2]
POLICY_ENV = "MO_STALE_BASE"


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, check=False)


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    project.mkdir()
    assert _git(["init", "-b", "main"], project).returncode == 0
    _git(["config", "user.name", "Test"], project)
    _git(["config", "user.email", "test@example.com"], project)
    (project / "a.txt").write_text("one\n", encoding="utf-8")
    assert _git(["add", "a.txt"], project).returncode == 0
    assert _git(["commit", "-m", "init"], project).returncode == 0
    return project


def _origin_main_ahead_by(project: Path, n: int = 1) -> tuple[str, str]:
    """Commit *n* times on a side branch, point origin/main at it, return (c0, cn)."""
    c0 = _git(["rev-parse", "HEAD"], project).stdout.strip()
    assert _git(["checkout", "-q", "-b", "upstream"], project).returncode == 0
    for i in range(n):
        (project / f"n{i}.txt").write_text("x\n", encoding="utf-8")
        _git(["add", f"n{i}.txt"], project)
        assert _git(["commit", "-m", f"up {i}"], project).returncode == 0
    cn = _git(["rev-parse", "HEAD"], project).stdout.strip()
    _git(["update-ref", "refs/remotes/origin/main", cn], project)
    assert _git(["checkout", "-q", "main"], project).returncode == 0
    return c0, cn


def _run_dir(tmp_path: Path) -> Path:
    run_dir = tmp_path / "runs" / "run-stale"
    run_dir.mkdir(parents=True)
    (run_dir / "run_profile.json").write_text(
        json.dumps({"recipe": "code-fix", "kickoff_path": str(tmp_path / "k.md")}),
        encoding="utf-8")
    return run_dir


def _roots(project: Path, home: Path, run_dir: Path) -> RunRoots:
    return RunRoots(target=str(project), run_dir=str(run_dir),
                    home=str(home), engine=str(REPO))


# ── R1: the warn line (default policy) ──────────────────────────────────────


def test_r1_warn_emits_one_line_naming_run_origin_and_count(tmp_path, capsys):
    project = _project(tmp_path)
    c0, c1 = _origin_main_ahead_by(project)
    home, run_dir = tmp_path / "home", _run_dir(tmp_path)
    home.mkdir()

    roots = placement.prepare(str(run_dir), _roots(project, home, run_dir),
                              env={placement.SPLIT_ENV: "1"})

    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if "behind" in ln]
    assert len(lines) == 1, f"expected exactly one staleness line, got: {err!r}"
    line = lines[0]
    assert "run-stale" in line
    assert c1[:12] in line or c1 in line
    assert "1 commit(s) behind" in line
    assert "fetch or rebase" in line
    # and it really did base on origin/main
    assert _git(["rev-parse", "HEAD"], Path(roots.target)).stdout.strip() == c1


def test_r1_warn_counts_every_commit_behind(tmp_path, capsys):
    project = _project(tmp_path)
    _c0, c3 = _origin_main_ahead_by(project, n=3)
    home, run_dir = tmp_path / "home", _run_dir(tmp_path)
    home.mkdir()
    placement.prepare(str(run_dir), _roots(project, home, run_dir),
                      env={placement.SPLIT_ENV: "1"})
    err = capsys.readouterr().err
    assert "3 commit(s) behind" in err, err
    assert c3[:12] in err


# ── R2: refuse before any worktree exists ───────────────────────────────────


def test_r2_refuse_raises_before_creating_anything(tmp_path, capsys):
    project = _project(tmp_path)
    _origin_main_ahead_by(project)
    home, run_dir = tmp_path / "home", _run_dir(tmp_path)
    home.mkdir()

    with pytest.raises(placement.PlacementError) as exc:
        placement.prepare(str(run_dir), _roots(project, home, run_dir),
                          env={placement.SPLIT_ENV: "1", POLICY_ENV: "refuse"})

    message = str(exc.value)
    assert "1 commit(s) behind" in message, message
    assert "git fetch" in message, message
    assert f"{POLICY_ENV}=allow" in message, message
    # refused BEFORE the worktree existed, and no record either
    assert ws_mod.load(home, "run-stale") is None
    assert not (tmp_path / "proj-worktrees").exists()


# ── R3: allow is silent and still prefers origin/main ───────────────────────


def test_r3_allow_is_silent_and_still_bases_on_origin_main(tmp_path, capsys):
    project = _project(tmp_path)
    _c0, c1 = _origin_main_ahead_by(project)
    home, run_dir = tmp_path / "home", _run_dir(tmp_path)
    home.mkdir()

    roots = placement.prepare(str(run_dir), _roots(project, home, run_dir),
                              env={placement.SPLIT_ENV: "1", POLICY_ENV: "allow"})
    assert capsys.readouterr().err == ""
    assert _git(["rev-parse", "HEAD"], Path(roots.target)).stdout.strip() == c1


# ── R4: equal or ahead is silent under every policy ─────────────────────────


@pytest.mark.parametrize("policy", ["warn", "refuse", "allow"])
def test_r4_equal_is_silent(tmp_path, capsys, policy):
    project = _project(tmp_path)
    head = _git(["rev-parse", "HEAD"], project).stdout.strip()
    _git(["update-ref", "refs/remotes/origin/main", head], project)
    home, run_dir = tmp_path / "home", _run_dir(tmp_path)
    home.mkdir()
    placement.prepare(str(run_dir), _roots(project, home, run_dir),
                      env={placement.SPLIT_ENV: "1", POLICY_ENV: policy})
    assert capsys.readouterr().err == ""


def test_r4_ahead_is_silent_under_refuse(tmp_path, capsys):
    """Local commits ahead must never be read as staleness."""
    project = _project(tmp_path)
    c0 = _git(["rev-parse", "HEAD"], project).stdout.strip()
    (project / "local.txt").write_text("local\n", encoding="utf-8")
    _git(["add", "local.txt"], project)
    assert _git(["commit", "-m", "local only"], project).returncode == 0
    ahead = _git(["rev-parse", "HEAD"], project).stdout.strip()
    _git(["update-ref", "refs/remotes/origin/main", c0], project)
    home, run_dir = tmp_path / "home", _run_dir(tmp_path)
    home.mkdir()

    roots = placement.prepare(str(run_dir), _roots(project, home, run_dir),
                              env={placement.SPLIT_ENV: "1", POLICY_ENV: "refuse"})
    assert capsys.readouterr().err == ""
    assert _git(["rev-parse", "HEAD"], Path(roots.target)).stdout.strip() == ahead


# ── R5: an unrecognised value is loud ───────────────────────────────────────


def test_r5_bogus_policy_raises_naming_valid_values(tmp_path):
    project = _project(tmp_path)
    _origin_main_ahead_by(project)
    home, run_dir = tmp_path / "home", _run_dir(tmp_path)
    home.mkdir()
    with pytest.raises(Exception) as exc:
        placement.prepare(str(run_dir), _roots(project, home, run_dir),
                          env={placement.SPLIT_ENV: "1", POLICY_ENV: "bogus"})
    message = str(exc.value)
    assert POLICY_ENV in message or "MO_STALE_BASE" in message, message
    for valid in ("warn", "refuse", "allow"):
        assert valid in message, f"{valid!r} missing from {message!r}"


def test_policy_defaults_to_warn(monkeypatch):
    monkeypatch.delenv(POLICY_ENV, raising=False)
    assert ws_mod.stale_base_policy({}) == "warn"
