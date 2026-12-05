"""End-to-end smoke for VF-K1 under a REAL runner: real git, real pytest.

The unit tests pin the verdict arithmetic against fake executables; this file
proves it survives a real ``git`` repository and a real ``python -m pytest``
session, the only place where a wrong test id, a wrong rootdir or a swallowed
exit code could hide.

Each case builds two throwaway repositories under ``tmp_path`` (``base/`` and
``cand/``), each with one committed ``calc.py`` and one committed
``test_calc.py::test_target``. The base's ``test_target`` fails on the FIRST
pytest run in that tree and passes on every later run, made deterministic by a
counter file OUTSIDE both trees whose path the test reads from the
``SMOKE_COUNTER`` environment variable. The candidate's ``test_target`` always
passes.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

from mini_ork.certify import oracle

_CALC_SRC = """\
def add(a, b):
    return a + b
"""

# The candidate tree: always green.
_CAND_TEST_SRC = """\
from calc import add


def test_target():
    assert add(1, 2) == 3
"""

# The base tree: red on its first pytest run, green on every later run.
_BASE_FLAKY_TEST_SRC = """\
import os
from pathlib import Path


def test_target():
    counter = Path(os.environ["SMOKE_COUNTER"])
    runs = int(counter.read_text().strip() or "0") if counter.exists() else 0
    counter.write_text(str(runs + 1))
    assert runs > 0, "deliberate first-run flake in the base tree"
"""

# The base tree: red on every run, so the overlap is stable.
_BASE_ALWAYS_FAIL_TEST_SRC = """\
from calc import add


def test_target():
    assert add(1, 2) == 99
"""


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_AUTHOR_NAME"] = "mini-ork smoke"
    env["GIT_AUTHOR_EMAIL"] = "smoke@example.invalid"
    env["GIT_COMMITTER_NAME"] = "mini-ork smoke"
    env["GIT_COMMITTER_EMAIL"] = "smoke@example.invalid"
    return env


def _make_repo(root: Path, test_src: str) -> Path:
    """A throwaway git repo with one committed calc.py and one test file."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "calc.py").write_text(_CALC_SRC, encoding="utf-8")
    (root / "test_calc.py").write_text(test_src, encoding="utf-8")
    env = _git_env()
    for argv in (
        ["git", "init", "-q"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "smoke fixture"],
    ):
        subprocess.run(
            argv,
            cwd=root,
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    return root


def _replay(base: Path, cand: Path, tmp_path: Path) -> dict:
    """Run the real interpreter's pytest on both trees."""
    cmd = f"{shlex.quote(sys.executable)} -m pytest -p no:cacheprovider"
    return oracle.replay_check(
        cmd,
        base_cwd=str(base),
        candidate_cwd=str(cand),
        candidate_log=str(tmp_path / "cand.log"),
        base_log=str(tmp_path / "base.log"),
    )


def _diagnose(result: dict, tmp_path: Path) -> str:
    """A failure message carrying the replay result and the pytest logs."""
    parts = [f"result={result!r}"]
    for name in ("cand.log", "base.log"):
        log = tmp_path / name
        if log.exists():
            tail = log.read_text(encoding="utf-8", errors="replace")[-1500:]
            parts.append(f"--- {name} ---\n{tail}")
    return "\n".join(parts)


def test_flaky_base_abstains_under_a_real_runner(tmp_path, monkeypatch):
    """A first-run overlap emptied by the flake re-run abstains, not refutes."""
    monkeypatch.setenv("SMOKE_COUNTER", str(tmp_path / "base-runs"))
    base = _make_repo(tmp_path / "base", _BASE_FLAKY_TEST_SRC)
    cand = _make_repo(tmp_path / "cand", _CAND_TEST_SRC)

    result = _replay(base, cand, tmp_path)

    assert result["unverified"] is True, _diagnose(result, tmp_path)
    assert result["flaky_only"] is True, _diagnose(result, tmp_path)
    assert result["passed"] is False, _diagnose(result, tmp_path)
    assert "flaky overlap" in result["reason"], _diagnose(result, tmp_path)
    assert "test_calc.py::test_target" in result["reason"], _diagnose(result, tmp_path)
    assert result["replay"]["flaky"] == ["test_calc.py::test_target"], _diagnose(
        result, tmp_path
    )
    assert result["replay"]["overlap"] == [], _diagnose(result, tmp_path)


def test_always_failing_base_still_passes_under_a_real_runner(tmp_path, monkeypatch):
    """A stable overlap is untouched by the abstention."""
    monkeypatch.setenv("SMOKE_COUNTER", str(tmp_path / "base-runs"))
    base = _make_repo(tmp_path / "base", _BASE_ALWAYS_FAIL_TEST_SRC)
    cand = _make_repo(tmp_path / "cand", _CAND_TEST_SRC)

    result = _replay(base, cand, tmp_path)

    assert result["passed"] is True, _diagnose(result, tmp_path)
    assert result["unverified"] is False, _diagnose(result, tmp_path)
    assert not result.get("flaky_only"), _diagnose(result, tmp_path)
    assert result["replay"]["overlap"] == ["test_calc.py::test_target"], _diagnose(
        result, tmp_path
    )


def test_knob_off_refutes_under_a_real_runner(tmp_path, monkeypatch):
    """MO_REPLAY_FLAKY_ABSTAIN=0 restores the old refutation."""
    monkeypatch.setenv("SMOKE_COUNTER", str(tmp_path / "base-runs"))
    monkeypatch.setenv(oracle.FLAKY_ABSTAIN_ENV, "0")
    base = _make_repo(tmp_path / "base", _BASE_FLAKY_TEST_SRC)
    cand = _make_repo(tmp_path / "cand", _CAND_TEST_SRC)

    result = _replay(base, cand, tmp_path)

    assert result["unverified"] is False, _diagnose(result, tmp_path)
    assert result["passed"] is False, _diagnose(result, tmp_path)
    assert not result.get("flaky_only"), _diagnose(result, tmp_path)
    assert result["reason"].startswith("tests-do-not-exercise-change (flaky:"), (
        _diagnose(result, tmp_path)
    )
    assert result["replay"]["flaky"] == ["test_calc.py::test_target"], _diagnose(
        result, tmp_path
    )
