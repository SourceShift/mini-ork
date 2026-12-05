"""Real-pytest smoke for VF-K20: a spec test that breaks in its own code abstains.

No model and no network. A tiny repo holds ``calc.py``; a spec dir holds two
tests that fail before the code under test is reached (a helper called with the
wrong arity, a fixture helper that ``mkdir``s under a missing parent) and one
honest test over ``calc.add``. pytest is invoked the way the verifier invokes it
(``_pytest_argv``), and the captured output is fed to the verifier's classifier
and to its payload path:

* all three failures' worth of suite — the two self-inflicted ones abstain
  (``verdict``/``status`` ``unverified``, ``failure_kind`` ``harness``);
* break ``calc.add`` and the honest test refutes an ``AssertionError``, so the
  mixed suite still fails.

Reproduces the two 2026-12-05 incident shapes that motivated the change.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
VERIFIER = REPO / "recipes" / "framework-edit" / "verifiers" / "spec-tests.py"

SPEC_FILE = "test_spec_calc.py"

# `_sum_pair` is defined in the spec file; calling it with one argument is the
# K3 shape (a wrong-arity call to the test's OWN helper). `build_run_dir` is a
# non-`test_` helper whose `.mkdir()` has no parent — the K12b shape. The third
# test is the one honest probe over the code under test.
SPEC_SUITE = '''\
from pathlib import Path

import calc


def _sum_pair(a, b):
    return a + b


def build_run_dir(tmp):
    (Path(tmp) / "run" / "sub").mkdir()
    return tmp


def test_wrong_arity():
    """Kickoff: a helper called with the wrong arity is the test's own fault."""
    _sum_pair(1)


def test_mkdir(tmp_path):
    """Kickoff: a fixture helper crashes before the code under test is reached."""
    build_run_dir(tmp_path)


def test_correct():
    """Kickoff: add returns the sum of its arguments."""
    assert calc.add(2, 3) == 5
