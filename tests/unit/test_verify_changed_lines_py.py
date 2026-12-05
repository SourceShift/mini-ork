"""Hermetic unit tests for the changed-line coverage instrument.

No coverage package is required: change-surface parsing runs against a real
``git init`` repo in ``tmp_path``, and every measurement path is driven through
a stub interpreter that speaks the documented ``coverage``/``pytest``
subprocess protocol, so the shaping rules stay observable on any interpreter.
"""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

MODULE_NAME = "mini_ork.verify.changed_lines"
ROOT = Path(__file__).resolve().parents[2]

STUB_SOURCE = '''#!/usr/bin/env python3
"""A fake interpreter speaking the changed-lines coverage protocol."""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ARGV = sys.argv[1:]


def _read(name, default=""):
    path = os.path.join(HERE, name)
    if not os.path.exists(path):
        return default
    with open(path) as handle:
        return handle.read()


def _opt(flag):
    for index, arg in enumerate(ARGV):
        if arg == flag and index + 1 < len(ARGV):
            return ARGV[index + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


def _code(name, default=0):
    try:
        return int((_read(name, str(default)) or "0").strip())
    except ValueError:
        return default


if "json" in ARGV:
    payload = _read("stub_cov_payload.json")
    out = _opt("-o") or _opt("--output")
    if out:
        with open(out, "w") as handle:
            handle.write(payload)
    sys.stdout.write(payload)
    sys.exit(_code("stub_json_exit"))

if "run" in ARGV:
    delay = _read("stub_sleep", "0").strip()
    if delay:
        time.sleep(float(delay))
    sys.exit(_code("stub_run_exit"))

if _code("stub_probe_exit"):
    sys.stderr.write(
        "Traceback (most recent call last):\\n"
        "  ModuleNotFoundError: No module named 'coverage'\\n"
    )
sys.exit(_code("stub_probe_exit"))
'''


def mod():
    return importlib.import_module(MODULE_NAME)


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo)] + list(args),
        check=True,
        capture_output=True,
        text=True,
    )


def make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True, text=True)
    git(path, "config", "user.email", "unit@example.com")
    git(path, "config", "user.name", "unit")
    git(path, "config", "commit.gpgsign", "false")
    return path


def commit(repo, message="base"):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def rewrite(repo, rel, replacements):
    target = Path(repo) / rel
    lines = target.read_text().splitlines()
    for number, text in sorted(replacements.items()):
        if text is None:
            del lines[number - 1]
        else:
            lines[number - 1] = text
    target.write_text("\n".join(lines) + "\n")


@pytest.fixture
def scratch(tmp_path):
    repo = make_repo(tmp_path / "repo")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "mod.py").write_text(
        "\n".join("x%d = %d" % (i, i) for i in range(1, 11)) + "\n"
    )
    (repo / "pkg" / "other.py").write_text("a = 1\nb = 2\nc = 3\n")
    (repo / "notes.txt").write_text("hello\n")
    commit(repo)
    return repo


@pytest.fixture
def toolchain(tmp_path):
    home = tmp_path / "toolchain"
    home.mkdir()
    stub = home / "stub_python"
    stub.write_text(STUB_SOURCE)
    stub.chmod(0o755)
    return home


def stub(toolchain):
    return str(toolchain / "stub_python")


def set_payload(toolchain, payload):
    (toolchain / "stub_cov_payload.json").write_text(json.dumps(payload))


def set_control(toolchain, name, value):
    (toolchain / name).write_text(str(value))


def cov_payload(files, num_statements=3):
    return {
        "meta": {"version": "7.0.0"},
        "files": files,
        "totals": {
            "num_statements": num_statements,
            "covered_lines": 2,
            "missing_lines": 1,
            "percent_covered": 66.0,
        },
    }


def cli_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_cli(repo, args):
    return subprocess.run(
        [sys.executable, "-m", MODULE_NAME, "--repo", str(repo)] + list(args),
        cwd=str(ROOT),
        env=cli_env(),
        capture_output=True,
        text=True,
    )


# ---------------------------------------------------------------------------
# constants / report shape
# ---------------------------------------------------------------------------


