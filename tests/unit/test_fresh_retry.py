"""``MO_REVISE_FRESH_TREE``: a revise round that starts from a clean tree.

Real git repositories throughout: the point of the module is what ends up on
disk after a reset.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mini_ork.orchestration import fresh_retry as fr


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("MO_REVISE_FRESH_TREE", "MO_REVISE_FRESH_TREE_HOLDOUT", "MO_PLACEMENT",
                 "MINI_ORK_RECOVERY_FROM", "MINI_ORK_RECOVERY_CLOSURE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def fresh(monkeypatch):
    monkeypatch.setenv("MO_REVISE_FRESH_TREE", "on")
    monkeypatch.setenv("MO_REVISE_FRESH_TREE_HOLDOUT", "0")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "target"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for name, text in {"a.py": "x = 1\n", "gone.py": "keep me\n", "mine.py": "old\n",
                       ".gitignore": "*.cache\n"}.items():
        (root / name).write_text(text)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    # What the first attempt must find again: an uncommitted edit, an acceptance
    # test written by an earlier node, and a staged change.
    (root / "mine.py").write_text("my uncommitted edit\n")
    (root / "test_spec.py").write_text("assert True\n")
    (root / "staged.py").write_text("staged\n")
    _git(root, "add", "staged.py")
    return root


def _state(root: Path) -> tuple[dict, str]:
    files = {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
             if p.is_file() and ".git" not in p.relative_to(root).parts}
    return files, _git(root, "status", "--porcelain")


def _failed_attempt(root: Path) -> None:
    (root / "a.py").write_text("x = 'wrong'\n")
    (root / "gone.py").unlink()
    (root / "mine.py").write_text("overwritten\n")
    (root / "test_spec.py").write_text("assert False\n")
    (root / "pkg").mkdir()
    (root / "pkg" / "new file.py").write_text("new\n")
    _git(root, "add", "pkg")


def _records(run: Path) -> list[dict]:
    return json.loads((run / fr.RECORD_FILE).read_text())


def _run_dir(tmp_path: Path) -> Path:
    run = tmp_path / "run-1"
    run.mkdir()
    return run


def test_off_by_default_and_writes_nothing(repo, tmp_path):
    run = _run_dir(tmp_path)
    fr.remember(str(repo), str(run), "run-1")
    assert fr.start_round(str(run), "run-1", 1) is False
    assert list(run.iterdir()) == []


def test_the_arm_is_fixed_per_run_and_split_by_the_holdout(monkeypatch):
    monkeypatch.setenv("MO_REVISE_FRESH_TREE", "on")
    arms = [fr.arm(f"run-{i}") for i in range(400)]
    assert arms == [fr.arm(f"run-{i}") for i in range(400)]
    assert 150 < arms.count("fresh") < 250
    monkeypatch.setenv("MO_REVISE_FRESH_TREE_HOLDOUT", "1")
    assert {fr.arm(f"run-{i}") for i in range(50)} == {"continue"}


def test_a_fresh_round_brings_back_exactly_the_tree_before_the_attempt(
        repo, tmp_path, fresh):
    run = _run_dir(tmp_path)
    before = _state(repo)
    fr.remember(str(repo), str(run), "run-1")
    assert _state(repo) == before  # taking the snapshot changes nothing
    (run / "implementer-summary.json").write_text('{"files_changed": ["a.py"]}')
    _failed_attempt(repo)
    wrong = _state(repo)[0]

    assert fr.start_round(str(run), "run-1", 1) is True
    assert _state(repo) == before
    entry = _records(run)[0]
    assert (entry["arm"], entry["eligible"], entry["reset"]) == ("fresh", True, True)
    # Nothing was thrown away.
    assert _git(repo, "show", entry["saved"] + ":pkg/new file.py") == "new\n"
    patch = run / "revise" / "round-1" / "discarded.patch"
    _git(repo, "apply", "--whitespace=nowarn", str(patch))
    assert _state(repo)[0] == wrong
    # The old summary names files that are gone; it moved with its attempt.
    assert not (run / "implementer-summary.json").exists()


def test_a_second_fresh_round_goes_back_to_the_same_start(repo, tmp_path, fresh):
    run = _run_dir(tmp_path)
    before = _state(repo)
    fr.remember(str(repo), str(run), "run-1")
    for round_no in (1, 2):
        _failed_attempt(repo)
        fr.remember(str(repo), str(run), "run-1")  # later attempts must not re-record it
        assert fr.start_round(str(run), "run-1", round_no) is True
        assert _state(repo) == before
        assert not (repo / "pkg").exists()  # an empty folder is still importable


def test_the_continue_arm_is_recorded_and_untouched(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("MO_REVISE_FRESH_TREE", "on")
    monkeypatch.setenv("MO_REVISE_FRESH_TREE_HOLDOUT", "1")
    run = _run_dir(tmp_path)
    fr.remember(str(repo), str(run), "run-1")
    _failed_attempt(repo)
    after = _state(repo)
    assert fr.start_round(str(run), "run-1", 1) is False
    assert _state(repo) == after
    assert _records(run)[0] == {"arm": "continue", "node": "", "round": 1,
                                "eligible": True, "reset": False, "why": ""}


@pytest.mark.parametrize("ignored", [False, True])
def test_mini_orks_own_state_is_never_put_back(repo, tmp_path, fresh, ignored):
    """Undoing .mini-ork would erase the run record itself."""
    if ignored:
        (repo / ".gitignore").write_text("*.cache\n.mini-ork/\n")
    state = repo / ".mini-ork"
    state.mkdir()
    (state / "state.db").write_text("before")
    run = _run_dir(tmp_path)
    fr.remember(str(repo), str(run), "run-1")
    _failed_attempt(repo)
    (state / "state.db").write_text("after")
    assert fr.start_round(str(run), "run-1", 1) is True
    assert (state / "state.db").read_text() == "after"
    assert (repo / "a.py").read_text() == "x = 1\n"


def _commit(repo, monkeypatch):
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "the attempt committed")
    return {}


@pytest.mark.parametrize("change, why", [
    (_commit, "commits"),
    (lambda repo, mp: mp.setenv("MO_PLACEMENT", "remote") or {}, "remote"),
    (lambda repo, mp: {"alone": False}, "another node"),
    (lambda repo, mp: mp.setenv("MINI_ORK_RECOVERY_FROM", "test") or {}, "recovered"),
])
def test_a_run_that_cannot_be_reset_continues_and_is_left_out(
        repo, tmp_path, fresh, monkeypatch, change, why):
    run = _run_dir(tmp_path)
    fr.remember(str(repo), str(run), "run-1")
    _failed_attempt(repo)
    kwargs = change(repo, monkeypatch)
    after = _state(repo)
    assert fr.start_round(str(run), "run-1", 1, **kwargs) is False
    assert _state(repo) == after
    entry = _records(run)[0]
    assert entry["eligible"] is False and why in entry["why"]


@pytest.mark.parametrize("fail_at", ["half way", "wrong result"])
def test_a_reset_that_goes_wrong_leaves_the_failed_attempt_whole(
        repo, tmp_path, fresh, monkeypatch, fail_at):
    run = _run_dir(tmp_path)
    fr.remember(str(repo), str(run), "run-1")
    _failed_attempt(repo)
    after = _state(repo)[0]
    real, calls = fr._write_tree_over, []

    def broken(target, have, want, index):
        calls.append(want)
        if len(calls) > 1:
            return real(target, have, want, index)
        os.remove(os.path.join(target, "a.py"))
        if fail_at == "half way":
            raise OSError("disk full")

    monkeypatch.setattr(fr, "_write_tree_over", broken)
    assert fr.start_round(str(run), "run-1", 1) is False
    assert _state(repo)[0] == after
    entry = _records(run)[0]
    assert entry["reset"] is False and "kept the failed attempt" in entry["why"]


def test_a_reset_that_cannot_be_undone_stops_the_round(repo, tmp_path, fresh, monkeypatch):
    """The next attempt must not be told that its last edits are in place."""
    run = _run_dir(tmp_path)
    fr.remember(str(repo), str(run), "run-1")
    _failed_attempt(repo)

    def broken(target, have, want, index):
        raise OSError("disk full")

    monkeypatch.setattr(fr, "_write_tree_over", broken)
    with pytest.raises(fr.TreeDamaged, match="refs/mini-ork/retry/run-1/round-1"):
        fr.start_round(str(run), "run-1", 1)
    entry = _records(run)[0]
    assert entry["reset"] is False and "so did undoing it" in entry["why"]
    saved = _git(repo, "show", "refs/mini-ork/retry/run-1/round-1:a.py")
    assert saved == "x = 'wrong'\n"


@pytest.mark.parametrize("fail_at", ["summary", "index"])
def test_a_failure_after_the_files_are_back_undoes_the_reset(
        repo, tmp_path, fresh, monkeypatch, fail_at):
    """Otherwise the round is called a continuation on top of a clean tree."""
    run = _run_dir(tmp_path)
    fr.remember(str(repo), str(run), "run-1")
    summary = run / "implementer-summary.json"
    summary.write_text('{"files_changed": ["a.py"]}')
    _failed_attempt(repo)
    after = _state(repo)
    if fail_at == "summary":
        real_remove = os.remove
        monkeypatch.setattr(fr.os, "remove", lambda p: (
            (_ for _ in ()).throw(OSError("busy")) if str(p) == str(summary)
            else real_remove(p)))
    else:
        real_git = fr._git

        def locked(target, *args, index="", stdin=None):
            if args[0] == "read-tree" and not index:
                raise subprocess.CalledProcessError(128, "git read-tree")
            return real_git(target, *args, index=index, stdin=stdin)

        monkeypatch.setattr(fr, "_git", locked)
    assert fr.start_round(str(run), "run-1", 1) is False
    assert _state(repo) == after
    assert json.loads(summary.read_text()) == {"files_changed": ["a.py"]}
    assert "kept the failed attempt" in _records(run)[0]["why"]


@pytest.mark.parametrize("text", ["[]", '"x"', "{}", "{not json",
                                  '{"target": 5, "head": 1, "tree": 2, "staged": 3, "staged_tree": 4}'])
def test_a_damaged_snapshot_record_means_the_round_continues(repo, tmp_path, fresh, text):
    run = _run_dir(tmp_path)
    (run / fr.BEFORE_FILE).write_text(text)
    _failed_attempt(repo)
    after = _state(repo)
    assert fr.start_round(str(run), "run-1", 1) is False
    assert _state(repo) == after
    assert _records(run)[0]["reset"] is False


def test_a_damaged_list_of_rounds_does_not_stop_the_run(repo, tmp_path, fresh):
    run = _run_dir(tmp_path)
    fr.remember(str(repo), str(run), "run-1")
    (run / fr.RECORD_FILE).write_text("{}")
    _failed_attempt(repo)
    assert fr.start_round(str(run), "run-1", 1) is True
    assert (run / fr.RECORD_FILE).read_text() == "{}"


def test_a_file_replaced_by_a_folder_and_back(repo, tmp_path, fresh):
    (repo / "link").symlink_to("a.py")
    run = _run_dir(tmp_path)
    before = _state(repo)
    fr.remember(str(repo), str(run), "run-1")
    (repo / "a.py").unlink()
    (repo / "a.py").mkdir()
    (repo / "a.py" / "inner.py").write_text("1\n")
    (repo / "link").unlink()
    (repo / "link").write_text("no longer a link\n")
    assert fr.start_round(str(run), "run-1", 1) is True
    assert _state(repo) == before
    assert (repo / "link").is_symlink()
