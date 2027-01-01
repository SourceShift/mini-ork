"""The merge driver must refuse to push commits with the wrong identity.

Red-on-old: before this guard, 507121c2..964c5bc0 landed four commits whose
author was the operator but whose committer was the machine default, because
the merge rebases and a rebase re-creates each commit — preserving the author
and taking the committer from the rebasing process. Nothing checked the
committer, so the wrong one reached main silently.

These tests build real git repositories (no network, no model calls) and call
the exact function the driver calls immediately before `git push origin
HEAD:main`.
"""

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "mini_ork_worktree.py"

# Neutral addresses on purpose: this repo is public and the merge scrubber
# refuses a real operator address in committed files. The guard reads the
# expected identity from MO_IDENTITY_NAME/MO_IDENTITY_EMAIL (or local git
# config), so the tests declare their own rather than hardcoding anyone's.
GOOD_NAME = "Test Operator"
GOOD_EMAIL = "operator@example.invalid"
BAD_NAME = "Some Other Committer"
BAD_EMAIL = "committer@example.invalid"


def _load():
    spec = importlib.util.spec_from_file_location("mo_worktree_guard", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def wg(monkeypatch):
    monkeypatch.setenv("MO_IDENTITY_NAME", GOOD_NAME)
    monkeypatch.setenv("MO_IDENTITY_EMAIL", GOOD_EMAIL)
    monkeypatch.delenv("MO_SKIP_IDENTITY_GUARD", raising=False)
    return _load()


def test_identity_is_read_from_the_environment_not_hardcoded(wg):
    """No operator address may live in this public repo."""
    source = (REPO / "scripts" / "mini_ork_worktree.py").read_text(encoding="utf-8")
    # the expected identity is looked up, never spelled out in a public repo
    assert "MO_IDENTITY_EMAIL" in source
    # no literal address of any kind is spelled out in the driver
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", source), \
        "the driver must not embed an email address"
    assert wg.expected_identity() == (GOOD_NAME, GOOD_EMAIL)


def test_no_identity_declared_skips_with_a_visible_note(wg, monkeypatch, capsys):
    monkeypatch.delenv("MO_IDENTITY_NAME", raising=False)
    monkeypatch.delenv("MO_IDENTITY_EMAIL", raising=False)
    monkeypatch.setattr(wg, "git", lambda *a, **k: type("R", (), {"stdout": ""})())
    assert wg.expected_identity() is None
    wg._identity_guard("/nonexistent")
    assert "no operator identity declared" in capsys.readouterr().err


def _git(cwd, *args, env=None):
    base = {
        "GIT_AUTHOR_NAME": GOOD_NAME,
        "GIT_AUTHOR_EMAIL": GOOD_EMAIL,
        "GIT_COMMITTER_NAME": GOOD_NAME,
        "GIT_COMMITTER_EMAIL": GOOD_EMAIL,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    if env:
        base.update(env)
    subprocess.run(["git", *args], cwd=cwd, env=base, check=True,
                   capture_output=True, text=True)
    return base


def _repo(tmp_path):
    """origin (bare) + a clone with one commit already on origin/main."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "remote", "add", "origin", str(origin))
    (work / "a.txt").write_text("a\n")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-m", "base")
    _git(work, "push", "origin", "HEAD:main")
    _git(work, "fetch", "origin")
    return origin, work


def _commit(work, name, email, msg):
    (work / f"{msg}.txt").write_text("x\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", msg, env={
        "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email,
    })


# ── the case that actually happened ─────────────────────────────────────────


def test_rebase_shaped_commit_is_caught(wg, tmp_path):
    """Author Amir, committer R.A. Freidoony — exactly what a rebase produces."""
    origin, work = _repo(tmp_path)
    _commit(work, GOOD_NAME, GOOD_EMAIL, "authored-right")
    # make the committer wrong without touching the author, as a rebase does
    _git(work, "commit", "--amend", "-m", "authored-right", env={
        "GIT_COMMITTER_NAME": BAD_NAME, "GIT_COMMITTER_EMAIL": BAD_EMAIL,
    })

    wrong = wg.commits_with_wrong_identity(str(work))
    assert len(wrong) == 1
    assert f"author={GOOD_NAME} <{GOOD_EMAIL}>" in wrong[0]
    assert f"committer={BAD_NAME} <{BAD_EMAIL}>" in wrong[0]


def test_guard_refuses_and_pushes_nothing(wg, tmp_path, capsys):
    origin, work = _repo(tmp_path)
    _commit(work, GOOD_NAME, GOOD_EMAIL, "bad-committer")
    _git(work, "commit", "--amend", "-m", "bad-committer", env={
        "GIT_COMMITTER_NAME": BAD_NAME, "GIT_COMMITTER_EMAIL": BAD_EMAIL,
    })
    before = subprocess.run(["git", "--git-dir", str(origin), "rev-parse", "main"],
                            capture_output=True, text=True).stdout.strip()

    with pytest.raises(SystemExit) as exc:
        wg._identity_guard(str(work))
    assert exc.value.code == 1

    err = capsys.readouterr().err
    # the operator-visible surface: die() writes stderr
    assert "identity guard: REFUSING to push to main" in err
    assert f"committer={BAD_NAME} <{BAD_EMAIL}>" in err
    assert "export GIT_COMMITTER_NAME" in err
    assert "Do not edit git config" in err
    assert err.count("[mo-worktree]") >= 1 and "[mo-worktree] [mo-worktree]" not in err

    after = subprocess.run(["git", "--git-dir", str(origin), "rev-parse", "main"],
                           capture_output=True, text=True).stdout.strip()
    assert after == before, "the guard must refuse before anything is pushed"


def test_wrong_author_is_also_caught(wg, tmp_path):
    origin, work = _repo(tmp_path)
    _commit(work, BAD_NAME, BAD_EMAIL, "wrong-author")
    wrong = wg.commits_with_wrong_identity(str(work))
    assert len(wrong) == 1
    assert f"author={BAD_NAME}" in wrong[0]


# ── the pass case ───────────────────────────────────────────────────────────


def test_correct_range_passes(wg, tmp_path):
    origin, work = _repo(tmp_path)
    _commit(work, GOOD_NAME, GOOD_EMAIL, "one")
    _commit(work, GOOD_NAME, GOOD_EMAIL, "two")
    assert wg.commits_with_wrong_identity(str(work)) == []
    wg._identity_guard(str(work))  # must not raise


def test_clean_range_after_rebase_of_several_commits(wg, tmp_path):
    """Base drift: origin/main moved, so all branch commits are re-applied."""
    origin, work = _repo(tmp_path)
    _commit(work, GOOD_NAME, GOOD_EMAIL, "c1")
    _commit(work, GOOD_NAME, GOOD_EMAIL, "c2")
    # upstream moves, forcing a replay of both commits
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "clone", str(origin), ".")
    _git(other, "config", "user.name", GOOD_NAME)
    _git(other, "config", "user.email", GOOD_EMAIL)
    (other / "upstream.txt").write_text("u\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "upstream")
    _git(other, "push", "origin", "HEAD:main")

    _git(work, "fetch", "origin")
    _git(work, "rebase", "origin/main")
    assert wg.commits_with_wrong_identity(str(work)) == []
    wg._identity_guard(str(work))


def test_drift_rebase_that_restamps_the_committer_is_caught(wg, tmp_path):
    """Same replay, but the rebase runs without the identity env — the real bug."""
    origin, work = _repo(tmp_path)
    _commit(work, GOOD_NAME, GOOD_EMAIL, "c1")
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "clone", str(origin), ".")
    (other / "upstream.txt").write_text("u\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "upstream")
    _git(other, "push", "origin", "HEAD:main")

    _git(work, "fetch", "origin")
    # a rebase with the repo default identity re-stamps the committer
    _git(work, "rebase", "origin/main", env={
        "GIT_COMMITTER_NAME": BAD_NAME, "GIT_COMMITTER_EMAIL": BAD_EMAIL,
    })
    wrong = wg.commits_with_wrong_identity(str(work))
    assert wrong, "a re-stamped committer must be caught"
    assert f"committer={BAD_NAME}" in wrong[0]


# ── env pass-through (settled empirically, not assumed) ─────────────────────


def test_git_identity_env_reaches_the_rebase_and_push(wg):
    """The driver must not sanitise GIT_* away from its children.

    Verified from source: the rebase runs with `{**os.environ, ...}` and the
    push uses _push_env(), which copies os.environ minus only
    MO_REVIEW_PRECHECKED_PATCH. So the identity survives — provided the operator
    exported it around the whole merge command.
    """
    import inspect

    source = inspect.getsource(wg)
    assert 'rebase_env = {**os.environ, "MO_REVISION_GUARD_DISABLED": "1"}' in source \
        or "rebase_env = {**os.environ" in source
    assert 'MO_REVIEW_PRECHECKED_PATCH' in source
    push_env_src = inspect.getsource(wg._push_env)
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        assert key not in push_env_src, "the push env must not filter identity vars"


def test_guard_can_be_waived_only_explicitly(wg, tmp_path, monkeypatch):
    origin, work = _repo(tmp_path)
    _commit(work, BAD_NAME, BAD_EMAIL, "wrong")
    monkeypatch.setenv("MO_SKIP_IDENTITY_GUARD", "1")
    wg._identity_guard(str(work))  # waived, must not raise
