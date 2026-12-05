"""Unit tests for the VF-K5 deterministic PreToolUse edit guard.

The guard is a spend-saver, not a verdict source: it refuses broken, sealed
and test-weakening edits at the tool call, fails open on its own errors, and
lands in shadow mode unless ``MO_EDIT_GUARD`` opts into enforce.
"""
from __future__ import annotations

import io
import json
import os

import pytest

from mini_ork.verify import edit_guard

VALID_PY = "def f():\n    return 1\n"
BROKEN_PY = "def f(:\n"
VALID_JSON = '{"a": 1}\n'
BROKEN_JSON = '{"a": [1,\n'


def _check(path, pre, post, run_dir, environ=None):
    return edit_guard.check(path, pre, post, run_dir=str(run_dir), environ=environ or {})


def _log_rows(run_dir):
    log = os.path.join(str(run_dir), "edit-guard.jsonl")
    if not os.path.exists(log):
        return []
    with open(log, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh.read().splitlines() if line.strip()]


# ── mode ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "shadow", "banana", "TRUE"])
def test_mode_defaults_to_shadow(value):
    environ = {} if value is None else {"MO_EDIT_GUARD": value}
    assert edit_guard.mode(environ) == "shadow"


@pytest.mark.parametrize("value", ["1", "enforce", "on", "true"])
def test_mode_enforce(value):
    assert edit_guard.mode({"MO_EDIT_GUARD": value}) == "enforce"


@pytest.mark.parametrize("value", ["0", "off", "false", "no"])
def test_mode_off(value):
    assert edit_guard.mode({"MO_EDIT_GUARD": value}) == "off"


# ── post_content ─────────────────────────────────────────────────────────────


def test_post_content_write_ignores_pre():
    tool_input = {"file_path": "m.py", "content": VALID_PY}
    assert edit_guard.post_content("Write", tool_input, BROKEN_PY) == VALID_PY
    assert edit_guard.post_content("Write", tool_input, None) == VALID_PY


def test_post_content_edit_first_occurrence_and_replace_all():
    first = {"file_path": "x.py", "old_string": "X", "new_string": "Y"}
    assert edit_guard.post_content("Edit", first, "aXbXc") == "aYbXc"
    every = dict(first, replace_all=True)
    assert edit_guard.post_content("Edit", every, "aXbXc") == "aYbYc"


def test_post_content_missing_old_string_has_no_opinion():
    missing = {"file_path": "x.py", "old_string": "ZZZ", "new_string": "Y"}
    assert edit_guard.post_content("Edit", missing, "aXbXc") is None
    assert edit_guard.post_content("Edit", missing, None) is None


def test_post_content_multiedit_applies_in_order():
    tool_input = {
        "file_path": "x.py",
        "edits": [
            {"old_string": "b", "new_string": "a"},
            {"old_string": "a", "new_string": "c"},
        ],
    }
    assert edit_guard.post_content("MultiEdit", tool_input, "b") == "c"


def test_post_content_multiedit_replace_all_and_missing():
    replace_all = {
        "file_path": "x.py",
        "edits": [{"old_string": "X", "new_string": "Y", "replace_all": True}],
    }
    assert edit_guard.post_content("MultiEdit", replace_all, "aXbXc") == "aYbYc"
    missing = {
        "file_path": "x.py",
        "edits": [{"old_string": "zzz", "new_string": "q"}],
    }
    assert edit_guard.post_content("MultiEdit", missing, "hello") is None


# ── sealed-path ──────────────────────────────────────────────────────────────


def test_sealed_path_under_independent_checks(tmp_path):
    run_dir = tmp_path / "run"
    for sealed in (
        run_dir / "independent-checks" / "result.txt",
        run_dir / "independent-checks" / "sub" / "r.txt",
    ):
        rules = [f["rule"] for f in _check(sealed, "x", "y", run_dir)]
        assert rules == ["sealed-path"], sealed


def test_sealed_path_git_segment_but_not_gitignore(tmp_path):
    run_dir = tmp_path / "run"
    git_path = tmp_path / "repo" / ".git" / "hooks" / "pre-commit"
    assert [f["rule"] for f in _check(git_path, "x", "y", run_dir)] == ["sealed-path"]
    gitignore = tmp_path / "repo" / ".gitignore"
    assert _check(gitignore, "old\n", "new\n", run_dir) == []


