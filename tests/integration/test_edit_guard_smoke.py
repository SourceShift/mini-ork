"""End-to-end smoke test for the VF-K5 PreToolUse edit guard.

No claude CLI and no model: load the REAL hook command from
``config/agent-claude-settings.json`` and run it with ``bash -c`` exactly as
Claude Code would, proving the registered command string -- not just the
module -- blocks a broken Write, passes a valid Edit, blocks test-weakening,
and stays silent outside a run.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

import mini_ork

REPO_ROOT = str(Path(mini_ork.__file__).resolve().parents[1])
SETTINGS_PATH = os.path.join(REPO_ROOT, "config", "agent-claude-settings.json")
VALID_PY = "def f():\n    return 1\n"
BROKEN_PY = "def f(:\n"


def _pretooluse():
    with open(SETTINGS_PATH, encoding="utf-8") as fh:
        return json.load(fh)["hooks"]["PreToolUse"]


def _edit_command():
    for entry in _pretooluse():
        terms = {part.strip() for part in entry.get("matcher", "").split("|")}
        if {"Edit", "Write", "MultiEdit"} <= terms:
            hooks = [h for h in entry.get("hooks", []) if h.get("type") == "command"]
            assert hooks, "the edit entry must carry a type:command hook"
            return hooks[0]["command"]
    pytest.fail("no PreToolUse entry covers Edit, Write and MultiEdit")


def _base_env(**extra):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "HOME": os.environ.get("HOME", "/tmp"),
    }
    env.update({key: str(value) for key, value in extra.items()})
    return env


def _run_hook(payload, env, cwd):
    return subprocess.run(
        ["bash", "-c", _edit_command()],
        input=json.dumps(payload),
        env=env,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=120,
    )


def _read_log(run_dir):
    log = Path(run_dir) / "edit-guard.jsonl"
    if not log.exists():
        return []
    return [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _enforce_env(run_dir):
    return _base_env(
        MINI_ORK_RUN_DIR=run_dir,
        MINI_ORK_ROOT=REPO_ROOT,
        MO_EDIT_GUARD="enforce",
    )


def test_smoke_broken_write_blocks_under_enforce(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    m_py = work / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    payload = {"tool_name": "Write", "tool_input": {"file_path": str(m_py), "content": BROKEN_PY}}
    proc = _run_hook(payload, _enforce_env(run_dir), work)

    assert proc.returncode == 2
    assert "syntax-regression" in proc.stderr
    rows = _read_log(run_dir)
    assert len(rows) == 1
    assert rows[0]["decision"] == "blocked"
    assert rows[0]["rule"] == "syntax-regression"
    assert m_py.read_text(encoding="utf-8") == VALID_PY


def test_smoke_valid_edit_passes_silently(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    m_py = work / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sentinel = json.dumps({"sentinel": True}) + "\n"
    (run_dir / "edit-guard.jsonl").write_text(sentinel, encoding="utf-8")

    payload = {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(m_py), "old_string": "return 1", "new_string": "return 2"},
    }
    proc = _run_hook(payload, _enforce_env(run_dir), work)

    assert proc.returncode == 0
    assert proc.stderr == ""
    assert _read_log(run_dir) == [{"sentinel": True}]


def test_smoke_skip_mark_edit_blocks_test_weakening(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    tests_dir = work / "tests"
    tests_dir.mkdir()
    t_py = tests_dir / "test_m.py"
    t_py.write_text("def test_a():\n    assert 1\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    payload = {
        "tool_name": "Edit",
        "tool_input": {
            "file_path": str(t_py),
            "old_string": "def test_a():",
            "new_string": "@pytest.mark.skip\ndef test_a():",
        },
    }
    proc = _run_hook(payload, _enforce_env(run_dir), work)

    assert proc.returncode == 2
    assert "test-weakening" in proc.stderr
    rows = _read_log(run_dir)
    assert rows and rows[0]["rule"] == "test-weakening"
    assert rows[0]["decision"] == "blocked"


def test_smoke_shadow_records_would_block(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    m_py = work / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    payload = {"tool_name": "Write", "tool_input": {"file_path": str(m_py), "content": BROKEN_PY}}
    env = _base_env(MINI_ORK_RUN_DIR=run_dir, MINI_ORK_ROOT=REPO_ROOT)
    proc = _run_hook(payload, env, work)

    assert proc.returncode == 0
    assert proc.stderr == ""
    rows = _read_log(run_dir)
    assert len(rows) == 1
    assert rows[0]["decision"] == "would_block"
    assert rows[0]["rule"] == "syntax-regression"


def test_smoke_no_run_dir_is_a_silent_no_op(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    m_py = work / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")

    payload = {"tool_name": "Write", "tool_input": {"file_path": str(m_py), "content": BROKEN_PY}}
    env = _base_env(MINI_ORK_ROOT=REPO_ROOT, MO_EDIT_GUARD="enforce")
    proc = _run_hook(payload, env, work)

    assert proc.returncode == 0
    assert proc.stderr == ""
    assert list(tmp_path.glob("**/edit-guard.jsonl")) == []


def test_smoke_engine_root_unset_consumes_stdin_and_exits_zero(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    m_py = work / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    payload = {"tool_name": "Write", "tool_input": {"file_path": str(m_py), "content": BROKEN_PY}}
    env = _base_env(MINI_ORK_RUN_DIR=run_dir, MO_EDIT_GUARD="enforce")
    proc = _run_hook(payload, env, work)

    assert proc.returncode == 0
    assert proc.stderr == ""
    assert _read_log(run_dir) == []
