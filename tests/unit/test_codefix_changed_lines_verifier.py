"""Unit tests for the changed-line wiring in the code-fix test verifier (VF-K9).

The verifier is driven IN PROCESS, exactly the way
``tests/unit/test_replay_antigaming.py`` and
``tests/unit/test_codefix_flake_registry_verifier.py`` drive it: a fresh module
is loaded from its file, ``run_suite`` is stubbed green, ``_run_replay_check``
returns a passing replay with an overlap, and
``mini_ork.verify.changed_lines.measure`` is stubbed so the payload block can be
asserted hermetically. Adequacy, certify and the flake registry are off so the
replay-pass path has one variable left.

The block is an instrument, never a gate: none of these tests expect ``pass``
or the exit code to change because of it.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

import mini_ork.verify.changed_lines as changed_lines

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFIER_PATH = REPO_ROOT / "recipes" / "code-fix" / "verifiers" / "test.py"

PYTEST_CMD = f"{sys.executable} -m pytest --version"
NON_PYTEST_CMD = "echo jest"          # recognised by replay, not pytest
OVERLAP = ["tests/test_calc.py::test_add", "tests/test_calc.py::test_other"]


@pytest.fixture
def load_verifier(tmp_path, monkeypatch):
    """Load a fresh verifier module instance under a scrubbed environment."""
    counter = {"n": 0}

    def _load(cmd=PYTEST_CMD, env=None):
        counter["n"] += 1
        home = tmp_path / f"home-{counter['n']}"
        workdir = tmp_path / f"repo-{counter['n']}"
        (home / "runs").mkdir(parents=True)
        workdir.mkdir()
        monkeypatch.chdir(workdir)
        monkeypatch.setenv("MINI_ORK_HOME", str(home))
        monkeypatch.setenv("MINI_ORK_RUN_ID", f"cl-unit-{uuid.uuid4().hex[:8]}")
        monkeypatch.delenv("MINI_ORK_RUN_DIR", raising=False)
        monkeypatch.setenv("MINI_ORK_TEST_CMD", cmd)
        monkeypatch.setenv("MO_SUITE_ADEQUACY", "0")
        monkeypatch.setenv("MO_CODEFIX_CERTIFY", "0")
        monkeypatch.setenv("MO_FLAKE_REGISTRY", "0")
        monkeypatch.setenv("MO_CODEFIX_REPLAY", "1")
        monkeypatch.setenv("MO_ALLOW_TEST_CHANGES", "1")
        for knob in ("MO_CHANGED_LINES", "MO_CHANGED_LINES_PYTHON",
                     "MO_CHANGED_LINES_TIMEOUT_S"):
            monkeypatch.delenv(knob, raising=False)
        for key, value in (env or {}).items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        spec = importlib.util.spec_from_file_location(
            f"cl_unit_verifier_{counter['n']}", VERIFIER_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        # No real suite run: every path here is green and driven by the stubs.
        monkeypatch.setattr(module, "run_suite", lambda log, env=None: 0)
        return module

    return _load


def _passing_replay(overlap):
    return {
        "passed": True,
        "reason": "tests exercise the change",
        "unverified": False,
        "weak": False,
        "replay": {
            "overlap": list(overlap),
            "strong_overlap": list(overlap),
            "candidate_passed": list(overlap),
            "base_failed": list(overlap),
            "overlaid_tests": [],
        },
    }


def _report(status="MEASURED", statements=3, executed=2, touching=(), reason=""):
    return {
        "schema": "mini-ork.changed-lines/v1",
        "status": status,
        "reason": reason,
        "failure_kind": None,
        "base": "HEAD",
        "changed": {"calc.py": [2, 3, 4]},
        "statements_changed": statements,
        "executed_changed": executed,
        "coverage_ratio": (
            round(executed / statements, 3)
            if status == "MEASURED" and statements
            else None
        ),
        "executed": {"calc.py": [2, 3]},
        "not_executed": {"calc.py": [4]},
        "tests_touching_change": sorted(touching),
        "tests_not_touching_change": [],
        "tool": {"python": sys.executable, "coverage": "7.6.1"},
    }


def _install(module, monkeypatch, overlap, report=None, error=None):
    """Stub ``changed_lines.measure`` + ``_run_replay_check``; record calls."""
    calls = []

    def fake_measure(repo, base, test_ids, *, python=None, timeout_s=None, **kwargs):
        calls.append({
            "repo": repo,
            "base": base,
            "tests": list(test_ids),
            "python": python,
            "timeout_s": timeout_s,
            "kwargs": kwargs,
        })
        if error is not None:
            raise error
        return report

    monkeypatch.setattr(changed_lines, "measure", fake_measure)
    monkeypatch.setattr(module, "_run_replay_check", lambda: _passing_replay(overlap))
    return calls


def _run(module, capsys):
    rc = module.main()
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines, "verifier emitted no JSON payload"
    return rc, json.loads(lines[-1])


def test_header_documents_knobs_and_helper_exists(load_verifier):
    header = []
    for line in VERIFIER_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith(("import ", "from ")):
            break
        header.append(line)
    text = "\n".join(header)
    for name in ("MO_CHANGED_LINES", "MO_CHANGED_LINES_PYTHON",
                 "MO_CHANGED_LINES_TIMEOUT_S"):
        assert name in text, f"{name} missing from the header comment block"

    module = load_verifier()
    assert callable(getattr(module, "_measure_changed_lines", None))


def test_shadow_touching_records_block(load_verifier, monkeypatch, capsys):
    module = load_verifier()
    calls = _install(
        module, monkeypatch, OVERLAP,
        report=_report(touching=["tests/test_calc.py::test_add"]),
    )
    rc, payload = _run(module, capsys)

    assert rc == 0 and payload["pass"] is True
    assert len(calls) == 1, "measure must run once after a replay PASS"
    block = payload["changed_lines"]
    assert block["mode"] == "shadow"
    assert block["status"] == "MEASURED"
    assert block["overlap_touching"] == ["tests/test_calc.py::test_add"]
    assert block["would_block"] is False
    assert {"mode", "status", "reason", "statements_changed", "executed_changed",
            "coverage_ratio", "overlap_touching", "would_block"} <= set(block)


def test_shadow_no_touching_would_block_but_pass_unchanged(
        load_verifier, monkeypatch, capsys):
    module = load_verifier()
    _install(module, monkeypatch, OVERLAP, report=_report(touching=[]))
    rc, payload = _run(module, capsys)

    block = payload["changed_lines"]
    assert block["mode"] == "shadow"
    assert block["overlap_touching"] == []
    assert block["would_block"] is True
    assert payload["pass"] is True
    assert rc == 0


def test_unverified_measurement_never_blocks(load_verifier, monkeypatch, capsys):
    module = load_verifier()
    _install(module, monkeypatch, OVERLAP,
             report=_report(status="UNVERIFIED",
                            reason="toolchain missing module: coverage"))
    rc, payload = _run(module, capsys)

    block = payload["changed_lines"]
    assert block["status"] == "UNVERIFIED"
    assert block["would_block"] is False
    assert payload["pass"] is True
    assert rc == 0


def test_measure_exception_recorded_and_verifier_still_passes(
        load_verifier, monkeypatch, capsys):
    module = load_verifier()
    _install(module, monkeypatch, OVERLAP, error=RuntimeError("boom"))
    rc, payload = _run(module, capsys)

    block = payload["changed_lines"]
    assert block["mode"] == "shadow"
    assert block["status"] == "UNVERIFIED"
    assert block["reason"] == "RuntimeError: boom"
    assert block["would_block"] is False
    assert payload["pass"] is True
    assert rc == 0


@pytest.mark.parametrize("token", ["0", "off"])
def test_off_mode_no_key_no_measurement(load_verifier, monkeypatch, capsys, token):
    module = load_verifier(env={"MO_CHANGED_LINES": token})
    calls = _install(module, monkeypatch, OVERLAP, report=_report(touching=[]))
    rc, payload = _run(module, capsys)

    assert calls == []
    assert "changed_lines" not in payload
    assert "changed_lines" not in json.dumps(payload)
    assert payload["pass"] is True
    assert rc == 0


def test_non_pytest_command_no_measurement(load_verifier, monkeypatch, capsys):
    # `echo jest` passes the replay-applicability gate but is not pytest.
    module = load_verifier(cmd=NON_PYTEST_CMD)
    calls = _install(module, monkeypatch, OVERLAP, report=_report(touching=[]))
    rc, payload = _run(module, capsys)

    assert calls == []
    assert "changed_lines" not in payload
    assert payload["pass"] is True
    assert rc == 0


def test_gate_mode_records_block_but_leaves_verifier_result(
        load_verifier, monkeypatch, capsys):
    module = load_verifier(env={"MO_CHANGED_LINES": "gate"})
    _install(module, monkeypatch, OVERLAP, report=_report(touching=[]))
    rc, payload = _run(module, capsys)

    block = payload["changed_lines"]
    assert block["mode"] == "gate"
    assert block["would_block"] is True
    assert payload["pass"] is True
    assert rc == 0


def test_measure_args_and_env_plumbing(load_verifier, monkeypatch, capsys):
    unsorted_overlap = ["tests/b.py::test_z", "tests/a.py::test_a"]
    module = load_verifier(env={"MO_CHANGED_LINES_PYTHON": "/usr/spec-python",
                                "MO_CHANGED_LINES_TIMEOUT_S": "42"})
    calls = _install(module, monkeypatch, unsorted_overlap,
                     report=_report(touching=[]))
    cwd_at_call = Path.cwd()
    _run(module, capsys)

    assert len(calls) == 1
    assert calls[0]["repo"] == str(cwd_at_call)
    assert calls[0]["base"], "the measurement base ref must be non-empty"
    assert calls[0]["tests"] == sorted(unsorted_overlap)
    assert calls[0]["python"] == "/usr/spec-python"
    assert float(calls[0]["timeout_s"]) == 42.0

    defaults = load_verifier()
    calls2 = _install(defaults, monkeypatch, unsorted_overlap,
                      report=_report(touching=[]))
    _run(defaults, capsys)
    assert calls2[0]["python"] == sys.executable
    assert float(calls2[0]["timeout_s"]) == 300.0


def test_measure_runs_with_the_child_env_and_restores_it(
        load_verifier, monkeypatch, capsys):
    """The measurement executes agent-authored tests: scrub like every other run.

    `changed_lines.measure` snapshots `dict(os.environ)` for its coverage
    subprocess, so the verifier must call it inside the same environment the
    target suite gets (`_child_env()`): no provider credentials, no live
    mini-ork state pointers, no `MO_*` lane keys — restored afterwards.
    """
    module = load_verifier()          # fixture already sets MINI_ORK_HOME/RUN_ID
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-FAKE-LEAK")
    monkeypatch.setenv("MINI_ORK_DB", "/tmp/operator-live.db")
    monkeypatch.setenv("MINI_ORK_SECRETS", "/tmp/operator-secrets.sh")
    seen = {}

    def fake_measure(repo, base, test_ids, *, python=None, timeout_s=None, **kwargs):
        seen["env"] = dict(os.environ)
        return _report(touching=[])

    monkeypatch.setattr(changed_lines, "measure", fake_measure)
    monkeypatch.setattr(module, "_run_replay_check", lambda: _passing_replay(OVERLAP))
    rc, payload = _run(module, capsys)

    assert rc == 0 and payload["pass"] is True
    assert seen.get("env"), "changed_lines.measure was not called"
    for leaked in ("ANTHROPIC_API_KEY", "MINI_ORK_DB", "MINI_ORK_SECRETS",
                   "MINI_ORK_HOME", "MINI_ORK_RUN_ID"):
        assert leaked not in seen["env"], f"{leaked} leaked into the measurement env"
    assert not [k for k in seen["env"] if k.startswith("MO_")], \
        "MO_* lane keys leaked into the measurement env"
    # The scrub is scoped: the operator's environment is restored afterwards.
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-FAKE-LEAK"
    assert os.environ["MINI_ORK_DB"] == "/tmp/operator-live.db"
    assert os.environ["MINI_ORK_SECRETS"] == "/tmp/operator-secrets.sh"


@pytest.mark.parametrize(
    "report",
    [
        _report(status="NOT_APPLICABLE", statements=0, executed=0),
        _report(status="MEASURED", statements=0, executed=0),
    ],
    ids=["not-applicable", "zero-statements"],
)
def test_would_block_requires_measured_and_a_changed_statement(
        load_verifier, monkeypatch, capsys, report):
    module = load_verifier()
    _install(module, monkeypatch, OVERLAP, report=report)
    rc, payload = _run(module, capsys)

    block = payload["changed_lines"]
    assert block["would_block"] is False
    assert payload["pass"] is True
    assert rc == 0


def test_block_is_appended_after_existing_keys(load_verifier, monkeypatch, capsys):
    module = load_verifier()
    _install(module, monkeypatch, OVERLAP,
             report=_report(touching=["tests/test_calc.py::test_add"]))
    _rc, payload = _run(module, capsys)

    assert list(payload.keys())[-1] == "changed_lines"


def test_no_measurement_without_a_replay_pass(load_verifier, monkeypatch, capsys):
    module = load_verifier()
    calls = _install(module, monkeypatch, ["tests/test_x.py::test_a"],
                     report=_report(touching=[]))
    failing = _passing_replay(["tests/test_x.py::test_a"])
    failing["passed"] = False
    failing["reason"] = "tests-do-not-exercise-change"
    monkeypatch.setattr(module, "_run_replay_check", lambda: failing)
    rc, payload = _run(module, capsys)

    assert calls == []
    assert "changed_lines" not in payload
    assert payload["pass"] is False
    assert rc == 1