def test_constants_match_the_schema():
    module = mod()
    assert module.SCHEMA == "mini-ork.changed-lines/v1"
    assert (module.MEASURED, module.UNVERIFIED, module.NOT_APPLICABLE) == (
        "MEASURED",
        "UNVERIFIED",
        "NOT_APPLICABLE",
    )
    assert module.DEFAULT_TIMEOUT_S == 300.0


REPORT_KEYS = (
    "schema",
    "status",
    "reason",
    "failure_kind",
    "base",
    "changed",
    "statements_changed",
    "executed_changed",
    "coverage_ratio",
    "executed",
    "not_executed",
    "tests_touching_change",
    "tests_not_touching_change",
    "tool",
)


def test_report_carries_every_schema_key(scratch, toolchain):
    rewrite(scratch, "pkg/mod.py", {3: "y3 = 30"})
    set_payload(
        toolchain,
        cov_payload(
            {"pkg/mod.py": {"executed_lines": [3], "missing_lines": [], "contexts": {}}},
            num_statements=1,
        ),
    )
    report = mod().measure(
        str(scratch), "HEAD", ["tests/test_mod.py::test_a"],
        python=stub(toolchain), timeout_s=60.0,
    )
    for key in REPORT_KEYS:
        assert key in report, key
    assert report["schema"] == "mini-ork.changed-lines/v1"
    assert report["base"] == "HEAD"
    assert report["tool"]["python"] == stub(toolchain)


# ---------------------------------------------------------------------------
# changed_python_lines
# ---------------------------------------------------------------------------


def test_hunk_with_count_expands_to_a_range(scratch):
    rewrite(scratch, "pkg/mod.py", {3: "y3 = 30", 4: "y4 = 40", 5: "y5 = 50"})
    assert mod().changed_python_lines(str(scratch), "HEAD")["pkg/mod.py"] == [3, 4, 5]


def test_single_line_hunk_without_count(scratch):
    rewrite(scratch, "pkg/mod.py", {7: "y7 = 70"})
    assert mod().changed_python_lines(str(scratch), "HEAD")["pkg/mod.py"] == [7]


def test_zero_length_hunk_contributes_nothing(scratch):
    rewrite(scratch, "pkg/mod.py", {3: None, 4: None})
    assert mod().changed_python_lines(str(scratch), "HEAD").get("pkg/mod.py", []) == []


def test_multiple_hunks_are_unioned_and_sorted(scratch):
    rewrite(scratch, "pkg/mod.py", {2: "y2 = 20", 8: "y8 = 80"})
    assert mod().changed_python_lines(str(scratch), "HEAD")["pkg/mod.py"] == [2, 8]


def test_deleted_file_is_skipped(scratch):
    git(scratch, "rm", "-q", "pkg/mod.py")
    assert "pkg/mod.py" not in mod().changed_python_lines(str(scratch), "HEAD")


def test_untracked_python_file_contributes_all_lines(scratch):
    (scratch / "pkg" / "fresh.py").write_text("a = 1\nb = 2\nc = 3")
    (scratch / "pkg" / "fresh.txt").write_text("not python\n")
    changed = mod().changed_python_lines(str(scratch), "HEAD")
    assert changed.get("pkg/fresh.py") == [1, 2, 3]
    assert "pkg/fresh.txt" not in changed


def test_paths_are_relative_posix_and_lines_unique(scratch):
    rewrite(scratch, "pkg/mod.py", {2: "y2 = 20", 8: "y8 = 80"})
    rewrite(scratch, "pkg/other.py", {1: "z1 = 10", 3: "z3 = 30"})
    changed = mod().changed_python_lines(str(scratch), "HEAD")
    assert changed
    for path, lines in changed.items():
        assert not path.startswith("/")
        assert "\\" not in path
        assert lines == sorted(set(lines))
        assert all(isinstance(line, int) and line >= 1 for line in lines)


def test_git_failure_raises_changed_lines_error(scratch):
    module = mod()
    with pytest.raises(module.ChangedLinesError):
        module.changed_python_lines(str(scratch), "refs/heads/missing")


# ---------------------------------------------------------------------------
# _shape: executed vs missing vs non-statement
# ---------------------------------------------------------------------------


