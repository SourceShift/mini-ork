"""Unit tests for the code-fix test verifier's candidate-diff recorder.

VF-K22: every code-fix test-verifier run with a known base records the exact
patch it judged — tracked changes PLUS every untracked, non-ignored file —
to ``<run_dir>/candidate.diff`` so ``mini_ork.verify.recheck`` can rebuild the
verified tree. The recorder is an instrument: it never changes the verdict,
never adds a payload key, and never writes the real index.

Hermetic: a throwaway git repo per test under pytest's ``tmp_path``.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFIER_PATH = REPO_ROOT / "recipes" / "code-fix" / "verifiers" / "test.py"

FIX_MARKER = "+    return a + b"
UNTRACKED_TEST = "tests/test_calc.py"
NESTED_UNTRACKED = "tests/nested/test_new.py"
IGNORED_MARKER = "SHOULD_NOT_BE_IN_DIFF_9f2e"


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )


def _make_repo(root: Path):
    """Scratch repo whose base commit carries a buggy tracked module."""
    repo = root / "repo"
    repo.mkdir()
    if _git(repo, "init", "-q", "-b", "main").returncode != 0:
        _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "unit@example.com")
    _git(repo, "config", "user.name", "unit")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / ".gitignore").write_text("ignored.txt\n__pycache__/\n*.pyc\n")
    _git(repo, "add", "-A")
    assert _git(repo, "commit", "-q", "-m", "base").returncode == 0
    return repo, _git(repo, "rev-parse", "HEAD").stdout.strip()


def _make_run_dir(home: Path, run_id: str, base_sha=None) -> Path:
    run_dir = home / "runs" / run_id
    run_dir.mkdir(parents=True)
    if base_sha is not None:
        (run_dir / "pre-implementer-ref").write_text(base_sha + "\n")
    return run_dir


def _dirty_candidate(repo: Path):
    """Tracked fix plus two new untracked test files (one nested)."""
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "tests").mkdir()
    (repo / UNTRACKED_TEST).write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    (repo / "tests" / "nested").mkdir()
    (repo / NESTED_UNTRACKED).write_text(
        "from calc import add\n\n\ndef test_nested():\n    assert add(1, 1) == 2\n"
    )


def _load_verifier(monkeypatch, home: Path, run_id: str, cwd: Path, knob=None):
    """Load the verifier fresh with this test's env and cwd in place.

    Never registered in ``sys.modules``: each test gets its own module object,
    so the module-level ``LOG_DIR`` binds to this test's ``MINI_ORK_HOME``.
    """
    assert VERIFIER_PATH.is_file(), f"verifier missing at {VERIFIER_PATH}"
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_RUN_ID", run_id)
    # Never executed on a direct recorder call; set so module import does not
    # fall into auto-detection against the scratch repo.
    monkeypatch.setenv("MINI_ORK_TEST_CMD", "true")
    if knob is None:
        monkeypatch.delenv("MO_CODEFIX_CANDIDATE_DIFF", raising=False)
    else:
        monkeypatch.setenv("MO_CODEFIX_CANDIDATE_DIFF", knob)
    monkeypatch.chdir(cwd)
    spec = importlib.util.spec_from_file_location(
        "cfv_candidate_diff_unit", str(VERIFIER_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _apply_check_on_base(repo: Path, base: str, diff: Path, dest: Path) -> int:
    """``git apply --check`` the diff on a fresh checkout of ``base``."""
    added = _git(repo, "worktree", "add", "--detach", str(dest), base)
    assert added.returncode == 0, added.stderr
    try:
        return _git(dest, "apply", "--check", str(diff)).returncode
    finally:
        _git(repo, "worktree", "remove", "--force", str(dest))
        shutil.rmtree(dest, ignore_errors=True)


def test_records_tracked_and_untracked_and_applies_to_base(tmp_path, monkeypatch):
    """The dirty-tree/HEAD-equal shape still records, and the diff applies back."""
    repo, sha = _make_repo(tmp_path)
    _dirty_candidate(repo)
    home = tmp_path / "home"
    run_dir = _make_run_dir(home, "run-a", sha)
    mod = _load_verifier(monkeypatch, home, "run-a", repo)

    mod._write_candidate_diff()

    diff = run_dir / "candidate.diff"
    assert diff.is_file(), f"no candidate.diff at {diff}"
    text = diff.read_text(errors="replace")
    assert FIX_MARKER in text, "tracked modification missing from candidate.diff"
    assert f"+++ b/{UNTRACKED_TEST}" in text, "untracked file missing"
    assert f"+++ b/{NESTED_UNTRACKED}" in text, "nested untracked file missing"
    assert _apply_check_on_base(repo, sha, diff, tmp_path / "wt-a") == 0


def test_committed_candidate_diffs_against_recorded_base(tmp_path, monkeypatch):
    """A committed fix diffs against the recorded pre-implementer ref, not HEAD."""
    repo, sha = _make_repo(tmp_path)
    _dirty_candidate(repo)
    assert _git(repo, "add", "-A").returncode == 0
    assert _git(repo, "commit", "-q", "-m", "fix").returncode == 0
    home = tmp_path / "home"
    run_dir = _make_run_dir(home, "run-j", sha)
    mod = _load_verifier(monkeypatch, home, "run-j", repo)

    mod._write_candidate_diff()

    diff = run_dir / "candidate.diff"
    assert diff.is_file(), f"no candidate.diff at {diff}"
    text = diff.read_text(errors="replace")
    assert FIX_MARKER in text, "committed fix missing from candidate.diff"
    assert f"+++ b/{UNTRACKED_TEST}" in text, "committed new test missing"
    assert _apply_check_on_base(repo, sha, diff, tmp_path / "wt-j") == 0


def test_empty_change_writes_nothing_and_clears_stale(tmp_path, monkeypatch):
    """A clean (empty) change removes a stale diff from an earlier round."""
    repo, sha = _make_repo(tmp_path)
    home = tmp_path / "home"
    run_dir = _make_run_dir(home, "run-d", sha)
    stale = run_dir / "candidate.diff"
    stale.write_text("STALE FROM AN EARLIER ROUND\n")
    mod = _load_verifier(monkeypatch, home, "run-d", repo)

    mod._write_candidate_diff()

    assert not stale.exists(), "clean tree must leave no candidate.diff"


def test_real_index_never_changed(tmp_path, monkeypatch):
    """The real index (and therefore staged state) is untouched."""
    repo, sha = _make_repo(tmp_path)
    _dirty_candidate(repo)
    home = tmp_path / "home"
    run_dir = _make_run_dir(home, "run-b", sha)
    mod = _load_verifier(monkeypatch, home, "run-b", repo)

    def snapshot():
        return (
            _git(repo, "status", "--porcelain").stdout,
            _git(repo, "diff", "--cached", "--name-only").stdout,
            _git(repo, "ls-files", "--others", "--exclude-standard").stdout,
        )

    before = snapshot()
    mod._write_candidate_diff()
    assert snapshot() == before, "index or worktree state changed"
    porcelain = _git(repo, "status", "--porcelain").stdout.replace("\r", "")
    assert " A " not in porcelain, porcelain
    assert (run_dir / "candidate.diff").is_file()


def test_ignored_files_excluded_untracked_included(tmp_path, monkeypatch):
    """Ignored files stay out; non-ignored untracked files stay in."""
    repo, sha = _make_repo(tmp_path)
    _dirty_candidate(repo)
    (repo / "ignored.txt").write_text(IGNORED_MARKER + "\n")
    home = tmp_path / "home"
    run_dir = _make_run_dir(home, "run-c", sha)
    mod = _load_verifier(monkeypatch, home, "run-c", repo)

    mod._write_candidate_diff()

    text = (run_dir / "candidate.diff").read_text(errors="replace")
    assert IGNORED_MARKER not in text, "ignored file leaked into candidate.diff"
    assert "__pycache__" not in text, "ignored pyc leaked into candidate.diff"
    assert f"+++ b/{NESTED_UNTRACKED}" in text, "untracked file missing"


def test_knob_off_writes_nothing(tmp_path, monkeypatch):
    """``MO_CODEFIX_CANDIDATE_DIFF=0`` disables the write (default on)."""
    repo, sha = _make_repo(tmp_path)
    _dirty_candidate(repo)
    home = tmp_path / "home"
    run_dir = _make_run_dir(home, "run-e", sha)
    mod = _load_verifier(monkeypatch, home, "run-e", repo, knob="0")

    mod._write_candidate_diff()

    assert not (run_dir / "candidate.diff").exists()


def test_git_failure_swallowed_with_note(tmp_path, monkeypatch, capsys):
    """A non-repo cwd never raises and leaves a ``candidate_diff_error`` note."""
    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()
    home = tmp_path / "home"
    run_dir = _make_run_dir(home, "run-g")
    mod = _load_verifier(monkeypatch, home, "run-g", not_a_repo)

    mod._write_candidate_diff()          # must not raise

    log_path = home / "runs" / "run-g" / "verifier_test.log"
    noted = (
        log_path.exists()
        and "candidate_diff_error" in log_path.read_text(errors="replace")
    )
    if not noted:
        noted = "candidate_diff_error" in capsys.readouterr().err
    assert noted, "swallowed failure left no candidate_diff_error note"
    assert not (run_dir / "candidate.diff").exists()