# ── syntax-regression ────────────────────────────────────────────────────────


def test_new_py_file_with_syntax_error_is_flagged(tmp_path):
    findings = _check(tmp_path / "brand_new.py", None, BROKEN_PY, tmp_path / "run")
    assert [f["rule"] for f in findings] == ["syntax-regression"]
    assert "brand_new.py" in findings[0]["detail"]
    assert ":1:" in findings[0]["detail"]


def test_existing_compiling_py_file_broken_by_edit_is_flagged(tmp_path):
    findings = _check(tmp_path / "m.py", VALID_PY, BROKEN_PY, tmp_path / "run")
    assert [f["rule"] for f in findings] == ["syntax-regression"]


def test_already_broken_file_is_never_flagged(tmp_path):
    run_dir = tmp_path / "run"
    assert _check(tmp_path / "m.py", "def broken(:\n", "def worse(:\n", run_dir) == []
    assert _check(tmp_path / "m.py", "def broken(:\n", VALID_PY, run_dir) == []


def test_json_syntax_regression(tmp_path):
    run_dir = tmp_path / "run"
    assert [f["rule"] for f in _check(tmp_path / "c.json", VALID_JSON, BROKEN_JSON, run_dir)] == [
        "syntax-regression"
    ]
    assert [f["rule"] for f in _check(tmp_path / "c.json", None, BROKEN_JSON, run_dir)] == [
        "syntax-regression"
    ]
    assert _check(tmp_path / "c.json", VALID_JSON, '{"b": 2}\n', run_dir) == []


def test_valid_or_non_source_edits_are_not_flagged(tmp_path):
    run_dir = tmp_path / "run"
    assert _check(tmp_path / "m.py", VALID_PY, "def g():\n    return 2\n", run_dir) == []
    assert _check(tmp_path / "notes.txt", "hello", "%%% (((", run_dir) == []


# ── test-weakening ───────────────────────────────────────────────────────────


def test_added_skip_mark_is_test_weakening(tmp_path):
    pre = "import pytest\n\n\ndef test_a():\n    assert 1\n"
    post = "import pytest\n\n\n@pytest.mark.skip\ndef test_a():\n    assert 1\n"
    findings = _check(tmp_path / "tests" / "test_m.py", pre, post, tmp_path / "run")
    assert [f["rule"] for f in findings] == ["test-weakening"]
    assert "skip" in findings[0]["detail"].lower()


def test_removed_test_def_is_test_weakening(tmp_path):
    pre = "def test_a():\n    pass\n\n\nasync def test_b():\n    pass\n"
    post = "async def test_b():\n    pass\n"
    findings = _check(tmp_path / "tests" / "test_m.py", pre, post, tmp_path / "run")
    assert [f["rule"] for f in findings] == ["test-weakening"]
    assert "test" in findings[0]["detail"].lower()


def test_allow_test_changes_disables_weakening(tmp_path):
    pre = "def test_a():\n    assert 1\n"
    post = "import pytest\n@pytest.mark.skip\ndef test_a():\n    assert 1\n"
    environ = {"MO_ALLOW_TEST_CHANGES": "1"}
    assert _check(tmp_path / "tests" / "test_m.py", pre, post, tmp_path / "run", environ) == []


def test_weakening_needs_an_existing_test_file(tmp_path):
    run_dir = tmp_path / "run"
    post = "import pytest\n@pytest.mark.skip\ndef test_a():\n    pass\n"
    assert _check(tmp_path / "tests" / "test_new.py", None, post, run_dir) == []
    assert _check(tmp_path / "src" / "mod.py", "def test_a():\n    pass\n", post, run_dir) == []


def test_counts_that_do_not_worsen_are_fine(tmp_path):
    pre = "import pytest\n\n\n@pytest.mark.skip\ndef test_a():\n    pass\n"
    post = "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"
    assert _check(tmp_path / "tests" / "test_m.py", pre, post, tmp_path / "run") == []


