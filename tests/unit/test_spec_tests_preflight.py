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


OTHER_PLATFORM = {
    "a module this platform lacks": '''\
import sys

import {module}
from pkg import old


def test_it():
    """Kickoff: 'x'."""
    assert {module}.anything and old.sweep(1) == 1
'''.format(module="winreg" if sys.platform != "win32" else "fcntl"),
    "an attribute behind a platform check": '''\
import os
import sys

from pkg import old


def test_it():
    """Kickoff: 'x'."""
    if sys.platform == "plan9":
        os.only_on_plan9()
    assert old.sweep(1) == 1
''',
}


@pytest.mark.parametrize("case", OTHER_PLATFORM)
def test_what_another_platform_has_is_no_fault(tmp_path, case):
    rc, envelope, _target_dir = _run(tmp_path, OTHER_PLATFORM[case])
    assert (rc, envelope["defects"]) == (0, [])
    assert "could not run" not in envelope["note"]


def test_a_suite_that_was_cut_off_is_reported_as_not_checked(tmp_path):
    rc, envelope, _target_dir = _run(tmp_path, '''\
import time


def test_it():
    """Kickoff: 'x'."""
    time.sleep(60)
''', MO_SPEC_PREFLIGHT_TIMEOUT_S="3")
    assert (rc, envelope["defects"]) == (0, [])
    assert "test_spec_x.py" in envelope["note"] and "3 s" in envelope["note"]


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


# ── MO_SPEC_JUDGES: tests that run but cannot be passed ──────────────────────

IMPOSSIBLE = '''\
import pkg.new_feature


def test_union(tmp_path):
    """Kickoff: 'an unreadable cache is a miss'."""
    assert pkg.new_feature.run() == {"a": 1, "b": 1}


def test_fine():
    """Kickoff: 'x'."""
    assert pkg.new_feature.name() == "x"
'''


def _says(*tests: str) -> str:
    return "Here it is:\n" + json.dumps({"defects": [
        {"test": t, "kind": "broken_fixture", "quote": "q", "why": f"why {t}"} for t in tests]})


@pytest.fixture()
def judged(tmp_path, monkeypatch, capsys):
    """Run the verifier in this process with the model calls answered by hand."""
    import importlib.util

    from mini_ork.dispatch import providers
    from mini_ork.dispatch.models import DispatchResult

    def run(replies: dict, *, lanes: str = "one,two", spent: bool = False,
            files: dict | None = None, **env: str):
        target = _target(tmp_path)
        run_dir = tmp_path / "run"
        (run_dir / "spec-tests").mkdir(parents=True)
        for name, source in (files or {"test_spec_x.py": IMPOSSIBLE}).items():
            (run_dir / "spec-tests" / name).write_text(source)
        (tmp_path / "kickoff.md").write_text("# The kickoff text\n")
        (run_dir / "run_profile.json").write_text(
            json.dumps({"kickoff_path": str(tmp_path / "kickoff.md")}))
        if spent:
            (run_dir / "revise" / "spec_test_author").mkdir(parents=True)
        for name in list(os.environ):
            if name.startswith(("MINI_ORK_", "MO_")):
                monkeypatch.delenv(name)
        monkeypatch.setenv("MINI_ORK_RUN_DIR", str(run_dir))
        monkeypatch.setenv("MO_TARGET_CWD", str(target))
        monkeypatch.setenv("MO_SPEC_JUDGES", lanes)
        # The judges' cost rows must not reach the ledger of the checkout under test.
        monkeypatch.setenv("MINI_ORK_DB", str(tmp_path / "state.db"))
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        asked = []

        def dispatch(request):
            asked.append(request)
            reply = replies[request.model]
            if isinstance(reply, Exception):
                raise reply
            return DispatchResult(ok=bool(reply), rc=0 if reply else 1, text=reply,
                                  error="" if reply else "timeout", model=request.model)

        monkeypatch.setattr(providers, "dispatch_model", dispatch)
        spec = importlib.util.spec_from_file_location("preflight_under_test", VERIFIER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        rc = module.main()
        return rc, json.loads(capsys.readouterr().out), asked

    return run


def test_a_test_two_judges_name_goes_back_with_their_reasons(judged):
    rc, envelope, asked = judged({
        "one": _says("test_union", "test_fine"),
        "two": _says("test_spec_x.py::test_union[a]")})
    assert (rc, envelope["verdict"], envelope["defects"]) == (1, "fail", [])
    reason, = envelope["reasons"]
    assert "test_spec_x.py::test_union" in reason and "test_fine" not in reason
    assert "one: why test_union" in reason and "two: why" in reason
    assert "They may be wrong" in reason
    for request in asked:
        assert "# The kickoff text" in request.prompt and "def test_union" in request.prompt


@pytest.mark.parametrize("replies", [
    {"one": _says("test_union"), "two": _says("test_fine")},
    {"one": _says("test_union"), "two": _says()},
    {"one": _says("test_union"), "two": ""},
    {"one": _says("test_union"), "two": '{"defects": []]}'},
    {"one": _says("test_union"), "two": '{"defects": [{"test": "test_union"}]}'},
    {"one": _says("test_union"), "two": RuntimeError("no such lane")},
    {"one": _says("no_such_test"), "two": _says("no_such_test")},
])
def test_without_agreement_on_a_test_the_run_goes_on(judged, replies):
    rc, envelope, _asked = judged(replies)
    assert (rc, envelope["status"]) == (0, "vacuous")
    assert envelope["judges"]["doubted"] == {}


TWO_FILES = {"test_spec_x.py": IMPOSSIBLE, "test_spec_y.py": IMPOSSIBLE}


def test_only_the_file_the_judges_mean_goes_back(judged):
    rc, envelope, _asked = judged({
        "one": _says("test_spec_y.py::test_union"),
        "two": _says("spec-tests/test_spec_y.py::test_union")}, files=TWO_FILES)
    assert rc == 1
    assert list(envelope["judges"]["doubted"]) == ["test_spec_y.py::test_union"]


def test_a_name_that_fits_two_tests_names_neither(judged):
    rc, envelope, _asked = judged({
        "one": _says("test_union"), "two": _says("test_spec_y.py::test_union")}, files=TWO_FILES)
    assert (rc, envelope["judges"]["doubted"]) == (0, {})


def test_a_judge_that_did_not_answer_is_named(judged):
    _rc, envelope, _asked = judged({"one": _says("test_union"), "two": ""})
    assert "two: no answer: timeout" in envelope["checks"][-1]["actual"]


@pytest.mark.parametrize("kwargs", [
    {"spent": True}, {"lanes": "one"}, {"lanes": "one, one"}, {"lanes": ""},
    {"lanes": "opus,sonnet"}, {"MO_REMOTE_NODE": "1"}])
def test_no_model_is_paid_when_its_answer_could_not_be_used(judged, kwargs):
    rc, _envelope, asked = judged({}, **kwargs)
    assert (rc, asked) == (0, [])