def test_shape_separates_executed_missing_and_non_statement():
    module = mod()
    cov = cov_payload(
        {
            "pkg/mod.py": {
                "executed_lines": [3, 4],
                "missing_lines": [5],
                "contexts": {"3": ["test_mod.test_a"], "4": ["test_mod.test_a"]},
            }
        },
        num_statements=3,
    )
    shaped = module._shape({"pkg/mod.py": [3, 4, 5, 9], "pkg/other.py": [2]}, cov, [])
    assert shaped["executed"] == {"pkg/mod.py": [3, 4]}
    assert shaped["not_executed"] == {"pkg/mod.py": [5]}
    assert shaped["statements_changed"] == 3
    assert shaped["executed_changed"] == 2


def test_shape_matches_absolute_coverage_paths():
    module = mod()
    cov = cov_payload(
        {"/tmp/somewhere/repo/pkg/mod.py": {
            "executed_lines": [3], "missing_lines": [], "contexts": {},
        }},
        num_statements=1,
    )
    shaped = module._shape({"pkg/mod.py": [3]}, cov, [])
    assert shaped["executed"] == {"pkg/mod.py": [3]}


def test_shape_maps_parametrized_ids_and_keeps_unmapped_contexts_raw():
    module = mod()
    cov = cov_payload(
        {
            "pkg/mod.py": {
                "executed_lines": [3, 4],
                "missing_lines": [],
                "contexts": {
                    "3": ["test_mod.test_a", "test_mod.test_orphan"],
                    "4": ["test_mod.test_p"],
                },
            }
        },
        num_statements=2,
    )
    shaped = module._shape(
        {"pkg/mod.py": [3, 4]},
        cov,
        ["tests/test_mod.py::test_a", "tests/test_mod.py::test_b", "tests/test_mod.py::test_p[1-2]"],
    )
    touching = shaped["tests_touching_change"]
    assert "tests/test_mod.py::test_a" in touching
    assert "tests/test_mod.py::test_p[1-2]" in touching
    assert "test_mod.test_orphan" in touching
    assert "tests/test_mod.py::test_b" in shaped["tests_not_touching_change"]


# ---------------------------------------------------------------------------
# measure: guards and CLI exit codes
# ---------------------------------------------------------------------------


def test_a_change_without_statements_is_not_applicable(scratch, toolchain):
    rewrite(scratch, "pkg/mod.py", {1: "# comment only"})
    set_payload(
        toolchain,
        cov_payload(
            {"pkg/mod.py": {"executed_lines": [2], "missing_lines": [], "contexts": {}}},
            num_statements=3,
        ),
    )
    report = mod().measure(
        str(scratch), "HEAD", ["tests/test_mod.py::test_a"],
        python=stub(toolchain), timeout_s=60.0,
    )
    assert report["status"] == "NOT_APPLICABLE"
    assert report["statements_changed"] == 0
    assert report["coverage_ratio"] is None


def test_zero_recorded_statements_is_the_vacuity_guard(scratch, toolchain):
    rewrite(scratch, "pkg/mod.py", {3: "y3 = 30"})
    set_payload(
        toolchain,
        {
            "meta": {"version": "7.0.0"},
            "files": {},
            "totals": {"num_statements": 0, "covered_lines": 0, "missing_lines": 0},
        },
    )
    report = mod().measure(
        str(scratch), "HEAD", ["tests/test_mod.py::test_a"],
        python=stub(toolchain), timeout_s=60.0,
    )
    assert report["status"] == "UNVERIFIED"
    assert report["coverage_ratio"] is None
    assert report["failure_kind"] is None
    assert "no statements" in (report["reason"] or "").lower()


def test_empty_test_ids_is_unverified(scratch, toolchain):
    rewrite(scratch, "pkg/mod.py", {3: "y3 = 30"})
    report = mod().measure(str(scratch), "HEAD", [], python=stub(toolchain), timeout_s=60.0)
    assert report["status"] == "UNVERIFIED"
    assert report["coverage_ratio"] is None
    assert "test" in (report["reason"] or "").lower()