# ── main: silent no-op paths ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "label", ["no-run-dir", "mode-off", "unparsable-stdin", "foreign-tool", "missing-file-path"]
)
def test_main_is_silent_on_no_opinion_paths(tmp_path, capsys, label):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    m_py = tmp_path / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")

    payload = {"tool_name": "Write", "tool_input": {"file_path": str(m_py), "content": BROKEN_PY}}
    if label == "unparsable-stdin":
        stdin_text = "{not json"
    elif label == "foreign-tool":
        stdin_text = json.dumps({"tool_name": "Bash", "tool_input": {"command": "echo hi"}})
    elif label == "missing-file-path":
        stdin_text = json.dumps({"tool_name": "Write", "tool_input": {"content": BROKEN_PY}})
    else:
        stdin_text = json.dumps(payload)

    environ = {"MO_EDIT_GUARD": "enforce"}
    if label == "mode-off":
        environ["MO_EDIT_GUARD"] = "0"
    if label != "no-run-dir":
        environ["MINI_ORK_RUN_DIR"] = str(run_dir)

    assert edit_guard.main(stdin=io.StringIO(stdin_text), environ=environ) == 0
    assert capsys.readouterr().err == ""
    assert _log_rows(run_dir) == []


# ── main: findings ───────────────────────────────────────────────────────────


def test_main_enforce_blocks_with_reason_and_logs(tmp_path, capsys):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    m_py = tmp_path / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")
    payload = {"tool_name": "Write", "tool_input": {"file_path": str(m_py), "content": BROKEN_PY}}

    rc = edit_guard.main(
        stdin=io.StringIO(json.dumps(payload)),
        environ={"MINI_ORK_RUN_DIR": str(run_dir), "MO_EDIT_GUARD": "enforce"},
    )
    assert rc == 2
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert err_lines[0].startswith("mini-ork edit guard: syntax-regression:")

    rows = _log_rows(run_dir)
    assert len(rows) == 1
    row = rows[0]
    for key in ("ts", "tool", "path", "rule", "detail", "mode", "decision"):
        assert key in row, key
    assert row["decision"] == "blocked"
    assert row["mode"] == "enforce"
    assert row["rule"] == "syntax-regression"
    assert row["tool"] == "Write"
    assert os.path.basename(row["path"]) == "m.py"
    # The hook only objects; it never applies the edit itself.
    assert m_py.read_text(encoding="utf-8") == VALID_PY


def test_main_shadow_records_would_block_without_blocking(tmp_path, capsys):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    m_py = tmp_path / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")
    payload = {"tool_name": "Write", "tool_input": {"file_path": str(m_py), "content": BROKEN_PY}}

    rc = edit_guard.main(
        stdin=io.StringIO(json.dumps(payload)),
        environ={"MINI_ORK_RUN_DIR": str(run_dir)},
    )
    assert rc == 0
    assert capsys.readouterr().err == ""
    rows = _log_rows(run_dir)
    assert len(rows) == 1
    assert rows[0]["decision"] == "would_block"
    assert rows[0]["mode"] == "shadow"
    assert rows[0]["rule"] == "syntax-regression"


def test_main_valid_edit_appends_no_row(tmp_path, capsys):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    m_py = tmp_path / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")
    sentinel = json.dumps({"sentinel": True}) + "\n"
    (run_dir / "edit-guard.jsonl").write_text(sentinel, encoding="utf-8")
    payload = {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(m_py), "old_string": "return 1", "new_string": "return 2"},
    }

    rc = edit_guard.main(
        stdin=io.StringIO(json.dumps(payload)),
        environ={"MINI_ORK_RUN_DIR": str(run_dir), "MO_EDIT_GUARD": "enforce"},
    )
    assert rc == 0
    assert capsys.readouterr().err == ""
    assert _log_rows(run_dir) == [{"sentinel": True}]


def test_main_fails_open_with_guard_error_row(tmp_path, capsys, monkeypatch):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    m_py = tmp_path / "m.py"
    m_py.write_text(VALID_PY, encoding="utf-8")

    def _boom(*args, **kwargs):
        raise RuntimeError("guard boom")

    monkeypatch.setattr(edit_guard, "check", _boom)
    payload = {"tool_name": "Write", "tool_input": {"file_path": str(m_py), "content": BROKEN_PY}}

    rc = edit_guard.main(
        stdin=io.StringIO(json.dumps(payload)),
        environ={"MINI_ORK_RUN_DIR": str(run_dir), "MO_EDIT_GUARD": "enforce"},
    )
    assert rc == 0
    rows = _log_rows(run_dir)
    assert rows[-1]["rule"] == "guard-error"
    assert "RuntimeError" in rows[-1]["detail"]
