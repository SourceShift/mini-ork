"""``mini_ork_worktree.py conflicts`` — trial merges between live branches.

Path claims only catch two branches that name the same file. These tests use the
real git merge on a throwaway topology.
"""
from __future__ import annotations

import json
from pathlib import Path

from test_worktree_script_py import git, repo, run_wt  # noqa: F401

SEED = "".join("line %d\n" % i for i in range(20))


def _seed(repo: dict, **files: str) -> None:  # noqa: F811
    for name, text in files.items():
        (repo["clone"] / name).write_text(text)
        git("add", name, cwd=repo["clone"])
    git("commit", "-m", "files", cwd=repo["clone"])
    git("push", "origin", "HEAD:main", cwd=repo["clone"])
    git("fetch", "origin", cwd=repo["clone"])


def _branch(repo: dict, slug: str, change) -> Path:  # noqa: F811
    done = run_wt(repo, "create", slug)
    assert done.returncode == 0, done.stderr
    wt = repo["worktrees"] / slug
    change(wt)
    git("add", "-A", cwd=wt)
    git("commit", "-m", slug, cwd=wt)
    return wt


def _report(repo: dict, *args: str) -> tuple[int, dict]:  # noqa: F811
    done = run_wt(repo, "conflicts", "--json", *args)
    assert done.stdout.strip(), done.stderr
    return done.returncode, json.loads(done.stdout[done.stdout.index("{"):])


def _edit(name: str, old: str, new: str):
    def change(wt: Path) -> None:
        path = wt / name
        path.write_text(path.read_text().replace(old, new))
    return change


def test_two_branches_editing_the_same_line_are_reported(repo):  # noqa: F811
    _seed(repo, app=SEED)
    _branch(repo, "one", _edit("app", "line 5\n", "ONE\n"))
    _branch(repo, "two", _edit("app", "line 5\n", "TWO\n"))
    rc, report = _report(repo)
    assert rc == 1 and report["main"] == []
    assert report["pairs"] == [{"branches": ["one", "two"], "files": ["app"]}]


def test_a_rename_is_not_mistaken_for_an_unrelated_file(repo):  # noqa: F811
    """No path in common, so claims cannot see it; git follows the rename."""
    _seed(repo, app=SEED)

    def move(wt: Path) -> None:
        git("mv", "app", "core", cwd=wt)
        _edit("core", "line 5\n", "ONE\n")(wt)

    _branch(repo, "mover", move)
    _branch(repo, "editor", _edit("app", "line 5\n", "TWO\n"))
    rc, report = _report(repo)
    assert rc == 1 and report["pairs"][0]["branches"] == ["editor", "mover"]


def test_separate_changes_pass_and_nothing_is_written(repo):  # noqa: F811
    _seed(repo, a=SEED, b=SEED)
    one = _branch(repo, "one", _edit("a", "line 5\n", "ONE\n"))
    _branch(repo, "two", _edit("b", "line 5\n", "TWO\n"))
    refs = git("for-each-ref", cwd=repo["clone"]).stdout
    rc, report = _report(repo)
    assert (rc, report["branches"], report["pairs"]) == (0, 2, [])
    assert git("for-each-ref", cwd=repo["clone"]).stdout == refs
    assert git("status", "--porcelain", cwd=one).stdout == ""


def test_a_branch_behind_main_is_reported_once_not_per_pair(repo):  # noqa: F811
    _seed(repo, app=SEED)
    _branch(repo, "stale", _edit("app", "line 5\n", "STALE\n"))
    _seed(repo, app=SEED.replace("line 5\n", "MAIN\n"))
    _branch(repo, "fresh", _edit("app", "line 15\n", "FRESH\n"))
    rc, report = _report(repo)
    assert rc == 1 and report["pairs"] == []
    assert report["main"] == [{"branch": "stale", "files": ["app"]}]


