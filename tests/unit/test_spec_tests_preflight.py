"""The spec-tests preflight: a broken blind test goes back to its author before
an implementer run is paid for (`recipes/framework-edit/verifiers/`).

The verifier runs as the executor runs it, against a throwaway git target and a
temp run dir. The point of most cases is the line between a test that is broken
in its own code (sent back) and one that merely fails because the feature does
not exist yet (left alone).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
VERIFIER = REPO / "recipes/framework-edit/verifiers/spec-tests-preflight.py"


def _target(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    (target / "pkg").mkdir(parents=True)
    (target / "pkg" / "__init__.py").write_text("")
    (target / "pkg" / "old.py").write_text("def sweep(root):\n    return root\n")
    git = ["git", "-C", str(target), "-c", "user.name=t", "-c", "user.email=t@t",
           "-c", "commit.gpgsign=false"]
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "base"]):
        subprocess.run([*git, *args], check=True, capture_output=True)
    return target


def _run(tmp_path: Path, source: str, *, spent: bool = False, **env: str):
    target = _target(tmp_path)
    run_dir = tmp_path / "run"
    (run_dir / "spec-tests").mkdir(parents=True)
    (run_dir / "spec-tests" / "test_spec_x.py").write_text(source)
    if spent:
        (run_dir / "revise" / "spec_test_author").mkdir(parents=True)
    child = {k: v for k, v in os.environ.items()
             if not k.startswith(("MINI_ORK_", "MO_", "PYTEST_"))}
    child.update(MINI_ORK_RUN_DIR=str(run_dir), MO_TARGET_CWD=str(target), **env)
    done = subprocess.run([sys.executable, str(VERIFIER)], env=child, cwd=target,
                          capture_output=True, text=True, timeout=120)
    envelope = json.loads(done.stdout)
    assert json.loads((run_dir / "verifier_spec-tests-preflight.json").read_text()) == envelope
    return done.returncode, envelope, target


UNDEFINED_NAME = '''\
import pkg.new_feature


def test_it():
    """Kickoff: 'it returns JSON'."""
    assert json.loads(pkg.new_feature.run()) == {}
'''

BROKEN = {
    "does not parse": "def test_it(:\n    pass\n",
    "module 'sys' has no attribute 'environ'": '''\
import sys


def test_it():
    """Kickoff: 'x'."""
    assert dict(sys.environ)
''',
    "missing 1 required positional argument": '''\
def _build(tmp_path, trees):
    return trees


def test_it(tmp_path):
    """Kickoff: 'x'."""
    assert _build(tmp_path)
''',
    "fixture 'no_such_fixture' not found": '''\
def test_it(no_such_fixture):
    """Kickoff: 'x'."""
''',
    # Only reachable once the missing module is stubbed.
    "(build_run)": '''\
from pkg.new_feature import recheck


def build_run(tmp_path):
    run = tmp_path / "a" / "b"
    run.mkdir()
    return run


def test_it(tmp_path):
    """Kickoff: 'x'."""
    assert recheck(build_run(tmp_path))
''',
    "Incorrect number of bindings": '''\
import sqlite3


def seed():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (a, b)")
    con.execute("INSERT INTO t VALUES (?, ?)", (1,))


def test_it():
    """Kickoff: 'x'."""
    seed()
''',
}


@pytest.mark.parametrize("expected", BROKEN)
def test_a_test_broken_in_its_own_code_goes_back(tmp_path, expected):
    rc, envelope, _target_dir = _run(tmp_path, BROKEN[expected])
    assert rc == 1 and envelope["pass"] is False
    message = {"does not parse": "SyntaxError"}.get(expected, expected)
    assert message in " ".join(envelope["reasons"])


def test_an_undefined_name_is_named_by_ruff_when_it_is_installed(tmp_path):
    pytest.importorskip("ruff")
    rc, envelope, _target_dir = _run(tmp_path, UNDEFINED_NAME)
    assert rc == 1 and envelope["pass"] is False
    assert "Undefined name `json`" in " ".join(envelope["reasons"])


def test_an_undefined_name_goes_back_without_ruff(tmp_path):
    """ruff is a dev tool (the CI test jobs do not install it): running the test
    must catch the same fault."""
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "ruff.py").write_text("raise SystemExit('No module named ruff')\n")
    rc, envelope, _target_dir = _run(tmp_path, UNDEFINED_NAME, PYTHONPATH=str(hidden))
    assert rc == 1 and envelope["pass"] is False
    reasons = " ".join(envelope["reasons"])
    assert "name 'json' is not defined" in reasons and "Undefined name" not in reasons


WAITING_FOR_THE_FEATURE = {
    "missing module": '''\
from pkg.new_feature import run


def test_it():
    """Kickoff: 'x'."""
    assert run() == 1
''',
    "missing attribute": '''\
from pkg import old


def test_it():
    """Kickoff: 'x'."""
    assert old.brand_new(3) == 3
''',
    "a file the change should write, read in a helper": '''\
def read(tmp_path):
    return (tmp_path / "report.json").read_text()


def test_it(tmp_path):
    """Kickoff: 'x'."""
    assert read(tmp_path)
''',
    # The spec file defines a `sweep` too, but the failing call is the real one.
    "a new argument on an existing function": '''\
from pkg import old


class Home:
    def sweep(self):
        return old.sweep("r", dry_run=True)


def test_it():
    """Kickoff: 'x'."""
    assert Home().sweep()
''',
}


@pytest.mark.parametrize("case", WAITING_FOR_THE_FEATURE)
def test_a_failure_that_waits_for_the_feature_is_left_alone(tmp_path, case):
    rc, envelope, _target_dir = _run(tmp_path, WAITING_FOR_THE_FEATURE[case])
    assert (rc, envelope["defects"]) == (0, [])
    # Vacuous: a clean preflight is not evidence about the change.
    assert envelope["status"] == "vacuous"


@pytest.mark.parametrize("kwargs", [
    {"spent": True}, {"MO_REVISE_ROUNDS": "0"}, {"MINI_ORK_RECOVERY_CLOSURE": "implementer"}])
def test_it_never_ends_a_run_it_cannot_send_back(tmp_path, kwargs):
    rc, envelope, _target_dir = _run(tmp_path, UNDEFINED_NAME, **kwargs)
    assert rc == 0 and envelope["status"] == "vacuous"
    assert envelope["defects"]


def test_switched_off(tmp_path):
    rc, envelope, _target_dir = _run(tmp_path, UNDEFINED_NAME, MO_SPEC_PREFLIGHT="0")
    assert rc == 0 and envelope["defects"] == []


def test_the_suite_cannot_write_into_the_target(tmp_path):
    _rc, _envelope, target = _run(tmp_path, '''\
from pathlib import Path


def test_it():
    """Kickoff: 'x'."""
    Path("litter.txt").write_text("x")
''')
    status = subprocess.run(["git", "-C", str(target), "status", "--porcelain"],
                            capture_output=True, text=True, check=True).stdout
    assert status == ""