'''


@pytest.fixture(scope="module")
def verifier():
    spec = importlib.util.spec_from_file_location("spec_tests_verifier_smoke", VERIFIER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_repo(tmp_path: Path, name: str, add_body: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    (repo / "calc.py").write_text(
        "def add(a, b):\n"
        f"    {add_body}\n", encoding="utf-8")
    return repo


def _write_run_dir(tmp_path: Path, repo: Path, name: str) -> Path:
    """A run dir the verifier can evaluate: spec-tests/, the author reply and a
    state.db whose `spec_test_author` node_end is in the future."""
    run_dir = tmp_path / name
    spec_dir = run_dir / "spec-tests"
    spec_dir.mkdir(parents=True)
    (spec_dir / SPEC_FILE).write_text(SPEC_SUITE, encoding="utf-8")
    (run_dir / "context-spec_test_author.json").write_text(
        json.dumps({"node": "spec_test_author",
                    "reply": f"authored the smoke suite.\n\nSpec tests written: {SPEC_FILE}\n"}),
        encoding="utf-8")
    db = run_dir / "state.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE run_events ("
                "run_id TEXT, event_type TEXT, created_at INTEGER, payload_json TEXT)")
    con.execute("INSERT INTO run_events VALUES (?, 'node_end', ?, ?)",
                (f"smoke-{name}", int(time.time()) + 600,
                 json.dumps({"node_id": "spec_test_author"})))
    con.commit()
    con.close()
    return run_dir


def _capture_output(verifier, spec_dir: Path, repo: Path) -> str:
    """Run pytest with the verifier's own argv, from the tiny repo's cwd."""
    argv = verifier._pytest_argv(str(spec_dir), "-rA", "--continue-on-collection-errors")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(argv, cwd=str(repo), env=env,
                          capture_output=True, text=True, timeout=120)
    return proc.stdout + proc.stderr


def _run_verifier(verifier, monkeypatch, run_dir: Path, repo: Path) -> tuple[int, dict]:
    monkeypatch.setenv("MINI_ORK_RUN_ID", f"smoke-{run_dir.name}")
    monkeypatch.setenv("MINI_ORK_DB", str(run_dir / "state.db"))
    monkeypatch.setenv("MO_TARGET_CWD", str(repo))
    monkeypatch.setenv("MO_SPEC_TESTS_TIMEOUT_S", "120")
    # The verifier resolves traceback frame paths against ITS cwd; in a real run
    # its cwd IS the target tree and the pytest cwd, so put the smoke in that
    # shape rather than resolving relative paths against the engine checkout.
    monkeypatch.chdir(repo)
    rc = verifier._normal(str(run_dir))
    payload = json.loads(
        (run_dir / "verifier_spec-tests.json").read_text(encoding="utf-8"))
    return rc, payload


def test_real_pytest_output_marks_both_incident_shapes_self_inflicted(
        verifier, tmp_path, monkeypatch):
    """Done-When 4: a real pytest run reproduces the K3 and K12b tracebacks."""
    repo = _write_repo(tmp_path, "repo", "return a + b")
    run_dir = _write_run_dir(tmp_path, repo, "run")
    spec_dir = run_dir / "spec-tests"

    output = _capture_output(verifier, spec_dir, repo)
    monkeypatch.chdir(repo)
    found = verifier.self_inflicted_faults(output, str(spec_dir))

    assert set(found) == {"test_wrong_arity", "test_mkdir"}, found
    assert "test_correct" not in found
    assert "TypeError" in found["test_wrong_arity"]
    assert "FileNotFoundError" in found["test_mkdir"]
    # The reason names the spec file, the line and the function it died in.
    assert "test_spec_calc.py" in found["test_wrong_arity"]
    assert "(test_wrong_arity)" in found["test_wrong_arity"]
    assert "build_run_dir" in found["test_mkdir"]
    for reason in found.values():
        assert reason.startswith("self-inflicted ")
        assert reason.endswith("the code under test was never reached")


def test_all_harness_suite_abstains_and_mixed_suite_still_fails(
        verifier, tmp_path, monkeypatch):
    """Done-When 3: every failure self-inflicted → unverified; an honest
    AssertionError in the same suite → fail."""
    ok_repo = _write_repo(tmp_path, "repo_ok", "return a + b")
    ok_run = _write_run_dir(tmp_path, ok_repo, "run_ok")
    rc, payload = _run_verifier(verifier, monkeypatch, ok_run, ok_repo)

    assert rc == 1, rc
    assert payload["pass"] is False
    assert payload["verdict"] == "unverified", payload["verdict"]
    assert payload["status"] == "unverified", payload.get("status")
    assert payload["failure_kind"] == "harness", payload.get("failure_kind")
    assert sorted(payload["harness_defects"]) == ["test_mkdir", "test_wrong_arity"]
    assert payload["harness_defect_report"]
    assert Path(payload["harness_defect_report"]).is_file()
    # The honest probe passed in the all-harness suite; it is not a failure.
    assert all("test_correct" not in f["test"] for f in payload["failures"])

    broken_repo = _write_repo(tmp_path, "repo_broken", "return a + b + 1")
    broken_run = _write_run_dir(tmp_path, broken_repo, "run_broken")
    rc2, payload2 = _run_verifier(verifier, monkeypatch, broken_run, broken_repo)

    assert rc2 == 1, rc2
    assert payload2["verdict"] == "fail", payload2["verdict"]
    assert payload2.get("status") != "unverified", payload2.get("status")
    assert payload2.get("failure_kind") != "harness", payload2.get("failure_kind")
    assert sorted(payload2["harness_defects"]) == ["test_mkdir", "test_wrong_arity"]
    assert any("test_correct" in f["test"] and "AssertionError" in f.get("error", "")
               for f in payload2["failures"]), payload2["failures"]
    assert not (broken_run / "spec-test-defect.md").exists()