def test_clean_merges_can_still_fail_the_joint_test(repo):  # noqa: F811
    """One branch renames a function, the other adds a caller of the old name."""
    _seed(repo, **{"lib.py": "def old():\n    return 1\n", "use.py": "import lib\n"})
    _branch(repo, "rename", _edit("lib.py", "old", "new"))
    _branch(repo, "caller", _edit("use.py", "import lib\n", "import lib\nlib.old()\n"))
    assert _report(repo)[0] == 0
    rc, report = _report(repo, "--test-cmd", "python3 use.py")
    assert rc == 1 and report["pairs"] == []
    assert report["tested"][0]["rc"] != 0


def test_a_merge_git_could_not_attempt_is_not_a_pass(repo):  # noqa: F811
    """Unrelated histories: git refuses to merge, so nothing was checked."""
    _seed(repo, app=SEED)
    wt = _branch(repo, "orphan", _edit("app", "line 5\n", "ONE\n"))
    tree = git("rev-parse", "HEAD^{tree}", cwd=wt).stdout.strip()
    root = git("commit-tree", tree, "-m", "no parent", cwd=wt).stdout.strip()
    git("update-ref", "HEAD", root, cwd=wt)
    rc, report = _report(repo)
    assert report["unchecked"] == [["orphan"]]
    assert report["main"] == [] and report["pairs"] == []
    assert rc == 1


def test_a_merge_names_the_branches_it_just_broke(repo):  # noqa: F811
    _seed(repo, app=SEED)
    _branch(repo, "landing", _edit("app", "line 5\n", "ONE\n"))
    _branch(repo, "waiting", _edit("app", "line 5\n", "TWO\n"))
    _branch(repo, "bystander", _edit("app", "line 15\n", "THREE\n"))
    done = run_wt(repo, "merge", "landing", extra_env={
        "MINI_ORK_TEST_CMD": "true", "MO_REVERSION_GUARD_POLL_S": "0"})
    assert done.returncode == 0, done.stderr
    assert "heads-up: waiting now conflicts with main in app" in done.stdout
    assert "bystander" not in done.stdout


def _hook(repo: dict, body: str) -> None:  # noqa: F811
    hook = repo["clone"] / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ncat > /dev/null\n" + body)
    hook.chmod(0o755)


def test_a_refused_push_stops_at_once_and_says_why(repo, tmp_path):  # noqa: F811
    """A hook's refusal is not a lost race: five silent retries once held the
    merge lock for 25 minutes and then blamed a main that had not moved."""
    _branch(repo, "refused", lambda wt: (wt / "new.txt").write_text("x\n"))
    runs = tmp_path / "runs"
    _hook(repo, f"echo run >> '{runs}'\necho 'README panel unavailable'\nexit 1\n")
    done = run_wt(repo, "merge", "refused", extra_env={"MINI_ORK_TEST_CMD": "true"})
    said = done.stdout + done.stderr
    assert done.returncode != 0
    assert "README panel unavailable" in said and "main has not moved" in said
    assert "moving faster" not in said
    assert runs.read_text().count("run") == 1


def test_a_push_that_lost_the_race_is_retried(repo, tmp_path):  # noqa: F811
    """Main moves during the first push; the second one, rebased, lands."""
    _branch(repo, "racer", lambda wt: (wt / "mine.txt").write_text("x\n"))
    origin = git("remote", "get-url", "origin", cwd=repo["clone"]).stdout.strip()
    peer, once = tmp_path / "peer", tmp_path / "once"
    git("clone", "-q", "-b", "main", origin, str(peer), cwd=tmp_path)
    (peer / "theirs.txt").write_text("y\n")
    git("add", "theirs.txt", cwd=peer)
    git("-c", "user.name=p", "-c", "user.email=p@p", "-c", "commit.gpgsign=false",
        "commit", "-qm", "peer", cwd=peer)
    _hook(repo, f"[ -e '{once}' ] && exit 0\ntouch '{once}'\n"
                f"env -u GIT_DIR -u GIT_WORK_TREE git -C '{peer}' push -q origin HEAD:main\n")
    done = run_wt(repo, "merge", "racer", extra_env={"MINI_ORK_TEST_CMD": "true"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert "push won on attempt 2" in done.stdout
    git("fetch", "origin", cwd=repo["clone"])
    names = git("ls-tree", "--name-only", "origin/main", cwd=repo["clone"]).stdout.split()
    assert {"mine.txt", "theirs.txt"} <= set(names)