def test_missing_toolchain_is_unverified_and_names_the_module(scratch, toolchain):
    rewrite(scratch, "pkg/mod.py", {3: "y3 = 30"})
    set_control(toolchain, "stub_probe_exit", 1)
    report = mod().measure(
        str(scratch), "HEAD", ["tests/test_mod.py::test_a"],
        python=stub(toolchain), timeout_s=60.0,
    )
    assert report["status"] == "UNVERIFIED"
    assert report["failure_kind"] == "toolchain"
    assert report["coverage_ratio"] is None
    assert "coverage" in (report["reason"] or "").lower()


def test_unexpected_pytest_exit_code_is_unverified(scratch, toolchain):
    rewrite(scratch, "pkg/mod.py", {3: "y3 = 30"})
    set_control(toolchain, "stub_run_exit", 5)
    report = mod().measure(
        str(scratch), "HEAD", ["tests/test_mod.py::test_a"],
        python=stub(toolchain), timeout_s=60.0,
    )
    assert report["status"] == "UNVERIFIED"
    assert "5" in (report["reason"] or "")


def test_timeout_is_unverified(scratch, toolchain):
    rewrite(scratch, "pkg/mod.py", {3: "y3 = 30"})
    set_control(toolchain, "stub_sleep", 5)
    report = mod().measure(
        str(scratch), "HEAD", ["tests/test_mod.py::test_a"],
        python=stub(toolchain), timeout_s=0.5,
    )
    assert report["status"] == "UNVERIFIED"
    assert "timeout" in (report["reason"] or "").lower()


def test_measure_writes_nothing_inside_the_target_repo(scratch, toolchain):
    rewrite(scratch, "pkg/mod.py", {3: "y3 = 30"})
    set_payload(
        toolchain,
        cov_payload(
            {"pkg/mod.py": {"executed_lines": [3], "missing_lines": [], "contexts": {}}},
            num_statements=1,
        ),
    )
    before = git(scratch, "status", "--porcelain").stdout
    report = mod().measure(
        str(scratch), "HEAD", ["tests/test_mod.py::test_a"],
        python=stub(toolchain), timeout_s=60.0,
    )
    assert report["status"] == "MEASURED"
    assert git(scratch, "status", "--porcelain").stdout == before
    for path in scratch.rglob("*"):
        if ".git" in path.parts:
            continue
        assert "__pycache__" not in path.parts, path
        assert not path.name.startswith("."), path


def test_cli_exit_codes_follow_status(scratch, toolchain):
    # no changed python line -> NOT_APPLICABLE -> 0
    proc = run_cli(scratch, ["--base", "HEAD", "--test", "t::a", "--python", stub(toolchain)])
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["status"] == "NOT_APPLICABLE"

    # measured -> 0
    rewrite(scratch, "pkg/mod.py", {3: "y3 = 30"})
    set_payload(
        toolchain,
        cov_payload(
            {"pkg/mod.py": {"executed_lines": [3], "missing_lines": [], "contexts": {}}},
            num_statements=1,
        ),
    )
    proc = run_cli(scratch, ["--base", "HEAD", "--test", "t::a", "--python", stub(toolchain)])
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["status"] == "MEASURED"

    # missing toolchain -> UNVERIFIED -> 3
    set_control(toolchain, "stub_probe_exit", 1)
    proc = run_cli(scratch, ["--base", "HEAD", "--test", "t::a", "--python", stub(toolchain)])
    assert proc.returncode == 3, proc.stderr
    assert json.loads(proc.stdout)["status"] == "UNVERIFIED"

    # bad git ref -> 2
    proc = run_cli(scratch, ["--base", "refs/heads/missing", "--test", "t::a"])
    assert proc.returncode == 2, proc.stdout + proc.stderr


def test_cli_missing_repo_is_a_usage_error():
    proc = subprocess.run(
        [sys.executable, "-m", MODULE_NAME, "--base", "HEAD"],
        cwd=str(ROOT),
        env=cli_env(),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr


def test_cli_help_exits_zero():
    proc = subprocess.run(
        [sys.executable, "-m", MODULE_NAME, "--help"],
        cwd=str(ROOT),
        env=cli_env(),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--repo" in proc.stdout
    assert "--base" in proc.stdout
